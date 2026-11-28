"""Веб-заказы без Telegram-бота — blueprint для существующего Flask-приложения.

Подключается к уже имеющейся базе (таблица ``orders``), новых таблиц не создаёт,
добавляет одну колонку ``public_token``.

    from orders_web import create_blueprint
    flask_app.register_blueprint(create_blueprint(
        get_db_connection, db_execute, bool(DATABASE_URL)))

Маршруты:
    /order                публичная форма заказа (ссылка для покупателя)
    /o/<id>?t=<token>     страница заказа: номер, статус, подтвердить/отменить
    /admin                ваша панель: список заказов, подтвердить/отменить

Пароль панели берётся из переменной окружения ADMIN_PASSWORD.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from html import escape

from flask import Blueprint, Response, make_response, redirect, request

STATUS_LABEL = {
    "new": "Новый",
    "confirmed": "Подтверждён",
    "cancelled": "Отменён",
    "archived": "В архиве",
}
STATUS_COLOR = {
    "new": ("#fff4e5", "#8a5300"),
    "confirmed": ("#e7f7ed", "#116a3a"),
    "cancelled": ("#fdecec", "#a11b1b"),
    "archived": ("#eef0f3", "#475467"),
}
ALLOWED = {
    "new": {"confirmed", "cancelled"},
    "confirmed": {"cancelled"},
    "cancelled": set(),
    "archived": set(),
}

ADMIN_COOKIE = "adm"
ADMIN_TTL = 12 * 3600

CSS = """
*{box-sizing:border-box}
body{margin:0;padding:16px;background:#f6f7f9;color:#15181d;
     font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
.wrap{max-width:640px;margin:0 auto}
.card{background:#fff;border:1px solid #e6e8ec;border-radius:16px;padding:20px;margin-bottom:14px}
h1{font-size:22px;margin:0 0 6px}h2{font-size:16px;margin:0 0 10px}
p{margin:8px 0}.muted{color:#667085;font-size:14px}
label{display:block;font-size:13px;color:#475467;margin:14px 0 6px;font-weight:600}
input,textarea{width:100%;padding:12px;border:1px solid #d0d5dd;border-radius:10px;font:inherit;background:#fff}
textarea{min-height:88px;resize:vertical}
button{font:inherit;font-weight:600;border:0;border-radius:10px;padding:12px 18px;cursor:pointer}
.primary{background:#1a1a1a;color:#fff;width:100%;margin-top:16px}
.ok{background:#137a43;color:#fff}.danger{background:#f2f4f7;color:#a11b1b}
.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px}
.row button,.row form{flex:1 1 140px}.row button{width:100%}
.badge{display:inline-block;padding:4px 10px;border-radius:999px;font-size:13px;font-weight:600}
.num{font-size:34px;font-weight:700;letter-spacing:-.5px;margin:2px 0 4px}
.link{color:#0b63ce;text-decoration:none;word-break:break-all}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:10px 8px;border-bottom:1px solid #eef0f3;vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#667085}
.err{background:#fdecec;color:#a11b1b;padding:10px 12px;border-radius:10px;font-size:14px;margin-top:12px}
.okmsg{background:#e9f7ef;color:#116a3a;padding:10px 12px;border-radius:10px;font-size:14px;margin-top:12px}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.tabs a{padding:7px 12px;border-radius:999px;background:#fff;border:1px solid #e6e8ec;
        text-decoration:none;color:#344054;font-size:14px}
.actions button{padding:8px 12px;font-size:13px;border:1px solid #d0d5dd;background:#fff}
.actions button.solid{background:#137a43;color:#fff;border-color:#137a43}
.actions button.cancel{color:#a11b1b}
.actions form{display:inline}
@media(max-width:520px){th:nth-child(3),td:nth-child(3){display:none}}
"""


def _token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _esc(value) -> str:
    return escape("" if value is None else str(value))


def _val(row, key: str, index: int = 0):
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return row[index]


def _page(title: str, body: str, head_extra: str = "") -> str:
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_esc(title)}</title>{head_extra}<style>{CSS}</style></head>"
        f'<body><div class="wrap">{body}</div></body></html>'
    )


def _badge(status: str) -> str:
    bg, fg = STATUS_COLOR.get(status, ("#eef0f3", "#344054"))
    return (
        f'<span class="badge" style="background:{bg};color:{fg}">'
        f"{_esc(STATUS_LABEL.get(status, status))}</span>"
    )


def create_blueprint(get_db_connection, db_execute, is_postgres: bool, *,
                     notify=None, public_base_url: str = ""):
    """notify(order: dict) вызывается после создания заказа (опционально)."""
    bp = Blueprint("orders_web", __name__)
    schema_state = {"ready": False}

    # -- инфраструктура --------------------------------------------------
    def _ensure_schema() -> None:
        if schema_state["ready"]:
            return
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            if is_postgres:
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS public_token TEXT")
            else:
                rows = cur.execute("PRAGMA table_info(orders)").fetchall()
                columns = {row[1] for row in rows}
                if "public_token" not in columns:
                    cur.execute("ALTER TABLE orders ADD COLUMN public_token TEXT")
            conn.commit()
            schema_state["ready"] = True
        finally:
            conn.close()

    def _fetch_order(order_id: int):
        _ensure_schema()
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            db_execute(cur, "SELECT * FROM orders WHERE id = ?", (order_id,))
            return cur.fetchone()
        finally:
            conn.close()

    def _order_view(row) -> dict:
        return {
            "id": int(_val(row, "id")),
            "username": _val(row, "username") or "user",
            "items": _val(row, "items") or "",
            "total": _val(row, "total") or 0,
            "status": _val(row, "status") or "new",
            "created_at": str(_val(row, "created_at") or ""),
            "public_token": _val(row, "public_token") or "",
        }

    def _public_base() -> str:
        if public_base_url:
            return public_base_url.rstrip("/")
        env = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
        return env or request.host_url.rstrip("/")

    # -- админ-сессия ----------------------------------------------------
    def _secret() -> bytes:
        raw = os.environ.get("ADMIN_SECRET") or _admin_password() or "orders-fallback"
        return raw.encode("utf-8")

    def _admin_password() -> str:
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not password:
            password = secrets.token_urlsafe(9)
            os.environ["ADMIN_PASSWORD"] = password
            print(f"[orders_web] ADMIN_PASSWORD не задан, сгенерирован: {password}", flush=True)
        return password

    def _sign(payload: str) -> str:
        return hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()

    def _is_admin() -> bool:
        value = request.cookies.get(ADMIN_COOKIE, "")
        if "." not in value:
            return False
        exp, sig = value.rsplit(".", 1)
        if not exp.isdigit() or int(exp) <= time.time():
            return False
        return hmac.compare_digest(sig, _sign(exp))

    def _admin_cookie(value: str, max_age: int) -> Response:
        resp = make_response()
        resp.set_cookie(ADMIN_COOKIE, value, max_age=max_age, httponly=True,
                        samesite="Lax", secure=request.is_secure, path="/")
        return resp

    # -- страницы --------------------------------------------------------
    def _form_page(error: str = "", tg: str = "", items: str = "") -> str:
        body = f"""
<div class="card">
  <h1>Оформление заказа</h1>
  <p class="muted">Укажите свой Telegram и что нужно заказать — мы напишем вам для подтверждения.</p>
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  <form method="post" action="/order">
    <label>Ваш ник в Telegram</label>
    <input name="tg" placeholder="@username" value="{_esc(tg)}" required autocomplete="off">
    <label>Что заказать</label>
    <textarea name="items" placeholder="Товар, количество, комментарий">{_esc(items)}</textarea>
    <button class="primary" type="submit">Оформить заказ</button>
  </form>
</div>"""
        return _page("Оформление заказа", body)

    def _buyer_page(order: dict, token: str) -> str:
        actions = ""
        if order["status"] == "new":
            actions = f"""
  <div class="row">
    <form method="post" action="/o/{order['id']}/confirm">
      <input type="hidden" name="t" value="{_esc(token)}">
      <button class="ok" type="submit">Подтвердить заказ</button>
    </form>
    <form method="post" action="/o/{order['id']}/cancel">
      <input type="hidden" name="t" value="{_esc(token)}">
      <button class="danger" type="submit">Отменить</button>
    </form>
  </div>"""
        elif order["status"] == "confirmed":
            actions = f"""
  <div class="row">
    <form method="post" action="/o/{order['id']}/cancel">
      <input type="hidden" name="t" value="{_esc(token)}">
      <button class="danger" type="submit">Отменить заказ</button>
    </form>
  </div>"""
        body = f"""
<div class="card">
  <p class="muted">Номер заказа</p>
  <div class="num">#{order['id']}</div>
  {_badge(order['status'])}
  <p style="margin-top:14px">Ваш Telegram: <b>@{_esc(order['username'])}</b></p>
  {f'<p class="muted">Состав: {_esc(order["items"])}</p>' if order['items'] else ''}
  {f'<p>Итого: <b>{_esc(order["total"])} руб.</b></p>' if order['total'] else ''}
  {actions}
</div>
<div class="card">
  <h2>Сохраните ссылку</h2>
  <p class="muted">По ней всегда видно статус заказа.</p>
  <p><span class="link" id="lnk">{_esc(_public_base())}/o/{order['id']}?t={_esc(token)}</span></p>
</div>"""
        return _page(f"Заказ #{order['id']}", body)

    def _admin_page(status_filter: str = "") -> str:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            db_execute(cur, "SELECT * FROM orders ORDER BY id DESC LIMIT 100")
            rows = [_order_view(r) for r in cur.fetchall()]
        finally:
            conn.close()

        counts = {key: 0 for key in STATUS_LABEL}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        shown = [r for r in rows if not status_filter or r["status"] == status_filter]

        tabs = [("", f"Все ({len(rows)})")]
        for key in ("new", "confirmed", "cancelled"):
            tabs.append((key, f"{STATUS_LABEL[key]} ({counts.get(key, 0)})"))
        tabs_html = "".join(
            f'<a href="/admin{("?status=" + key) if key else ""}"'
            f'{(" style=\"background:#1a1a1a;color:#fff\"") if key == status_filter else ""}>'
            f"{_esc(label)}</a>"
            for key, label in tabs
        )

        if shown:
            table_rows = ""
            for order in shown:
                actions = ""
                if order["status"] == "new":
                    actions = (
                        f'<form method="post" action="/admin/orders/{order["id"]}/confirm">'
                        f'<button class="solid" type="submit">Подтвердить</button></form>'
                        f'<form method="post" action="/admin/orders/{order["id"]}/cancel">'
                        f'<button class="cancel" type="submit">Отменить</button></form>'
                    )
                elif order["status"] == "confirmed":
                    actions = (
                        f'<form method="post" action="/admin/orders/{order["id"]}/cancel">'
                        f'<button class="cancel" type="submit">Отменить</button></form>'
                    )
                table_rows += f"""<tr>
  <td><b>#{order['id']}</b><br><span class="muted">{_esc(order['created_at'][:16])}</span></td>
  <td><a class="link" href="https://t.me/{_esc(order['username'])}" target="_blank" rel="noopener">@{_esc(order['username'])}</a><br>
      <span class="muted">{_esc(order['items'][:120])}</span></td>
  <td>{_badge(order['status'])}<div class="actions" style="margin-top:8px">{actions}</div></td>
</tr>"""
            table = (
                "<table><thead><tr><th>Заказ</th><th>Покупатель и состав</th>"
                f"<th>Статус</th></tr></thead><tbody>{table_rows}</tbody></table>"
            )
        else:
            table = '<p class="muted">Заказов нет. Отправьте покупателю ссылку на форму.</p>'

        body = f"""
<div class="card">
  <h1 style="margin:0">Заказы</h1>
  <p class="muted">Ссылка для покупателей: <span class="link">{_esc(_public_base())}/order</span></p>
  <form method="post" action="/admin/logout"><button class="danger" type="submit">Выйти</button></form>
</div>
<div class="card"><div class="tabs">{tabs_html}</div>{table}</div>"""
        return _page("Заказы", body, '<meta http-equiv="refresh" content="45">')

    def _login_page(error: str = "") -> str:
        body = f"""
<div class="card">
  <h1>Панель заказов</h1>
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  <form method="post" action="/admin/login">
    <label>Пароль</label>
    <input name="password" type="password" required autocomplete="current-password">
    <button class="primary" type="submit">Войти</button>
  </form>
</div>"""
        return _page("Панель заказов", body)

    # -- маршруты --------------------------------------------------------
    @bp.get("/order")
    def order_form():
        return _form_page()

    @bp.post("/order")
    def order_create():
        tg = (request.form.get("tg") or "").strip().lstrip("@").strip()
        items = (request.form.get("items") or "").strip()[:2000]
        if not tg or not all(c.isalnum() or c == "_" for c in tg) or not (4 <= len(tg) <= 32):
            return Response(_form_page("Укажите корректный ник: 4–32 символа, латиница, цифры и _.", tg, items),
                            status=422, mimetype="text/html; charset=utf-8")
        _ensure_schema()
        token = secrets.token_urlsafe(18)
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            if is_postgres:
                cur.execute(
                    "INSERT INTO orders (user_id, username, items, total, status, public_token)"
                    " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (0, tg, items, 0, "new", _token_hash(token)),
                )
                order_id = cur.fetchone()["id"]
            else:
                db_execute(cur,
                           "INSERT INTO orders (user_id, username, items, total, status, public_token)"
                           " VALUES (?, ?, ?, ?, ?, ?)",
                           (0, tg, items, 0, "new", _token_hash(token)))
                order_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        if callable(notify):
            try:
                notify({"id": order_id, "username": tg, "items": items})
            except Exception as exc:  # бот забанен — заказ всё равно создан
                print(f"[orders_web] notify failed: {exc}", flush=True)

        return redirect(f"/o/{order_id}?t={token}")

    @bp.get("/o/<int:order_id>")
    def buyer_order(order_id: int):
        token = request.args.get("t", "")
        row = _fetch_order(order_id)
        if row is None:
            return Response(_page("Не найдено", '<div class="card"><h1>Заказ не найден</h1></div>'),
                            status=404, mimetype="text/html; charset=utf-8")
        order = _order_view(row)
        if not token or not secrets.compare_digest(order["public_token"], _token_hash(token)):
            return Response(_page("Не найдено",
                                  '<div class="card"><h1>Ссылка недействительна</h1>'
                                  '<p class="muted">Проверьте, что скопировали её целиком.</p></div>'),
                            status=404, mimetype="text/html; charset=utf-8")
        return Response(_buyer_page(order, token), mimetype="text/html; charset=utf-8")

    @bp.post("/o/<int:order_id>/<action>")
    def buyer_action(order_id: int, action: str):
        row = _fetch_order(order_id)
        if row is None:
            return Response(_page("Не найдено", '<div class="card"><h1>Заказ не найден</h1></div>'),
                            status=404, mimetype="text/html; charset=utf-8")
        order = _order_view(row)
        token = request.form.get("t", "")
        if not token or not secrets.compare_digest(order["public_token"], _token_hash(token)):
            return Response(_page("Не найдено", '<div class="card"><h1>Ссылка недействительна</h1></div>'),
                            status=404, mimetype="text/html; charset=utf-8")
        target = {"confirm": "confirmed", "cancel": "cancelled"}.get(action)
        if target is None:
            return Response(_page("404", '<div class="card"><h1>404</h1></div>'), status=404,
                            mimetype="text/html; charset=utf-8")
        if target not in ALLOWED.get(order["status"], set()):
            return Response(_buyer_page(order, token), mimetype="text/html; charset=utf-8")

        conn = get_db_connection()
        try:
            cur = conn.cursor()
            db_execute(cur, "UPDATE orders SET status = ? WHERE id = ?", (target, order_id))
            conn.commit()
        finally:
            conn.close()
        return redirect(f"/o/{order_id}?t={token}")

    @bp.get("/admin")
    def admin_panel():
        if not _is_admin():
            return Response(_login_page(), mimetype="text/html; charset=utf-8")
        return Response(_admin_page(request.args.get("status", "")), mimetype="text/html; charset=utf-8")

    @bp.post("/admin/login")
    def admin_login():
        supplied = request.form.get("password", "")
        if hmac.compare_digest(supplied, _admin_password()):
            exp = str(int(time.time()) + ADMIN_TTL)
            resp = make_response(redirect("/admin"))
            resp.set_cookie(ADMIN_COOKIE, f"{exp}.{_sign(exp)}", max_age=ADMIN_TTL,
                            httponly=True, samesite="Lax", secure=request.is_secure, path="/")
            return resp
        return Response(_login_page("Неверный пароль."), status=401, mimetype="text/html; charset=utf-8")

    @bp.post("/admin/logout")
    def admin_logout():
        resp = make_response(redirect("/admin"))
        resp.delete_cookie(ADMIN_COOKIE, path="/")
        return resp

    @bp.post("/admin/orders/<int:order_id>/<action>")
    def admin_action(order_id: int, action: str):
        if not _is_admin():
            return redirect("/admin")
        target = {"confirm": "confirmed", "cancel": "cancelled"}.get(action)
        row = _fetch_order(order_id)
        if target and row is not None:
            order = _order_view(row)
            if target in ALLOWED.get(order["status"], set()):
                conn = get_db_connection()
                try:
                    cur = conn.cursor()
                    db_execute(cur, "UPDATE orders SET status = ? WHERE id = ?", (target, order_id))
                    conn.commit()
                finally:
                    conn.close()
        return redirect("/admin")

    return bp
