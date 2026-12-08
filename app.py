"""ЧО-ЧО ШАВЕРМА: сайт, приём заказов и бот в одном приложении.

Работает на любом хостинге с Python 3.10+ или Docker. Всё настраивается переменными
окружения, см. README.md. Цены берутся из меню в index.html.
"""
import html
import logging
import os
import re
import threading
import time
from pathlib import Path

import requests
from flask import Flask, jsonify, request

BASE = Path(__file__).resolve().parent
TEMPLATE = (BASE / "index.html").read_text(encoding="utf-8")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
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
_counter = int(time.time()) % 100000  # номер заказа; сбрасывается при перезапуске
_lock = threading.Lock()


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
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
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
            tg("sendMessage", chat_id=chat_id, text=f"Здравствуйте! Бот подключён. Ваш личный chat ID: {chat_id}\nУкажите этот ID в переменной CHAT_ID на Render.")
        except requests.RequestException as exc:
            log.error("Ответ на /start не отправлен: %s", exc)
    return "ok"


def fmt(n):
    return f"{n:,}".replace(",", " ") + " ₽"


def card(order_id, mode, address, name, phone, comment, lines, total):
    e = html.escape
    head = "<b>ДОСТАВКА</b>" if mode == "delivery" else "<b>Самовывоз</b>"
    where = (f"Адрес доставки: {e(address)}" if mode == "delivery"
             else f"Адрес ресторана: {e(ADDRESS)}")
    out = [f"<b>Заказ №{order_id}</b>", head, where, ""]
    for title, size, qty, line_sum, adds, removes in lines:
        t = e(title) + (f", {e(size)}" if size else "")
        out.append(f"• {t} × {qty} — {fmt(line_sum)}")
        if adds:
            out.append("   + " + e(", ".join(adds)))
        if removes:
            out.append("   − без: " + e(", ".join(removes)))
    out += ["", f"<b>Итого: {fmt(total)}</b>", "",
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

    lines, total = [], 0
    for it in items:
        title = it.get("title", "")
        size = it.get("size") or ""
        qty = it.get("q")
        mods = it.get("mods") or []
        if title not in PRICES or size not in PRICES[title] or not isinstance(qty, int) or not 1 <= qty <= 50:
            return jsonify(ok=False, error="В заказе есть неизвестная позиция."), 400
        if mods and (len(mods) != len(ING) or any(not isinstance(v, int) or not 0 <= v <= 2 for v in mods)):
            return jsonify(ok=False, error="Неверные добавки."), 400
        line_sum = PRICES[title][size] * qty
        total += line_sum
        adds = [f"{ING[k][0]} ×{v}" for k, v in enumerate(mods) if v > ING[k][1]] if mods else []
        removes = [ING[k][0] for k, v in enumerate(mods) if v < ING[k][1]] if mods else []
        lines.append((title, size, qty, line_sum, adds, removes))
    if not lines:
        return jsonify(ok=False, error="Корзина пуста."), 400

    with _lock:
        _counter += 1
        order_id = str(_counter)
    text = card(order_id, mode, address, name, phone, comment, lines, total)

    if BOT_TOKEN and CHAT_ID:
        try:
            r = tg("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML")
        except requests.RequestException as exc:
            log.error("Telegram недоступен: %s", exc)
            return jsonify(ok=False, error="Не удалось отправить заказ. Позвоните нам."), 502
        if not r.ok:
            log.error("Telegram отклонил заказ %s: %s", order_id, r.text)
            return jsonify(ok=False, error="Не удалось отправить заказ. Позвоните нам."), 502
    else:
        log.warning("BOT_TOKEN или CHAT_ID не задан: заказ %s не отправлен", order_id)
    return jsonify(ok=True, id=order_id, total=total)


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 8000)))
