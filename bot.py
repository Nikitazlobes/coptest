import os
import sqlite3
import psycopg2
from psycopg2.extras import RealDictCursor
import time
import re
import json
import hmac
import hashlib
import secrets
from urllib.parse import parse_qsl
import telebot
import PyPDF2
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
from werkzeug.utils import secure_filename
from orders_web import ADMIN_COOKIE, admin_cookie_is_valid, create_blueprint
from invoice_parser import parse_invoice_text

# --- НАСТРОЙКИ ---
TOKEN = '8883222497:AAEBZoTJg6flq4CRV2-AakrY_4EJCYsGPKo'
ADMIN_ID = 1318983685
RENDER_URL = os.environ.get('RENDER_EXTERNAL_URL', 'https://coptest.onrender.com')
DATABASE_URL = os.environ.get('DATABASE_URL')
DB_NAME = 'c-opt-store.db'

UPLOAD_FOLDER = 'static/uploads'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

bot = telebot.TeleBot(TOKEN, parse_mode=None)

flask_app = Flask(__name__, static_folder='.', static_url_path='')
CORS(flask_app)


def get_db_connection():
    if DATABASE_URL:
        url = DATABASE_URL.replace("postgres://", "postgresql://")
        if "sslmode=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}sslmode=require"
        return psycopg2.connect(url, cursor_factory=RealDictCursor)
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn


def db_execute(cur, sql, params=()):
    if DATABASE_URL:
        sql = sql.replace('?', '%s')
    cur.execute(sql, params)


def notify_new_order(order):
    """Уведомление в Telegram — необязательное: если бот забанен, заказ живёт."""
    try:
        bot.send_message(
            ADMIN_ID,
            f"🆕 НОВЫЙ ЗАКАЗ #{order['id']} (с сайта)\n\n"
            f"Покупатель: @{order['username']}\n\n{order['items'] or 'без описания'}"
        )
    except Exception as e:
        print(f"Уведомление в Telegram не отправлено: {e}", flush=True)


# Веб-заказы: /order (форма), /o/<id> (заказ покупателя), /admin (панель)
flask_app.register_blueprint(create_blueprint(
    get_db_connection,
    db_execute,
    bool(DATABASE_URL),
    notify=notify_new_order,
))


def get_setting(cur, key, default=None):
    db_execute(cur, "SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    if row:
        return row['value'] if isinstance(row, dict) else row[0]
    return default


def set_setting(cur, key, value):
    db_execute(cur, "DELETE FROM settings WHERE key = ?", (key,))
    db_execute(cur, "INSERT INTO settings (key, value) VALUES (?, ?)", (key, str(value)))


# Цены по категориям: закупочную цену для них не используем.
PRICE_RULES = {
    'Жидкости': float(os.environ.get('PRICE_LIQUIDS', 450)),
    'Снюс': float(os.environ.get('PRICE_SNUS', 400)),
    'Картриджи и Испарители': float(os.environ.get('PRICE_CARTRIDGES', 350)),
}

# Категории, где цена = закупка + фиксированная наценка.
PRICE_MARKUP = {
    'Одноразки': float(os.environ.get('MARKUP_DISPOSABLES', 350)),
}


def detect_category(product_name: str) -> str:
    """Категория определяет и цену продажи, поэтому порядок проверок важен."""
    name = (product_name or "").lower()

    if any(w in name for w in ['снюс', 'snus', 'никопод', 'nicopod', 'pouch', 'паучи']):
        return 'Снюс'

    if any(w in name for w in ['картридж', 'катридж', 'cartridge', 'испаритель', 'испар',
                               'coil', 'испарик', 'сетка', 'consumables']):
        return 'Картриджи и Испарители'

    if any(w in name for w in ['жидкость', 'жидкости', 'жижа', 'жижка', 'liq',
                               'liquid', 'salt', 'солев', 'щелоч']):
        return 'Жидкости'

    # «… 80MG 30ml» — почти всегда жидкость, даже без слова «жидкость»
    if ('mg' in name and ('ml' in name or 'мл' in name)) or 'мг/мл' in name:
        return 'Жидкости'

    # до «устройств»: «под» иначе поймает «подзарядку»
    if any(w in name for w in ['однораз', 'puff', 'тяг', 'bar']):
        return 'Одноразки'

    if any(w in name for w in ['pod', 'под-систем', 'набор', 'kit', 'устройств', 'pasito',
                               'charon', 'xros', 'aegis', 'knight', 'hero']):
        return 'Устройства'

    return 'Разное'


def verify_telegram_init_data(init_data: str, bot_token: str):
    if not init_data or not bot_token:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop('hash', None)
        if not received_hash:
            return None

        data_check_arr = [f"{k}={v}" for k, v in sorted(parsed.items())]
        data_check_string = "\n".join(data_check_arr)

        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        if 'user' in parsed and parsed['user']:
            return json.loads(parsed['user'])
    except Exception as e:
        print(f"Ошибка проверки initData: {e}", flush=True)
    return None


def resolve_request_user(data=None):
    init_data = request.headers.get('X-Telegram-Init-Data', '')
    if not init_data and isinstance(data, dict):
        init_data = data.get('initData', '')

    tg_user = verify_telegram_init_data(init_data, TOKEN)
    if tg_user and tg_user.get('id'):
        uid = int(tg_user['id'])
        uname = tg_user.get('username') or tg_user.get('first_name') or 'user'
        return uid, uname, True

    raw_uid = None
    raw_uname = None
    if isinstance(data, dict):
        raw_uid = data.get('user_id')
        raw_uname = data.get('username')
    if not raw_uid:
        raw_uid = request.args.get('user_id')

    try:
        uid = int(raw_uid) if raw_uid is not None and str(raw_uid).strip().isdigit() else ADMIN_ID
    except ValueError:
        uid = ADMIN_ID

    uname = str(raw_uname).strip() if raw_uname else ('admin' if uid == ADMIN_ID else 'user')
    return uid, uname, False


def is_admin_request(data=None):
    uid, _, verified = resolve_request_user(data)
    if verified:
        return uid == ADMIN_ID
    # Вошёл в /admin по паролю — тоже админ (браузер без Telegram).
    if admin_cookie_is_valid(request.cookies.get(ADMIN_COOKIE)):
        return True
    # Безопасно по умолчанию: без подписи Telegram админ-доступ закрыт.
    # Для локальной отладки без Telegram: ALLOW_INSECURE_ADMIN=1
    if os.environ.get('ALLOW_INSECURE_ADMIN') != '1':
        return False
    if isinstance(data, dict) and data.get('user_id') is not None:
        try:
            return int(data.get('user_id')) == ADMIN_ID
        except ValueError:
            return False
    q_uid = request.args.get('user_id')
    if q_uid is not None:
        try:
            return int(q_uid) == ADMIN_ID
        except ValueError:
            return False
    return uid == ADMIN_ID


def init_db():
    conn = get_db_connection()
    cur = conn.cursor()

    if DATABASE_URL:
        cur.execute("CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, username TEXT, joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
        cur.execute("CREATE TABLE IF NOT EXISTS products (id SERIAL PRIMARY KEY, name TEXT, price REAL, quantity INTEGER DEFAULT 0, image_url TEXT DEFAULT '', category TEXT DEFAULT 'Разное');")
        cur.execute("CREATE TABLE IF NOT EXISTS orders (id SERIAL PRIMARY KEY, user_id BIGINT, username TEXT, items TEXT, total REAL, status TEXT DEFAULT 'new', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
        cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);")
    else:
        cur.execute("CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, username TEXT, joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cur.execute("CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price REAL, quantity INTEGER DEFAULT 0, image_url TEXT DEFAULT '', category TEXT DEFAULT 'Разное')")
        cur.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id BIGINT, username TEXT, items TEXT, total REAL, status TEXT DEFAULT 'new', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")

    try:
        if DATABASE_URL:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS public_token TEXT")
        else:
            cols = [row[1] for row in cur.execute("PRAGMA table_info(orders)").fetchall()]
            if 'public_token' not in cols:
                cur.execute("ALTER TABLE orders ADD COLUMN public_token TEXT")
    except Exception as e:
        print(f"Миграция public_token: {e}", flush=True)

    conn.commit()
    cur.close()
    conn.close()


init_db()

if TOKEN:
    try:
        bot.remove_webhook()
        webhook_url = f"{RENDER_URL.rstrip('/')}/webhook"
        bot.set_webhook(url=webhook_url)
        print(f"Вебхук установлен: {webhook_url}", flush=True)
    except Exception as e:
        print(f"Ошибка установки вебхука: {e}", flush=True)
else:
    print("ВНИМАНИЕ: переменная BOT_TOKEN не задана!", flush=True)


@flask_app.route('/')
def index():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    file_path = os.path.join(base_dir, 'index.html')
    if os.path.exists(file_path):
        resp = send_file(file_path)
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return resp
    return "Файл index.html не найден", 404


@flask_app.route('/api/session', methods=['GET'])
def api_session():
    """Кто я: гость, пользователь Telegram или админ (по паролю)."""
    try:
        uid, uname, verified = resolve_request_user()
        return jsonify({
            'authenticated': bool(verified),
            'is_admin': is_admin_request(),
            'user_id': uid if verified else None,
            'username': uname if verified else None,
        })
    except Exception as e:
        return jsonify({'authenticated': False, 'is_admin': False, 'error': str(e)}), 200


@flask_app.route('/webhook', methods=['POST'])
def webhook():
    if request.headers.get('content-type') == 'application/json':
        json_string = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_string)
        bot.process_new_updates([update])
        return '', 200
    return 'Forbidden', 403


@bot.message_handler(commands=['start'])
def send_welcome(message):
    user_id = message.from_user.id
    username = message.from_user.username or message.from_user.first_name or "Неизвестен"

    conn = get_db_connection()
    cur = conn.cursor()
    if DATABASE_URL:
        db_execute(
            cur,
            "INSERT INTO users (user_id, username) VALUES (?, ?) ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username",
            (user_id, username)
        )
    else:
        db_execute(cur, "INSERT OR REPLACE INTO users (user_id, username) VALUES (?, ?)", (user_id, username))
    conn.commit()
    cur.close()
    conn.close()

    markup = telebot.types.InlineKeyboardMarkup()
    web_app = telebot.types.WebAppInfo(url=RENDER_URL)
    markup.add(telebot.types.InlineKeyboardButton("🛍 Открыть C-opt EST", web_app=web_app))

    bot.send_message(
        message.chat.id,
        "👋 Добро пожаловать в C-opt EST!\n\nНажмите кнопку ниже, чтобы открыть.",
        reply_markup=markup
    )


@bot.callback_query_handler(func=lambda call: True)
def handle_all_callbacks(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    if call.from_user.id != ADMIN_ID:
        return

    data = call.data or ''
    if not data.startswith('order_'):
        return

    parts = data.split('_')
    if len(parts) < 3:
        return

    action = parts[1]
    try:
        order_id = int(parts[2])
    except ValueError:
        return

    conn = get_db_connection()
    cur = conn.cursor()
    db_execute(cur, "SELECT * FROM orders WHERE id = ?", (order_id,))
    order = cur.fetchone()

    if not order:
        cur.close()
        conn.close()
        return

    current_status = order['status'] if isinstance(order, dict) else order[5]
    username = order['username'] if isinstance(order, dict) else order[2]
    user_id = order['user_id'] if isinstance(order, dict) else order[1]
    items_desc = order['items'] if isinstance(order, dict) else order[3]
    total = order['total'] if isinstance(order, dict) else order[4]

    if action == 'confirm':
        if current_status == 'confirmed':
            cur.close()
            conn.close()
            return

        db_execute(cur, "UPDATE orders SET status = 'confirmed' WHERE id = ?", (order_id,))
        conn.commit()

        try:
            bot.edit_message_text(
                f"✅ ЗАКАЗ #{order_id} ПОДТВЕРЖДЕН\n\nПользователь: @{username}\nID: {user_id}\n\nТовары:\n{items_desc}\nИтого: {total} руб.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=None
            )
            bot.send_message(user_id, f"🎉 Ваш заказ #{order_id} подтвержден администратором и добавлен в вашу историю!")
        except Exception as e:
            print(f"Ошибка редактирования: {e}", flush=True)

    elif action == 'cancel':
        if current_status == 'cancelled':
            cur.close()
            conn.close()
            return

        try:
            lines = str(items_desc).strip().split('\n')
            for line in lines:
                match = re.search(r'•\s+(.+?)\s+x\s+(\d+)\s+шт', line)
                if match:
                    prod_name = match.group(1).strip()
                    prod_count = int(match.group(2))
                    db_execute(cur, "UPDATE products SET quantity = quantity + ? WHERE name = ?", (prod_count, prod_name))
        except Exception as e:
            print(f"Ошибка возврата товара: {e}", flush=True)

        db_execute(cur, "UPDATE orders SET status = 'cancelled' WHERE id = ?", (order_id,))
        conn.commit()

        try:
            bot.edit_message_text(
                f"❌ ЗАКАЗ #{order_id} ОТМЕНЕН\n\nПользователь: @{username}\nID: {user_id}\n\nТовары:\n{items_desc}\nИтого: {total} руб.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=None
            )
            bot.send_message(user_id, f"😔 Ваш заказ #{order_id} был отменен администратором.")
        except Exception as e:
            print(f"Ошибка редактирования: {e}", flush=True)

    cur.close()
    conn.close()


def restock_order_items(cur, items_desc):
    """Возвращает товары на склад по тексту заказа («• Название x 2 шт»)."""
    restored = 0
    for line in str(items_desc or '').strip().split('\n'):
        match = re.search(r'•\s+(.+?)\s+x\s+(\d+)\s+шт', line)
        if match:
            qty = int(match.group(2))
            db_execute(cur, "UPDATE products SET quantity = quantity + ? WHERE name = ?",
                       (qty, match.group(1).strip()))
            restored += qty
    return restored


@flask_app.route('/api/order-status', methods=['POST'])
def change_order_status():
    """Подтверждение и отмена заказа из браузера.

    confirm → заказ попадает в выручку (статистика считает confirmed);
    cancel  → товар возвращается на склад, статус «Отменён».
    """
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    if not is_admin_request(data):
        return jsonify({'success': False, 'error': 'Доступ запрещён'}), 403

    action = str(data.get('action') or '').lower()
    if action not in ('confirm', 'cancel'):
        return jsonify({'success': False, 'error': 'Неизвестное действие'}), 400
    try:
        order_id = int(data.get('order_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Некорректный номер заказа'}), 400

    conn = get_db_connection()
    cur = conn.cursor()
    db_execute(cur, "SELECT * FROM orders WHERE id = ?", (order_id,))
    order = cur.fetchone()
    if not order:
        cur.close()
        conn.close()
        return jsonify({'success': False, 'error': 'Заказ не найден'}), 404

    status = order['status'] if isinstance(order, dict) else order[5]
    items_desc = order['items'] if isinstance(order, dict) else order[3]
    order_user = order['user_id'] if isinstance(order, dict) else order[1]
    target = 'confirmed' if action == 'confirm' else 'cancelled'

    if status == target:
        cur.close()
        conn.close()
        return jsonify({'success': True, 'status': status, 'restocked': 0, 'unchanged': True})
    if status in ('cancelled', 'archived'):
        cur.close()
        conn.close()
        return jsonify({'success': False, 'error': 'Заказ уже закрыт'}), 409

    restocked = 0
    if action == 'cancel':
        try:
            restocked = restock_order_items(cur, items_desc)
        except Exception as e:
            print(f"Не удалось вернуть товар на склад: {e}", flush=True)
    db_execute(cur, "UPDATE orders SET status = ? WHERE id = ?", (target, order_id))
    conn.commit()
    cur.close()
    conn.close()

    if order_user:
        try:
            text = (f"✅ Ваш заказ #{order_id} подтверждён." if action == 'confirm'
                    else f"❌ Ваш заказ #{order_id} отменён.")
            bot.send_message(order_user, text)
        except Exception as e:
            print(f"Уведомление клиенту не отправлено: {e}", flush=True)

    return jsonify({'success': True, 'status': target, 'restocked': restocked})


@flask_app.route('/api/user-orders', methods=['GET'])
@flask_app.route('/api/orders', methods=['GET'])
def get_user_orders():
    try:
        user_id_raw = request.args.get('user_id')
        uid_self, _, verified = resolve_request_user()

        # /api/orders — полный список только администратору.
        if request.path == '/api/orders' and not is_admin_request():
            return jsonify({'error': 'Доступ запрещён'}), 403

        # /api/user-orders — свои заказы; чужой id только админу.
        if request.path == '/api/user-orders' and not is_admin_request():
            if (not verified or not user_id_raw
                    or not str(user_id_raw).isdigit() or int(user_id_raw) != uid_self):
                return jsonify({'error': 'Доступ запрещён'}), 403

        conn = get_db_connection()
        cur = conn.cursor()

        if user_id_raw and str(user_id_raw).isdigit():
            uid_val = int(user_id_raw)
            if request.path == '/api/user-orders':
                db_execute(cur, "SELECT * FROM orders WHERE user_id = ? AND status = 'confirmed' ORDER BY id DESC", (uid_val,))
            else:
                db_execute(cur, "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (uid_val,))
        else:
            db_execute(cur, "SELECT * FROM orders ORDER BY id DESC")

        rows = cur.fetchall()
        orders = []
        for r in rows:
            r_dict = dict(r) if isinstance(r, dict) else {
                'id': r[0], 'user_id': r[1], 'username': r[2],
                'items': r[3], 'total': r[4], 'status': r[5],
                'created_at': str(r[6]) if len(r) > 6 else ''
            }

            raw_items = str(r_dict.get('items', ''))
            parsed_items = []
            for line in raw_items.strip().split('\n'):
                match = re.search(r'•\s+(.+?)\s+x\s+(\d+)\s+шт', line)
                if match:
                    parsed_items.append({
                        'name': match.group(1).strip(),
                        'cartQuantity': int(match.group(2)),
                        'quantity': int(match.group(2))
                    })

            orders.append({
                'id': r_dict.get('id'),
                'user_id': r_dict.get('user_id'),
                'username': r_dict.get('username'),
                'items': raw_items,
                'items_list': parsed_items,
                'total': float(r_dict.get('total', 0)),
                'status': r_dict.get('status', 'new'),
                'created_at': str(r_dict.get('created_at') or r_dict.get('createdAt') or '')
            })

        cur.close()
        conn.close()
        return jsonify(orders)
    except Exception as e:
        print(f"Ошибка получения заказов: {e}", flush=True)
        return jsonify({'error': str(e)}), 500


@flask_app.route('/api/admin-stats', methods=['GET'])
def get_admin_stats():
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        db_execute(cur, "SELECT items, total FROM orders WHERE status = 'confirmed'")
        rows = cur.fetchall()

        orders_from_db = len(rows)
        revenue_from_db = 0.0
        items_from_db = 0

        for row in rows:
            r_total = row['total'] if isinstance(row, dict) else row[1]
            r_items = row['items'] if isinstance(row, dict) else row[0]

            revenue_from_db += float(r_total or 0)
            if r_items:
                matches = re.findall(r'x\s+(\d+)\s+шт', str(r_items))
                for m in matches:
                    items_from_db += int(m)

        m_rev = get_setting(cur, 'manual_revenue', None)
        m_items = get_setting(cur, 'manual_items_sold', None)
        m_orders = get_setting(cur, 'manual_orders_count', None)

        base_revenue = int(float(m_rev)) if m_rev is not None else 0
        base_items = int(float(m_items)) if m_items is not None else 0
        base_orders = int(float(m_orders)) if m_orders is not None else 0

        cur.close()
        conn.close()

        return jsonify({
            'total_revenue': base_revenue + int(revenue_from_db),
            'items_sold': base_items + items_from_db,
            'total_orders': base_orders + orders_from_db
        })
    except Exception as e:
        print(f"Ошибка получения статистики: {e}", flush=True)
        return jsonify({'total_revenue': 0, 'items_sold': 0, 'total_orders': 0, 'error': str(e)}), 500


@flask_app.route('/api/admin-stats/clear', methods=['POST'])
def clear_admin_stats():
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    if not is_admin_request(data):
        return jsonify({'success': False, 'error': 'Доступ запрещён'}), 403
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        db_execute(cur, "DELETE FROM settings WHERE key IN ('manual_revenue', 'manual_items_sold', 'manual_orders_count')")
        db_execute(cur, "UPDATE orders SET status = 'archived' WHERE status = 'confirmed'")
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@flask_app.route('/api/admin-stats/edit', methods=['POST'])
def edit_admin_stats():
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    if not is_admin_request(data):
        return jsonify({'success': False, 'error': 'Доступ запрещён'}), 403
    try:
        new_revenue = int(float(data.get('total_revenue', 0)))
        new_items = int(float(data.get('items_sold', 0)))
        new_orders = int(float(data.get('total_orders', 0)))

        conn = get_db_connection()
        cur = conn.cursor()
        set_setting(cur, 'manual_revenue', str(new_revenue))
        set_setting(cur, 'manual_items_sold', str(new_items))
        set_setting(cur, 'manual_orders_count', str(new_orders))
        conn.commit()
        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'total_revenue': new_revenue,
            'items_sold': new_items,
            'total_orders': new_orders
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@flask_app.route('/api/order', methods=['POST'])
def create_order():
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        user_id, username, verified = resolve_request_user(data)
        if not verified:
            # Заказ из обычного браузера: личность — ник, который ввёл покупатель.
            raw_nick = str(data.get('username') or '').strip().lstrip('@')
            if not re.fullmatch(r'[A-Za-z0-9_]{4,32}', raw_nick):
                return jsonify({'success': False,
                                'error': 'Укажите ник в Telegram: 4–32 символа, латиница, цифры и _'}), 400
            user_id, username = 0, raw_nick
        cart = data.get('cart', [])

        if isinstance(cart, str):
            try:
                cart = json.loads(cart)
            except Exception:
                cart = []

        if not cart:
            return jsonify({'success': False, 'error': 'Корзина пуста'}), 400

        conn = get_db_connection()
        cur = conn.cursor()

        if user_id:
            if DATABASE_URL:
                db_execute(
                    cur,
                    "INSERT INTO users (user_id, username) VALUES (?, ?) ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username",
                    (user_id, username)
                )
            else:
                db_execute(cur, "INSERT OR REPLACE INTO users (user_id, username) VALUES (?, ?)", (user_id, username))

        for item in cart:
            p_id = item.get('id')
            qty = int(item.get('cartQuantity', item.get('quantity', 1)))
            name = item.get('name', 'Товар')

            if p_id:
                db_execute(cur, "SELECT name, quantity FROM products WHERE id = ?", (p_id,))
            else:
                db_execute(cur, "SELECT name, quantity FROM products WHERE name = ?", (name,))

            prod = cur.fetchone()
            if prod:
                stock = prod['quantity'] if isinstance(prod, dict) else prod[1]
                p_name = prod['name'] if isinstance(prod, dict) else prod[0]
                if qty <= 0:
                    cur.close()
                    conn.close()
                    return jsonify({'success': False, 'error': "Некорректное количество товара"}), 400
                if qty > stock:
                    cur.close()
                    conn.close()
                    return jsonify({'success': False, 'error': f"Товара '{p_name}' осталось только {stock} шт."}), 400
            else:
                cur.close()
                conn.close()
                return jsonify({'success': False, 'error': f"Товар '{name}' не найден в базе"}), 400

        total = 0.0
        items_text = ""
        items_client_text = ""

        for item in cart:
            price = float(item.get('price', 0))
            qty = int(item.get('cartQuantity', item.get('quantity', 1)))
            name = item.get('name', 'Товар')
            p_id = item.get('id')

            total += price * qty
            items_text += f"• {name} x {qty} шт. (по {price:g} руб.)\n"
            items_client_text += f"• {name} x {qty} шт.\n"

            if p_id:
                if DATABASE_URL:
                    db_execute(cur, "UPDATE products SET quantity = GREATEST(0, quantity - ?) WHERE id = ?", (qty, p_id))
                else:
                    db_execute(cur, "UPDATE products SET quantity = MAX(0, quantity - ?) WHERE id = ?", (qty, p_id))
            else:
                if DATABASE_URL:
                    db_execute(cur, "UPDATE products SET quantity = GREATEST(0, quantity - ?) WHERE name = ?", (qty, name))
                else:
                    db_execute(cur, "UPDATE products SET quantity = MAX(0, quantity - ?) WHERE name = ?", (qty, name))

        total_out = int(total) if total.is_integer() else round(total, 2)

        if DATABASE_URL:
            cur.execute(
                "INSERT INTO orders (user_id, username, items, total, status) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (user_id, username, items_text, total_out, 'new')
            )
            order_id = cur.fetchone()['id']
        else:
            cur.execute(
                "INSERT INTO orders (user_id, username, items, total, status) VALUES (?, ?, ?, ?, ?)",
                (user_id, username, items_text, total_out, 'new')
            )
            order_id = cur.lastrowid

        order_url = None
        if not user_id:
            # Заказ из браузера: даём покупателю персональную ссылку на статус.
            token = secrets.token_urlsafe(18)
            db_execute(cur, "UPDATE orders SET public_token = ? WHERE id = ?",
                       (hashlib.sha256(token.encode('utf-8')).hexdigest(), order_id))
            order_url = f"{RENDER_URL.rstrip('/')}/o/{order_id}?t={token}"

        conn.commit()
        cur.close()
        conn.close()

        markup = telebot.types.InlineKeyboardMarkup()
        btn_confirm = telebot.types.InlineKeyboardButton("✅ Подтвердить", callback_data=f"order_confirm_{order_id}")
        btn_cancel = telebot.types.InlineKeyboardButton("❌ Отменить", callback_data=f"order_cancel_{order_id}")
        markup.add(btn_confirm, btn_cancel)

        admin_text = f"🆕 НОВЫЙ ЗАКАЗ #{order_id}\n\nПользователь: @{username} (ID: {user_id})\n\nТовары:\n{items_text}\n💰 Итого: {total_out} руб."
        try:
            bot.send_message(ADMIN_ID, admin_text, reply_markup=markup)
        except Exception as e:
            print(f"Ошибка отправки админу: {e}", flush=True)

        client_text = (
            f"🎉 Ваш заказ успешно оформлен!\n\n"
            f"🔢 Номер заказа: #{order_id}\n\n"
            f"📦 Состав заказа:\n{items_client_text}\n"
            f"💰 Итого к оплате: {total_out} руб.\n\n"
            f"⏳ Ожидайте подтверждения от администратора."
        )
        if user_id:
            try:
                bot.send_message(user_id, client_text)
            except Exception as e:
                print(f"Ошибка отправки клиенту: {e}", flush=True)

        return jsonify({'success': True, 'order_id': order_id, 'order_url': order_url})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@flask_app.route('/api/products', methods=['GET', 'POST'])
@flask_app.route('/api/update-product', methods=['POST'])
@flask_app.route('/api/add-product', methods=['POST'])
def handle_products():
    if request.method == 'GET':
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT * FROM products ORDER BY id DESC")
            products = [dict(row) for row in cur.fetchall()]
            cur.close()
            conn.close()
            resp = jsonify(products)
            resp.headers['Cache-Control'] = 'no-store'
            return resp
        except Exception as e:
            print(f"Ошибка получения товаров: {e}", flush=True)
            return jsonify({'error': str(e)}), 500

    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        if not is_admin_request(data):
            return jsonify({'success': False, 'error': 'Доступ запрещён'}), 403

        product_id = data.get('id')
        name = data.get('name')
        price = data.get('price')
        quantity = data.get('quantity', 0)
        image_url = data.get('image_url', '')
        category = data.get('category')

        if not name or price is None or str(price).strip() == '':
            return jsonify({'success': False, 'error': 'Заполните название и цену'}), 400

        if not category or category == 'Разное':
            category = detect_category(str(name))

        conn = get_db_connection()
        cur = conn.cursor()

        if product_id:
            db_execute(
                cur,
                "UPDATE products SET name = ?, price = ?, quantity = ?, image_url = ?, category = ? WHERE id = ?",
                (str(name).strip(), float(price), int(quantity), str(image_url).strip(), category, int(product_id))
            )
        else:
            db_execute(
                cur,
                "INSERT INTO products (name, price, quantity, image_url, category) VALUES (?, ?, ?, ?, ?)",
                (str(name).strip(), float(price), int(quantity), str(image_url).strip(), category)
            )

        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@flask_app.route('/api/delete-product', methods=['POST'])
def delete_product():
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        if not is_admin_request(data):
            return jsonify({'success': False, 'error': 'Доступ запрещён'}), 403

        product_id = data.get('id')
        if not product_id:
            return jsonify({'success': False, 'error': 'ID товара не передан'}), 400

        conn = get_db_connection()
        cur = conn.cursor()
        db_execute(cur, "DELETE FROM products WHERE id = ?", (int(product_id),))
        conn.commit()
        cur.close()
        conn.close()

        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@flask_app.route('/api/upload-image', methods=['POST'])
def upload_image():
    try:
        if not is_admin_request(request.form.to_dict()):
            return jsonify({'error': 'Доступ запрещён'}), 403

        if 'image' not in request.files:
            return jsonify({'error': 'Файл не найден'}), 400
        file = request.files['image']
        if file.filename == '':
            return jsonify({'error': 'Файл не выбран'}), 400

        filename = secure_filename(file.filename)
        unique_filename = f"{int(time.time())}_{filename}"
        filepath = os.path.join(UPLOAD_FOLDER, unique_filename)
        file.save(filepath)

        return jsonify({'image_url': f"/{filepath}"})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@flask_app.route('/api/upload-pdf', methods=['POST'])
def api_upload_pdf():
    """Разбор накладной: возвращает найденные позиции, в базу НЕ пишет."""
    try:
        if not is_admin_request(request.form.to_dict()):
            return jsonify({'error': 'Доступ запрещён'}), 403

        file = request.files.get('file')
        if file is None or not file.filename:
            return jsonify({'error': 'Файл не выбран'}), 400

        try:
            markup_rubles = float(str(request.form.get('markup_rubles', '0')).replace(',', '.') or 0)
        except ValueError:
            markup_rubles = 0.0

        reader = PyPDF2.PdfReader(file)
        full_text = "\n".join((page.extract_text() or "") for page in reader.pages)

        items, stats = parse_invoice_text(full_text)
        if not items:
            return jsonify({
                'success': False,
                'error': 'Не удалось найти позиции. Если PDF — скан (картинка), текст из него не извлекается: нужен текстовый PDF или Excel.',
                'stats': stats,
            }), 422

        conn = get_db_connection()
        cur = conn.cursor()
        for item in items:
            item['category'] = detect_category(item['name'])
            rule_price = PRICE_RULES.get(item['category'])
            markup = PRICE_MARKUP.get(item['category'], 0) + markup_rubles
            if rule_price is not None:
                item['price'] = round(rule_price, 2)
                item['price_rule'] = True
                item['price_markup'] = 0
            else:
                item['price'] = round(item['price'] + markup, 2)
                item['price_rule'] = False
                item['price_markup'] = round(markup, 2)
            db_execute(cur, "SELECT quantity FROM products WHERE LOWER(name) = LOWER(?)", (item['name'],))
            row = cur.fetchone()
            if row is None:
                item['exists'] = False
                item['current_qty'] = 0
            else:
                item['exists'] = True
                item['current_qty'] = row['quantity'] if isinstance(row, dict) else row[0]
        cur.close()
        conn.close()

        return jsonify({'success': True, 'items': items, 'stats': stats})
    except Exception as e:
        return jsonify({'error': f'Не удалось прочитать PDF: {e}'}), 500


@flask_app.route('/api/upload-pdf/confirm', methods=['POST'])
def api_upload_pdf_confirm():
    """Импорт проверенных позиций в каталог."""
    data = request.get_json(silent=True) or {}
    if not is_admin_request(data):
        return jsonify({'error': 'Доступ запрещён'}), 403

    items = data.get('items') or []
    if not isinstance(items, list) or not items:
        return jsonify({'error': 'Нет позиций для импорта'}), 400

    added = updated = skipped = 0
    conn = get_db_connection()
    cur = conn.cursor()
    for item in items:
        name = str(item.get('name') or '').strip()
        try:
            price = float(item.get('price') or 0)
            qty = int(float(item.get('qty') or 0))
        except (TypeError, ValueError):
            skipped += 1
            continue
        if len(name) < 2 or qty <= 0 or price < 0:
            skipped += 1
            continue

        category = item.get('category') or detect_category(name)
        db_execute(cur, "SELECT id FROM products WHERE LOWER(name) = LOWER(?)", (name,))
        row = cur.fetchone()
        if row is None:
            db_execute(cur, "INSERT INTO products (name, price, quantity, category) VALUES (?, ?, ?, ?)",
                       (name, price, qty, category))
            added += 1
        else:
            p_id = row['id'] if isinstance(row, dict) else row[0]
            db_execute(cur, "UPDATE products SET price = ?, quantity = quantity + ?, category = ? WHERE id = ?",
                       (price, qty, category, p_id))
            updated += 1

    conn.commit()
    cur.close()
    conn.close()
    return jsonify({'success': True, 'added': added, 'updated': updated, 'skipped': skipped})


@flask_app.route('/api/broadcast', methods=['POST'])
def send_broadcast():
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        if not is_admin_request(data):
            return jsonify({'success': False, 'error': 'Доступ запрещён'}), 403

        message_text = data.get('message') or data.get('text')
        if not message_text:
            return jsonify({'success': False, 'error': 'Текст сообщения не может быть пустым'}), 400

        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users")
        users = cur.fetchall()
        cur.close()
        conn.close()

        sent_count, fail_count = 0, 0
        markup = telebot.types.InlineKeyboardMarkup()
        web_app = telebot.types.WebAppInfo(url=RENDER_URL)
        markup.add(telebot.types.InlineKeyboardButton("🛍 Открыть каталог", web_app=web_app))

        for u in users:
            uid = u['user_id'] if isinstance(u, dict) else u[0]
            try:
                bot.send_message(uid, message_text, reply_markup=markup)
                sent_count += 1
                time.sleep(0.05)
            except Exception as e:
                print(f"Ошибка отправки пользователю {uid}: {e}", flush=True)
                fail_count += 1

        return jsonify({'success': True, 'sent': sent_count, 'failed': fail_count})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    flask_app.run(host='0.0.0.0', port=port)
