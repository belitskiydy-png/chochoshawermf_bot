"""ЧО-ЧО ШАВЕРМА: сайт, приём заказов и уведомления в Telegram (оплата наличными).

Настройки задаются переменными окружения, см. README.md.
"""
import html
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, request

BASE = Path(__file__).resolve().parent
TEMPLATE = (BASE / "index.html").read_text(encoding="utf-8")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
ADDRESS = os.environ.get("ADDRESS") or "Новочеркасский проспект, 40"
PHONE = os.environ.get("PHONE") or "+7 (966) 859-03-61"
PHONE_TEL = "+" + re.sub(r"\D", "", PHONE)
BOT_USERNAME = os.environ.get("BOT_USERNAME") or "YOUR_BOT_USERNAME"
VK_URL = os.environ.get("VK_URL") or "#"
WHATSAPP_URL = os.environ.get("WHATSAPP_URL") or "#"
MSK = timezone(timedelta(hours=3))

# Добавки конструктора: название и значение по умолчанию (как const ING в index.html)
ING = [("Огурцы", 1), ("Помидоры", 1), ("Капуста", 1), ("Морковь по-корейски", 1),
       ("Халапеньо", 0), ("Соус", 1)]

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("chocho")


def load_prices(text):
    """Цены берутся из меню в index.html: ['Название','описание','цена'] или 'цена1 / цена2'."""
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
_counter = int(datetime.now(MSK).timestamp()) % 100000  # номер заказа; сбрасывается при перезапуске
_lock = threading.Lock()


def tg(method, **params):
    return requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=params, timeout=15)


def set_webhook():
    """Telegram присылает сюда /start, чтобы бот отвечал гостям."""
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


def card(order_id, mode, address, name, phone, comment, lines, total, qty):
    """Карточка заказа для Telegram (HTML)."""
    e = html.escape
    now = datetime.now(MSK).strftime("%d.%m.%Y %H:%M")
    if mode == "delivery":
        head, where, pay = "<b>ДОСТАВКА</b>", f"Адрес доставки: {e(address)}", "Оплата: наличными курьеру"
    else:
        head, where, pay = "<b>Самовывоз</b>", f"Адрес ресторана: {e(ADDRESS)}", "Оплата: наличными в заведении"
    out = [f"<b>Заказ №{order_id}</b>", f"Дата: {now}", head, where, f"<b>{pay}</b>", ""]
    for title, size, q, line_sum, adds, removes in lines:
        t = e(title) + (f", {e(size)}" if size else "")
        out.append(f"• {t} × {q} — {fmt(line_sum)}")
        if adds:
            out.append("   + " + e(", ".join(adds)))
        if removes:
            out.append("   − без: " + e(", ".join(removes)))
    out += ["", f"Позиций: {qty} шт.", f"<b>Итого: {fmt(total)}</b>", "",
            f"Имя: {e(name)}", f"Телефон: {e(phone)}", f"Комментарий: {e(comment) or '—'}"]
    return "\n".join(out)


@app.route("/order", methods=["POST", "OPTIONS"])
def order():
    global _counter
    if request.method == "OPTIONS":
        return ("", 204)
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    mode = data.get("mode")
    address = (data.get("address") or "").strip()
    comment = (data.get("comment") or "").strip()
    items = data.get("items") or []

    if len(name) < 2 or sum(c.isdigit() for c in phone) < 10:
        return jsonify(ok=False, error="Укажите имя и телефон."), 400
    if mode not in ("pickup", "delivery") or (mode == "delivery" and not address):
        return jsonify(ok=False, error="Укажите способ получения и адрес доставки."), 400

    lines, total, qty = [], 0, 0
    for it in items:
        title = it.get("title", "")
        size = it.get("size") or ""
        q = it.get("q")
        mods = it.get("mods") or []
        if title not in PRICES or size not in PRICES[title] or not isinstance(q, int) or not 1 <= q <= 50:
            return jsonify(ok=False, error="В заказе есть неизвестная позиция."), 400
        if mods and (len(mods) != len(ING) or any(not isinstance(v, int) or not 0 <= v <= 2 for v in mods)):
            return jsonify(ok=False, error="Неверные добавки."), 400
        line_sum = PRICES[title][size] * q  # сумма считается на сервере по меню
        total += line_sum
        qty += q
        adds = [f"{ING[k][0]} ×{v}" for k, v in enumerate(mods) if v > ING[k][1]] if mods else []
        removes = [ING[k][0] for k, v in enumerate(mods) if v < ING[k][1]] if mods else []
        lines.append((title, size, q, line_sum, adds, removes))
    if not lines:
        return jsonify(ok=False, error="Корзина пуста."), 400

    if not (BOT_TOKEN and CHAT_ID):
        log.error("Заказ не отправлен: не задан BOT_TOKEN или CHAT_ID")
        return jsonify(ok=False, error="Сервер заказов не настроен. Позвоните нам."), 500

    with _lock:
        _counter += 1
        order_id = str(_counter)
    text = card(order_id, mode, address, name, phone, comment, lines, total, qty)
    try:
        r = tg("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML")
    except requests.RequestException as exc:
        log.error("Telegram недоступен: %s", exc)
        return jsonify(ok=False, error="Не удалось отправить заказ. Позвоните нам."), 502
    if not r.ok:
        log.error("Telegram отклонил заказ %s: %s", order_id, r.text)
        return jsonify(ok=False, error="Не удалось отправить заказ. Позвоните нам."), 502
    log.info("Заказ %s отправлен в чат %s", order_id, CHAT_ID)
    return jsonify(ok=True, id=order_id, total=total)


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 8000)))
