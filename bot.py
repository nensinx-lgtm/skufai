"""Telegram-бот SKUF AI: привязка аккаунта и подтверждение входа.

Запуск: bot.bat (или python bot.py). Токен бота хранится в secrets.enc,
а не в открытом .env. При первом запуске бот попросит токен от @BotFather.
"""
from __future__ import annotations

import os
import socket
import sys
import time

import httpx
from dotenv import load_dotenv

from secrets_store import DATA_DIR, load_secrets, save_secrets

load_dotenv()
load_secrets()

import app  # noqa: E402  (нужен общий доступ к зашифрованной БД)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def ask_token() -> str:
    print("=" * 56)
    print("  SKUF AI — Telegram-бот")
    print("=" * 56)
    print()
    print("Токен бота не найден.")
    print("1. Открой Telegram и напиши @BotFather")
    print("2. Отправь /newbot и придумай имя")
    print("3. Скопируй токен вида 123456789:AA... и вставь сюда")
    print()
    try:
        value = input("Токен бота: ").strip()
    except (EOFError, KeyboardInterrupt):
        sys.exit(1)
    if not value:
        print("Пустой токен — выходим.")
        sys.exit(1)
    save_secrets({"TELEGRAM_BOT_TOKEN": value})
    os.environ["TELEGRAM_BOT_TOKEN"] = value
    print("Токен сохранён в зашифрованном виде (data/secrets.enc).")
    return value


if not TOKEN:
    TOKEN = ask_token()

API = f"https://api.telegram.org/bot{TOKEN}"
PROXY = os.getenv("TELEGRAM_PROXY", "").strip() or os.getenv("HTTPS_PROXY", "").strip() or None

# На части провайдеров DNS api.telegram.org указывает на недоступный адрес.
# Проверяем известные IP Telegram и при необходимости закрепляем рабочий.
TELEGRAM_API_HOST = "api.telegram.org"
TELEGRAM_API_IPS = ("149.154.167.220", "149.154.166.110", "149.154.175.50", "149.154.167.51")


def pick_telegram_ip() -> str | None:
    forced = os.getenv("TELEGRAM_API_IP", "").strip()
    if forced:
        return forced
    for ip in TELEGRAM_API_IPS:
        try:
            with socket.create_connection((ip, 443), timeout=2):
                return ip
        except OSError:
            continue
    return None


TELEGRAM_IP = pick_telegram_ip()
if TELEGRAM_IP:
    _orig_getaddrinfo = socket.getaddrinfo

    def _pinned_getaddrinfo(host, port, *args, **kwargs):
        if host == TELEGRAM_API_HOST:
            return _orig_getaddrinfo(TELEGRAM_IP, port, *args, **kwargs)
        return _orig_getaddrinfo(host, port, *args, **kwargs)

    socket.getaddrinfo = _pinned_getaddrinfo

client = httpx.Client(
    timeout=httpx.Timeout(connect=15.0, read=40.0, write=15.0, pool=15.0),
    headers={"User-Agent": "SkufAI-Bot/1.0"},
    proxy=PROXY,
)


def call(method: str, **params):
    response = client.post(f"{API}/{method}", json=params)
    data = response.json()
    if not data.get("ok"):
        description = data.get("description") or f"HTTP {response.status_code}"
        raise RuntimeError(f"{method}: {description}")
    return data.get("result")


def send(chat_id: int, text: str, reply_markup=None):
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True, "parse_mode": "HTML"}
    if reply_markup:
        params["reply_markup"] = reply_markup
    return call("sendMessage", **params)


def delete_message(chat_id: int, message_id: int) -> None:
    try:
        call("deleteMessage", chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


def answer_callback(callback_id: str, text: str = "") -> None:
    try:
        call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
    except Exception:
        pass


def readable_name(username_key: str) -> str:
    with app.db() as conn:
        row = conn.execute("SELECT username_enc FROM users WHERE username=?",
                           (username_key,)).fetchone()
    return app.decrypt_text(row["username_enc"]) if row else "аккаунт"


def site_url() -> str:
    url = os.getenv("SITE_URL", "").strip() or "http://127.0.0.1:5000/"
    return url if url.endswith("/") else url + "/"


def new_link_code(telegram_id: int, telegram_username: str = "") -> str:
    now = time.time()
    telegram_username = str(telegram_username or "").strip().lstrip("@")[:32]
    with app.db() as conn:
        row = conn.execute(
            "SELECT code FROM tg_link_codes WHERE telegram_id=? AND used=0 AND expires_at>? "
            "ORDER BY created_at DESC LIMIT 1", (telegram_id, now)).fetchone()
        if row:
            conn.execute("UPDATE tg_link_codes SET telegram_username=? WHERE code=?",
                         (telegram_username, row["code"]))
            return str(row["code"])
        for _ in range(30):
            code = app.make_code()
            exists = conn.execute("SELECT 1 FROM tg_link_codes WHERE code=?", (code,)).fetchone()
            if not exists:
                conn.execute("INSERT INTO tg_link_codes(code,telegram_id,telegram_username,created_at,expires_at) "
                             "VALUES(?,?,?,?,?)", (code, telegram_id, telegram_username, now, now + 900))
                return code
    raise RuntimeError("Не удалось создать код")


def handle_start(message: dict) -> None:
    telegram_id = int(message["from"]["id"])
    chat_id = int(message["chat"]["id"])
    with app.db() as conn:
        linked = conn.execute("SELECT username_enc FROM users WHERE telegram_id=?",
                              (telegram_id,)).fetchone()
    if linked:
        send(chat_id,
             "👋 <b>SKUF AI</b>\n\n"
             "Этот Telegram уже привязан к аккаунту "
             f"<b>{app.decrypt_text(linked['username_enc'])}</b>.\n\n"
             "Нажми кнопку ниже, чтобы открыть сайт и войти:",
             reply_markup={"inline_keyboard": [[
                 {"text": "🚀 Открыть SKUF AI", "url": site_url()},
             ]]})
        return
    code = new_link_code(telegram_id, str(message["from"].get("username") or ""))
    send(chat_id,
         "👋 <b>SKUF AI</b> — привет!\n\n"
         "Твой код для регистрации на сайте:\n\n"
         f"🔑 <code>{code}</code>\n\n"
         "Введи эти 6 цифр в квадратики на сайте — "
         "и Telegram привяжется к твоему аккаунту 📱\n\n"
         "⏰ Код действует <b>15 минут</b> и подходит только один раз.\n"
         "Если код не подошёл или истёк — отправь /start ещё раз, старые коды не работают.")


def handle_callback(callback: dict) -> None:
    callback_id = str(callback.get("id", ""))
    data = str(callback.get("data", ""))
    telegram_id = int(callback["from"]["id"])
    message = callback.get("message") or {}
    chat_id = int(message.get("chat", {}).get("id", telegram_id))
    message_id = int(message.get("message_id", 0))
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "login":
        answer_callback(callback_id, "Неизвестное действие")
        return
    action, request_id = parts[1], parts[2]
    with app.db() as conn:
        row = conn.execute("SELECT * FROM login_requests WHERE id=?", (request_id,)).fetchone()
        if not row or int(row["telegram_id"]) != telegram_id:
            answer_callback(callback_id, "Запрос не найден")
            return
        status = str(row["status"])
        if status != "pending":
            answer_callback(callback_id, "Запрос уже обработан")
            delete_message(chat_id, message_id)
            return
        if float(row["expires_at"]) < time.time():
            conn.execute("UPDATE login_requests SET status='expired' WHERE id=?", (request_id,))
            answer_callback(callback_id, "Время истекло")
            delete_message(chat_id, message_id)
            return
        if action == "yes":
            conn.execute("UPDATE login_requests SET status='approved' WHERE id=?", (request_id,))
            answer_callback(callback_id, "Подтверждено")
            delete_message(chat_id, message_id)
            send(chat_id,
                 "✅ <b>Вход подтверждён!</b>\n\n"
                 f"🔑 Код для входа в SKUF AI: <code>{row['code']}</code>\n\n"
                 "Введи его на сайте. ⏰ Действует <b>5 минут</b>.")
        elif action == "no":
            conn.execute("UPDATE login_requests SET status='rejected' WHERE id=?", (request_id,))
            answer_callback(callback_id, "Вход отклонён")
            delete_message(chat_id, message_id)
            send(chat_id, "🚫 <b>Вход отклонён.</b>\n\nЕсли это были не вы — смените пароль в SKUF AI.")
        else:
            answer_callback(callback_id, "Неизвестное действие")


def handle_message(message: dict) -> None:
    text = str(message.get("text", "")).strip()
    chat_id = int(message["chat"]["id"])
    if text.startswith("/start"):
        handle_start(message)
    elif text.startswith("/help"):
        send(chat_id, "🤖 <b>SKUF AI — команды</b>\n\n"
                      "🔑 /start — получить код для регистрации или войти на сайт\n\n"
                      "Подтверждение входа кнопками «Да / Нет» приходит сюда автоматически.")
    else:
        send(chat_id, "👋 Отправь /start — пришлю код для регистрации в SKUF AI 🔑")


def notify_pending_logins() -> None:
    now = time.time()
    with app.db() as conn:
        rows = conn.execute(
            "SELECT id,username,telegram_id,code FROM login_requests "
            "WHERE status='pending' AND notified=0 AND expires_at>?", (now,)).fetchall()
    for row in rows:
        name = readable_name(str(row["username"]))
        try:
            send(int(row["telegram_id"]),
                 "⚠️ <b>Попытка входа в SKUF AI</b>\n\n"
                 f"Аккаунт: <b>{name}</b>\n\n"
                 "Если это не вы — проигнорируйте сообщение или нажмите «Нет, не я».",
                 reply_markup={"inline_keyboard": [[
                     {"text": "✅ Да, это я", "callback_data": f"login:yes:{row['id']}"},
                     {"text": "🚫 Нет, не я", "callback_data": f"login:no:{row['id']}"},
                 ]]})
            with app.db() as conn:
                conn.execute("UPDATE login_requests SET notified=1 WHERE id=?", (row["id"],))
        except Exception as exc:
            print(f"[bot] Не удалось отправить запрос входа: {exc}")


def run() -> None:
    try:
        me = call("getMe")
        username = str(me.get("username", "")).strip()
        if username:
            (DATA_DIR / "bot_username.txt").write_text(username, encoding="utf-8")
            os.environ["TELEGRAM_BOT_USERNAME"] = username
        print(f"Бот @{username} запущен. Ожидаю сообщения… (Ctrl+C — остановить)")
    except Exception as exc:
        print(f"Не удалось подключиться к Telegram: {exc}")
        print("Проверьте токен и интернет.")
        print("Если Telegram заблокирован — включите VPN или укажите TELEGRAM_PROXY в .env.")
        sys.exit(1)

    offset = 0
    while True:
        try:
            params = {"timeout": 2, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            updates = call("getUpdates", **params)
            for update in updates or []:
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                if update.get("message"):
                    handle_message(update["message"])
                elif update.get("callback_query"):
                    handle_callback(update["callback_query"])
            notify_pending_logins()
        except KeyboardInterrupt:
            print("\nБот остановлен.")
            break
        except Exception as exc:
            print(f"[bot] Ошибка: {exc}")
            time.sleep(5)


if __name__ == "__main__":
    run()
