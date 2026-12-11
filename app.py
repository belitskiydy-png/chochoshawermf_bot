"""ЧО-ЧО ШАВЕРМА: сайт, приём заказов, оплата СБП через ЮKassa и Telegram-бот."""
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import requests
from flask import Flask, jsonify, request

BASE = Path(__file__).resolve().parent
TEMPLATE = (BASE / "index.html").read_text(encoding="utf-8")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# Поддерживаем оба имени, чтобы не ломать уже настроенный Render.
KITCHEN_CHAT_ID = os.environ.get("CHAT_ID") or os.environ.get("KITCHEN_CHAT_ID", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
# Тестовый ShopID из кабинета ЮKassa; на хостинге можно переопределить переменной окружения.
YOOKASSA_SHOP_ID = os.environ.get("YOOKASSA_SHOP_ID", "1562603").strip()
YOOKASSA_SECRET_KEY = os.environ.get("YOOKASSA_SECRET_KEY", "").strip()
DB_PATH = os.environ.get("DB_PATH", str(BASE / "orders.sqlite3"))
ADDRESS = os.environ.get("ADDRESS") or "Санкт-Петербург, Новочеркасский проспект, 40"
PHONE = os.environ.get("PHONE") or "+7 (966) 859-03-61"
PHONE_TEL = "+" + re.sub(r"\D", "", PHONE)
BOT_USERNAME = os.environ.get("BOT_USERNAME") or "YOUR_BOT_USERNAME"
VK_URL = os.environ.get("VK_URL") or "#"
WHATSAPP_URL = os.environ.get("WHATSAPP_URL") or "#"

# Добавки конструктора: название и значение по умолчанию. Должны совпадать с const ING в index.html.
ING = [("Огурцы", 1), ("Помидоры", 1), ("Капуста", 1), ("Морковь по-корейски", 1),
       ("Халапеньо", 0), ("Соус", 1)]

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("chocho")


def load_prices(text):
    """Читает позиции меню из index.html: ['Название','описание','цена'] или 'цена1 / цена2'."""
    prices = {}
    for name, price in re.findall(r"\['([^']+)','[^']*','(\d+(?: / \d+)?)'", text):
        parts = [int(x) for x in price.split(" / ")]
        if len(parts) == 2:
            sizes = ("стандарт", "двойной") if name.startswith("Доннер") else ("стандарт", "XXL")
            prices[name] = {sizes[0]: parts[0], sizes[1]: parts[1]}
        else:
            prices[name] = {"": parts[0]}
    return prices


PRICES = load_prices(TEMPLATE)
log.info("Позиций в меню: %s", len(PRICES))

PAGE = TEMPLATE
for key, value in {"{{ADDRESS}}": ADDRESS, "{{PHONE}}": PHONE, "{{PHONE_TEL}}": PHONE_TEL,
                   "{{BOT_USERNAME}}": BOT_USERNAME, "{{VK_URL}}": VK_URL,
                   "{{WHATSAPP_URL}}": WHATSAPP_URL}.items():
    PAGE = PAGE.replace(key, html.escape(value))

app = Flask(__name__)
_db_lock = threading.Lock()


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_json TEXT NOT NULL,
            total INTEGER NOT NULL,
            payment_id TEXT UNIQUE,
            payment_url TEXT,
            payment_method TEXT NOT NULL DEFAULT 'sbp',
            status TEXT NOT NULL DEFAULT 'pending',
            notified INTEGER NOT NULL DEFAULT 0,
            notification_attempts INTEGER NOT NULL DEFAULT 0,
            notification_next_attempt_at TEXT,
            notification_claimed_at TEXT,
            notification_last_error TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        # Миграция существующей SQLite без потери заказов.
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
        additions = {
            "payment_method": "TEXT NOT NULL DEFAULT 'sbp'",
            "notification_attempts": "INTEGER NOT NULL DEFAULT 0",
            "notification_next_attempt_at": "TEXT",
            "notification_claimed_at": "TEXT",
            "notification_last_error": "TEXT",
        }
        for column, definition in additions.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {column} {definition}")
        conn.execute("""UPDATE orders
                         SET notified=0, notification_claimed_at=NULL
                         WHERE status='paid' AND notified=2
                           AND notification_claimed_at IS NULL""")
        conn.execute("""UPDATE orders SET notification_next_attempt_at=CURRENT_TIMESTAMP
                         WHERE status='paid' AND notified=0
                           AND notification_next_attempt_at IS NULL""")


init_db()


def tg(method, **params):
    return requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=params, timeout=15)


def set_webhook():
    if BOT_TOKEN and PUBLIC_URL:
        try:
            log.info("setWebhook: %s", tg("setWebhook", url=PUBLIC_URL + "/tg").text)
        except requests.RequestException as exc:
            log.error("setWebhook не выполнен: %s", exc)


set_webhook()


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


@app.get("/")
def index():
    return PAGE


@app.get("/health")
def health():
    return "ok"


@app.route("/tg", methods=["POST"])
def telegram_update():
    msg = (request.get_json(silent=True) or {}).get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    if chat_id and msg.get("text", "").startswith("/start") and BOT_TOKEN:
        try:
            tg("sendMessage", chat_id=chat_id, text="Здравствуйте! Оформить заказ можно на сайте.")
        except requests.RequestException as exc:
            log.error("Ответ на /start не отправлен: %s", exc)
    return "ok"


def fmt(n):
    return f"{n:,}".replace(",", " ") + " ₽"


def format_order_time(created_at):
    try:
        # SQLite CURRENT_TIMESTAMP хранится в UTC.
        dt = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return created_at or "не указано"


def card(order_id, order_data, total, created_at, payment_method="sbp", paid=False):
    e = html.escape
    mode = order_data["mode"]
    head = "<b>ДОСТАВКА</b>" if mode == "delivery" else "<b>Самовывоз</b>"
    where = (f"Адрес доставки: {e(order_data['address'])}" if mode == "delivery"
             else f"Адрес ресторана: {e(ADDRESS)}")
    if payment_method == "sbp":
        payment_line = "<b>Способ оплаты: СБП</b>"
        status_line = "<b>Статус оплаты: успешно оплачено</b>" if paid else "<b>Статус оплаты: ожидает оплаты</b>"
    else:
        payment_line = "<b>Способ оплаты: " + ("наличными курьеру" if payment_method == "cash" else "в заведении") + "</b>"
        status_line = "<b>Статус оплаты: при получении</b>"
    item_count = sum(line["qty"] for line in order_data["lines"])
    out = [
        f"<b>Заказ №{order_id}</b>",
        f"Дата и время: {format_order_time(created_at)}",
        head, where, payment_line, status_line,
        f"Количество товаров: {item_count} шт.", ""
    ]
    for line in order_data["lines"]:
        title = e(line["title"]) + (f", {e(line['size'])}" if line["size"] else "")
        out.append(f"• {title} × {line['qty']} — {fmt(line['line_sum'])}")
        if line["adds"]:
            out.append("   + " + e(", ".join(line["adds"])))
        if line["removes"]:
            out.append("   − без: " + e(", ".join(line["removes"])))
    out += ["", f"<b>Итого: {fmt(total)}</b>", "",
            f"Имя: {e(order_data['name'])}", f"Телефон: {e(order_data['phone'])}",
            f"Комментарий: {e(order_data['comment']) or '—'}"]
    return "\n".join(out)


def send_order_notification(order_id, order_data, total, created_at, payment_method, paid=False):
    if not BOT_TOKEN or not KITCHEN_CHAT_ID:
        log.error("BOT_TOKEN или CHAT_ID не задан: заказ %s не отправлен в Telegram", order_id)
        return False
    try:
        response = tg("sendMessage", chat_id=KITCHEN_CHAT_ID,
                      text=card(order_id, order_data, total, created_at, payment_method, paid),
                      parse_mode="HTML")
        if not response.ok or not (response.json() or {}).get("ok"):
            log.error("Telegram отклонил заказ %s: %s", order_id, response.text)
            return False
        return True
    except requests.RequestException as exc:
        log.error("Telegram недоступен для заказа %s: %s", order_id, exc)
        return False


def send_paid_order(order_id, order_data, total, created_at):
    return send_order_notification(order_id, order_data, total, created_at, "sbp", paid=True)


def claim_notification(order_id):
    """Атомарно захватывает outbox-запись; параллельные webhook не отправят одно и то же одновременно."""
    now = datetime.now(timezone.utc)
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")
    stale_s = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM orders WHERE id=? AND status='paid'", (order_id,)).fetchone()
        if not row or row["notified"] == 1:
            return None
        due = (row["notified"] == 0 and
               (not row["notification_next_attempt_at"] or row["notification_next_attempt_at"] <= now_s))
        stale = (row["notified"] == 2 and row["notification_claimed_at"] and
                 row["notification_claimed_at"] <= stale_s)
        if not (due or stale):
            return None
        conn.execute("""UPDATE orders SET notified=2, notification_claimed_at=?
                        WHERE id=?""", (now_s, order_id))
        return dict(row)


def deliver_paid_notification(order_id):
    row = claim_notification(order_id)
    if row is None:
        current = get_order(order_id)
        return "sent" if current and current["notified"] == 1 else "pending"
    order_data = json.loads(row["order_json"])
    sent = send_paid_order(order_id, order_data, row["total"], row["created_at"])
    if sent:
        with db() as conn:
            conn.execute("""UPDATE orders SET notified=1, notification_claimed_at=NULL,
                            notification_last_error=NULL WHERE id=? AND notified=2""", (order_id,))
        return "sent"
    attempts = int(row["notification_attempts"] or 0) + 1
    delay = min(3600, 30 * (2 ** min(attempts - 1, 7)))
    next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.execute("""UPDATE orders SET notified=0, notification_attempts=?,
                        notification_next_attempt_at=?, notification_claimed_at=NULL,
                        notification_last_error='Telegram send failed'
                        WHERE id=? AND notified=2""", (attempts, next_at, order_id))
    return "pending"


def retry_due_notifications():
    now_s = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    stale_s = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        rows = conn.execute("""SELECT id FROM orders
            WHERE status='paid' AND (
                (notified=0 AND (notification_next_attempt_at IS NULL OR notification_next_attempt_at<=?))
                OR (notified=2 AND notification_claimed_at<=?)
            ) ORDER BY id LIMIT 25""", (now_s, stale_s)).fetchall()
    for row in rows:
        try:
            deliver_paid_notification(row["id"])
        except Exception:
            log.exception("Ошибка повторной отправки Telegram для заказа %s", row["id"])


def notification_worker():
    while True:
        try:
            retry_due_notifications()
        except Exception:
            log.exception("Ошибка фоновой очереди Telegram")
        time.sleep(max(5, int(os.environ.get("NOTIFICATION_RETRY_INTERVAL_SECONDS", "15"))))


def start_notification_worker():
    if os.environ.get("ENABLE_NOTIFICATION_WORKER", "true").lower() in ("0", "false", "no"):
        return
    thread = threading.Thread(target=notification_worker, name="telegram-outbox", daemon=True)
    thread.start()


def yookassa_request(method, path, payload=None):
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        raise RuntimeError("Оплата не настроена: добавьте YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY.")
    response = requests.request(
        method,
        "https://api.yookassa.ru/v3" + path,
        auth=(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
        headers={"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"},
        json=payload,
        timeout=25,
    )
    if not response.ok:
        log.error("Ошибка ЮKassa %s: %s", response.status_code, response.text[:1000])
        raise RuntimeError("ЮKassa не смогла создать или проверить платёж. Проверьте настройки магазина.")
    return response.json()


def order_payload(data):
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    mode = data.get("mode")
    address = (data.get("address") or "").strip()
    comment = (data.get("comment") or "").strip()
    items = data.get("items") or []

    if len(name) < 2 or sum(c.isdigit() for c in phone) < 10:
        raise ValueError("Укажите имя и телефон.")
    if mode not in ("pickup", "delivery") or (mode == "delivery" and not address):
        raise ValueError("Укажите способ получения и адрес доставки.")
    if not isinstance(items, list) or not items:
        raise ValueError("Корзина пуста.")

    lines, total = [], 0
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("В заказе есть неизвестная позиция.")
        title = it.get("title", "")
        size = it.get("size") or ""
        qty = it.get("q")
        mods = it.get("mods") or []
        if title not in PRICES or size not in PRICES[title] or not isinstance(qty, int) or not 1 <= qty <= 50:
            raise ValueError("В заказе есть неизвестная позиция.")
        if not isinstance(mods, list) or (mods and (len(mods) != len(ING) or any(not isinstance(v, int) or not 0 <= v <= 10 for v in mods))):
            raise ValueError("Неверные добавки.")
        line_sum = PRICES[title][size] * qty
        total += line_sum
        adds = [f"{ING[k][0]} ×{v}" for k, v in enumerate(mods) if v > ING[k][1]] if mods else []
        removes = [ING[k][0] for k, v in enumerate(mods) if v < ING[k][1]] if mods else []
        lines.append({"title": title, "size": size, "qty": qty, "line_sum": line_sum,
                      "adds": adds, "removes": removes})
    if total <= 0:
        raise ValueError("Не удалось рассчитать сумму заказа.")
    return {"name": name, "phone": phone, "mode": mode, "address": address,
            "comment": comment, "lines": lines}, total


def get_order(order_id):
    with db() as conn:
        return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def verify_and_finalize(order_id, expected_payment_id=None):
    row = get_order(order_id)
    if not row or not row["payment_id"]:
        return "not_found"
    if expected_payment_id and expected_payment_id != row["payment_id"]:
        log.warning("Webhook payment id does not match order %s", order_id)
        return "payment_mismatch"

    payment = yookassa_request("GET", "/payments/" + row["payment_id"])
    if payment.get("id") != row["payment_id"]:
        return "payment_mismatch"
    if payment.get("status") == "canceled":
        with db() as conn:
            conn.execute("UPDATE orders SET status='canceled' WHERE id=? AND status!='paid'", (order_id,))
        return "canceled"
    if payment.get("status") != "succeeded" or not payment.get("paid"):
        return "pending"

    method = (payment.get("payment_method") or {}).get("type")
    if method != "sbp":
        log.error("Заказ %s: ожидался СБП, получен метод %s", order_id, method)
        return "payment_method_mismatch"
    metadata_order_id = (payment.get("metadata") or {}).get("order_id")
    if metadata_order_id and str(metadata_order_id) != str(order_id):
        return "payment_mismatch"

    paid_value = Decimal(str((payment.get("amount") or {}).get("value", "0")))
    if paid_value != Decimal(row["total"]).quantize(Decimal("0.01")):
        log.error("Сумма платежа не совпала с заказом %s", order_id)
        return "amount_mismatch"
    if (payment.get("amount") or {}).get("currency") != "RUB":
        return "currency_mismatch"

    with db() as conn:
        current = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not current:
            return "not_found"
        if current["status"] != "paid":
            conn.execute("""UPDATE orders SET status='paid',
                            notification_next_attempt_at=COALESCE(notification_next_attempt_at, CURRENT_TIMESTAMP)
                            WHERE id=?""", (order_id,))

    result = deliver_paid_notification(order_id)
    return "paid" if result == "sent" else "paid_notification_pending"


@app.route("/order", methods=["POST", "OPTIONS"])
def order():
    if request.method == "OPTIONS":
        return ("", 204)
    try:
        data = request.get_json(silent=True) or {}
        order_data, total = order_payload(data)
        mode = data.get("mode")
        payment_method = data.get("payment")
        if payment_method not in ("sbp", "venue", "cash"):
            raise ValueError("Выберите способ оплаты.")
        if mode == "pickup" and payment_method == "cash":
            raise ValueError("Для самовывоза выберите оплату в заведении или СБП.")
        if mode == "delivery" and payment_method == "venue":
            raise ValueError("Для доставки выберите наличные или СБП.")

        with db() as conn:
            cur = conn.execute("""INSERT INTO orders
                (order_json, total, payment_method, status)
                VALUES (?, ?, ?, ?)""",
                (json.dumps(order_data, ensure_ascii=False), total, payment_method,
                 "creating" if payment_method == "sbp" else "accepted"))
            order_id = cur.lastrowid

        if payment_method != "sbp":
            row = get_order(order_id)
            if BOT_TOKEN and KITCHEN_CHAT_ID:
                sent = send_order_notification(order_id, order_data, total, row["created_at"],
                                                payment_method, paid=False)
                if not sent:
                    with db() as conn:
                        conn.execute("UPDATE orders SET status='notification_failed' WHERE id=?", (order_id,))
                    return jsonify(ok=False, error="Не удалось отправить заказ в Telegram. Попробуйте ещё раз."), 502
                with db() as conn:
                    conn.execute("UPDATE orders SET notified=1 WHERE id=?", (order_id,))
            else:
                log.warning("BOT_TOKEN или CHAT_ID не заданы: заказ %s не отправлен", order_id)
            return jsonify(ok=True, id=order_id, total=total)

        if not PUBLIC_URL.startswith("https://"):
            with db() as conn:
                conn.execute("UPDATE orders SET status='payment_error' WHERE id=?", (order_id,))
            return jsonify(ok=False, error="На сайте не настроен HTTPS-адрес PUBLIC_URL."), 503

        payload = {
            "amount": {"value": f"{total:.2f}", "currency": "RUB"},
            "capture": True,
            "payment_method_data": {"type": "sbp"},
            "confirmation": {"type": "redirect", "return_url": f"{PUBLIC_URL}/payment-return?order_id={order_id}"},
            "description": f"Заказ №{order_id}",
            "metadata": {"order_id": str(order_id)},
        }
        try:
            payment = yookassa_request("POST", "/payments", payload)
            payment_id = payment.get("id")
            payment_url = (payment.get("confirmation") or {}).get("confirmation_url")
            if not payment_id or not payment_url:
                raise RuntimeError("ЮKassa не вернула ссылку для оплаты.")
            with db() as conn:
                conn.execute("""UPDATE orders SET payment_id=?, payment_url=?, status='pending'
                                WHERE id=?""", (payment_id, payment_url, order_id))
            return jsonify(ok=True, id=order_id, total=total, payment_url=payment_url)
        except Exception:
            with db() as conn:
                conn.execute("UPDATE orders SET status='payment_error' WHERE id=?", (order_id,))
            raise
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:
        log.exception("Не удалось создать платёж")
        return jsonify(ok=False, error=str(exc) or "Не удалось создать платёж."), 502


@app.route("/yookassa-webhook", methods=["POST"])
def yookassa_webhook():
    body = request.get_json(silent=True) or {}
    event = body.get("event")
    if event not in ("payment.succeeded", "payment.canceled"):
        return "ok", 200
    obj = body.get("object") or {}
    metadata = obj.get("metadata") or {}
    try:
        order_id = int(metadata.get("order_id", ""))
        result = verify_and_finalize(order_id, expected_payment_id=obj.get("id"))
        if result == "payment_mismatch":
            return "payment mismatch", 400
        if result == "not_found":
            return "order not found", 404
        # Очередь уведомлений уже сохранена в SQLite; Telegram может восстановиться позже.
        return "ok", 200
    except (TypeError, ValueError):
        return "invalid webhook", 400
    except Exception:
        log.exception("Ошибка обработки уведомления ЮKassa")
        return "error", 500


@app.get("/payment-status/<int:order_id>")
def payment_status(order_id):
    try:
        result = verify_and_finalize(order_id)
        return jsonify(status=result)
    except Exception:
        log.exception("Не удалось проверить оплату заказа %s", order_id)
        return jsonify(status="check_error"), 502


@app.get("/payment-return")
def payment_return():
    order_id = request.args.get("order_id", "")
    if not order_id.isdigit():
        return "Некорректный номер заказа.", 400
    safe_id = int(order_id)
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Проверка оплаты</title><style>body{{font:16px Arial,sans-serif;background:#f7f4ef;color:#24211e;display:grid;min-height:90vh;place-items:center;margin:0}}main{{background:white;padding:28px;border-radius:18px;max-width:440px;margin:20px;box-shadow:0 8px 35px #0001}}a{{color:#8a452b}}.muted{{color:#6e6964}}</style>
    <main><h2 id="title">Проверяем оплату…</h2><p id="status" class="muted">Не закрывайте страницу несколько секунд.</p><p><a href="/">Вернуться на сайт</a></p></main>
    <script>const id={safe_id};let tries=0;async function check(){{tries++;try{{const r=await fetch('/payment-status/'+id);const j=await r.json();if(j.status==='paid'){{document.getElementById('title').textContent='Оплата прошла!';document.getElementById('status').textContent='Заказ №'+id+' подтверждён и передан ресторану.';return}}if(j.status==='paid_notification_pending'){{document.getElementById('title').textContent='Оплата прошла!';document.getElementById('status').textContent='Заказ №'+id+' сохранён. Уведомление ресторану будет автоматически отправлено.';return}}if(j.status==='canceled'){{document.getElementById('title').textContent='Платёж отменён';document.getElementById('status').textContent='Попробуйте оформить заказ ещё раз.';return}}if(j.status==='not_found'){{document.getElementById('title').textContent='Заказ не найден';document.getElementById('status').textContent='Свяжитесь с рестораном.';return}}}}catch(e){{}}if(tries<20){{setTimeout(check,2500)}}else{{document.getElementById('status').textContent='Платёж пока обрабатывается. Обновите страницу чуть позже или свяжитесь с рестораном.'}}}}check();</script></html>"""


start_notification_worker()


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 8000)))
