"""Приём заказов с сайта ЧО-ЧО ШАВЕРМА и отправка их на кухню в Telegram.

Переменные окружения (Render → Environment):
  BOT_TOKEN        токен от @BotFather
  KITCHEN_CHAT_ID  id чата кухни, например -1001234567890
  PUBLIC_URL       адрес сервиса, например https://chocho-bot.onrender.com (необязательно, для /start)
"""
import html
import logging
import os
import time

import requests
from flask import Flask, jsonify, request

from menu_data import ADDRESS, ING, PRICES

TOKEN = os.environ.get("BOT_TOKEN", "")
KITCHEN = os.environ.get("KITCHEN_CHAT_ID", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "")

logging.basicConfig(level=logging.INFO)
app = Flask(__name__)
_counter = int(time.time()) % 100000  # номер заказа; сбрасывается при перезапуске сервиса


def tg(method, **params):
    return requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params, timeout=15)


if TOKEN and PUBLIC_URL:
    tg("setWebhook", url=PUBLIC_URL.rstrip("/") + "/tg")


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp


@app.get("/")
def health():
    return "ok"


@app.route("/tg", methods=["POST"])
def telegram_update():
    msg = (request.get_json(silent=True) or {}).get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    if chat_id and msg.get("text", "").startswith("/start") and TOKEN:
        tg("sendMessage", chat_id=chat_id,
           text="Здравствуйте! Оформить заказ можно на сайте ЧО-ЧО ШАВЕРМА.")
    return "ok"


def fmt(n):
    return f"{n:,}".replace(",", " ") + " ₽"


def card(order_id, mode, address, name, phone, comment, lines, total):
    e = html.escape
    if mode == "delivery":
        out = [f"<b>Заказ №{order_id}</b>", "<b>ДОСТАВКА</b>", f"Адрес доставки: {e(address)}", ""]
    else:
        out = [f"<b>Заказ №{order_id}</b>", "<b>Самовывоз</b>", f"Адрес ресторана: {e(ADDRESS)}", ""]
    for title, size, qty, line_sum, mt in lines:
        t = e(title) + (f", {e(size)}" if size else "")
        out.append(f"• {t} × {qty} — {fmt(line_sum)}")
        if mt:
            out.append(f"   Добавки: {e(mt)}")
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
        mt = ", ".join(f"{ING[k][0]} ×{v}" for k, v in enumerate(mods) if v != ING[k][1]) if mods else ""
        lines.append((title, size, qty, line_sum, mt))
    if not lines:
        return jsonify(ok=False, error="Корзина пуста."), 400

    _counter += 1
    order_id = str(_counter)
    text = card(order_id, mode, address, name, phone, comment, lines, total)
    if TOKEN and KITCHEN:
        r = tg("sendMessage", chat_id=int(KITCHEN), text=text, parse_mode="HTML")
        if not r.ok:
            logging.error("Telegram: %s", r.text)
            return jsonify(ok=False, error="Не удалось отправить заказ. Позвоните нам."), 502
    else:
        logging.warning("BOT_TOKEN или KITCHEN_CHAT_ID не задан: заказ %s не отправлен", order_id)
    return jsonify(ok=True, id=order_id, total=total)
