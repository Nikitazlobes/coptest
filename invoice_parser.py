"""Разбор текста накладной/счёта в позиции товара.

Pdf-текст у разных поставщиков выглядит по-разному, поэтому здесь две стратегии:

1. Построчная — когда PDF отдаёт таблицу строками вида
   ``1  Gang Frozen 50MG  2  450.00  900.00``
2. Потоковая — когда текст идёт сплошняком и границы строк теряются; ищем
   последовательность ``цена количество шт сумма`` и берём название перед ней.

Модуль ничего не пишет в базу: только возвращает найденные позиции,
решение об импорте принимает человек.
"""

from __future__ import annotations

import re

# Число с копейками: 450.00, 1 250,50, 12 000.00
MONEY = r"\d{1,3}(?:[ \u00a0]\d{3})*[.,]\d{2}|\d+[.,]\d{2}"
QTY = r"\d{1,6}(?:[.,]\d{1,3})?"

STOP_WORDS = {
    "итого", "всего", "ндс", "сумма", "скидка", "доставка", "страница",
    "заказ", "заказчик", "поставщик", "покупатель", "плательщик",
    "наименование", "количество", "цена", "товары", "услуги", "подпись",
    "руководитель", "бухгалтер", "примечание", "комментарий",
}

# 1  Название  2  450.00  900.00   (№, название, кол-во, цена, сумма)
TABLE_RE = re.compile(
    rf"^\s*(?P<idx>\d{{1,4}})[.)]?\s+(?P<name>\S.*?)\s+"
    rf"(?P<qty>{QTY})\s+(?P<price>{MONEY})\s+(?P<total>{MONEY})\s*$"
)

# Название ... 450.00  2 шт  900.00
FLOW_RE = re.compile(
    rf"(?P<price>{MONEY})\s+(?P<qty>\d{{1,4}})\s*шт\.?\s*(?P<total>{MONEY})?",
    re.IGNORECASE,
)

# Название ... 450.00  2
PAIR_RE = re.compile(rf"(?P<price>{MONEY})\s+(?P<qty>\d{{1,4}})\s*$")


def _money(value: str) -> float:
    return float(value.replace(" ", "").replace("\u00a0", "").replace(",", "."))


def normalize_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw or "").strip(" |.,;:-")
    name = re.sub(r"^\d{1,4}[.)]?\s+", "", name)
    return name.strip()


def _is_garbage(name: str) -> bool:
    low = name.lower()
    if len(name) < 3 or not re.search(r"[A-Za-zА-Яа-я]", name):
        return True
    return any(low.startswith(word) or low == word for word in STOP_WORDS)


def _row(name: str, price: float, qty: float, total: float | None) -> dict | None:
    name = normalize_name(name)
    if _is_garbage(name):
        return None
    if price <= 0 or price > 10_000_000:
        return None
    if qty <= 0 or qty > 100_000:
        return None
    return {
        "name": name,
        "price": round(price, 2),
        "qty": int(qty) if float(qty).is_integer() else round(qty, 3),
        "total": round(total, 2) if total else round(price * qty, 2),
    }


def _parse_table_lines(lines: list[str]) -> list[dict]:
    rows: list[dict] = []
    for line in lines:
        match = TABLE_RE.match(line)
        if not match:
            continue
        row = _row(match.group("name"), _money(match.group("price")),
                   _money(match.group("qty")), _money(match.group("total")))
        if row:
            rows.append(row)
    return rows


def _parse_flow(text: str) -> list[dict]:
    rows: list[dict] = []
    cursor = 0
    for match in FLOW_RE.finditer(text):
        chunk = text[cursor:match.start()]
        cursor = match.end()
        name = chunk.splitlines()[-1] if chunk.strip() else ""
        row = _row(name, _money(match.group("price")), _money(match.group("qty")),
                   _money(match.group("total")) if match.group("total") else None)
        if row:
            rows.append(row)
    return rows


def _parse_pairs(lines: list[str]) -> list[dict]:
    """Последний шанс: «название на строке, цена и количество на следующей»."""
    rows: list[dict] = []
    for index, line in enumerate(lines):
        match = PAIR_RE.search(line)
        if not match:
            continue
        before = line[:match.start()].strip()
        name = before or (lines[index - 1] if index else "")
        row = _row(name, _money(match.group("price")), _money(match.group("qty")), None)
        if row:
            rows.append(row)
    return rows


# --- формат «слитной» строки: 1Название1125,001шт1125,00 -------------------
COMPACT_ROW = re.compile(
    rf"(?P<price>\d+(?:[ \u00a0]\d{{3}})*,\d{{2}})"
    rf"(?P<qty>\d{{1,3}})\s*шт\.?\s*"
    rf"(?P<total>\d+(?:[ \u00a0]\d{{3}})*,\d{{2}})",
    re.IGNORECASE,
)

TAIL_ENDINGS = ("копеек", "копейки", "коп.", "коп")


def _pick_price(raw: str, qty: int, total: float) -> float | None:
    """Цена может «склеиться» с номером строки: 13305,00 → 13 + 305,00.

    Проверяем арифметику price × qty = total и отбрасываем лишние цифры слева.
    """
    candidate = raw
    while len(candidate) >= 3:
        try:
            price = _money(candidate)
        except ValueError:
            return None
        if abs(price * qty - total) <= 0.02:
            return round(price, 2)
        if not candidate[0].isdigit():
            return None
        candidate = candidate[1:]
    return None


def _tail_names(text: str) -> list[str]:
    """Названия, вынесенные PDF-генератором в конец документа."""
    lower = text.lower()
    tail = ""
    for ending in TAIL_ENDINGS:
        position = lower.rfind(ending)
        if position != -1:
            tail = text[position + len(ending):]
            break
    if not tail.strip():
        return []
    parts = re.split(r"(?<=\))\s*(?=[A-ZА-ЯЁ])", tail)
    return [normalize_name(part) for part in parts if len(normalize_name(part)) > 3]


def _parse_compact(text: str) -> list[dict]:
    lower = text.lower()
    if "шт" not in lower:
        return []
    header = lower.find("сумма")
    body = text[header + len("сумма"):] if header != -1 else text

    rows: list[dict] = []
    cursor = 0
    for match in COMPACT_ROW.finditer(body):
        if match.start() < cursor:
            continue
        prefix = body[cursor:match.start()]
        # в слитной строке номер позиции приклеен к названию: «4ISTERIKA…»
        prefix = re.sub(r"^\s*\d{1,4}(?=[^\d\s])", "", prefix)
        name = normalize_name(prefix)
        qty = int(match.group("qty"))
        total = _money(match.group("total"))
        price = _pick_price(match.group("price"), qty, total)
        if price is None or qty <= 0:
            continue
        cursor = match.end()
        rows.append({"name": name, "price": price, "qty": qty, "total": round(total, 2)})

    if not rows:
        return []

    tail = _tail_names(text)
    for row in rows:
        if not row["name"] and tail:
            row["name"] = tail.pop(0)

    return [row for row in rows if row["name"]]


def merge_duplicates(rows: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    order: list[str] = []
    for row in rows:
        key = row["name"].lower()
        if key in merged:
            merged[key]["qty"] += row["qty"]
            merged[key]["total"] = round(merged[key]["total"] + row["total"], 2)
        else:
            merged[key] = dict(row)
            order.append(key)
    return [merged[key] for key in order]


def parse_invoice_text(text: str) -> tuple[list[dict], dict]:
    """Возвращает (позиции, статистика разбора)."""
    if not text or not text.strip():
        return [], {"lines": 0, "strategy": "empty", "dropped": 0}

    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    stats = {"lines": len(lines), "dropped": 0}

    for strategy, parser in (("compact", lambda: _parse_compact(text)),
                             ("table", lambda: _parse_table_lines(lines)),
                             ("flow", lambda: _parse_flow(text)),
                             ("pairs", lambda: _parse_pairs(lines))):
        rows = parser()
        if rows:
            stats["strategy"] = strategy
            return merge_duplicates(rows), stats

    stats["strategy"] = "none"
    return [], stats
