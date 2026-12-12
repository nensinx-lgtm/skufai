from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import ssl
import tempfile
import threading
import time
from collections import defaultdict, deque
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
from html import unescape
import uuid

from cryptography.fernet import Fernet, InvalidToken

import httpx
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix
from gigachat import GigaChat
from gigachat.models import ChatCompletionRequest, ChatMessage

from secrets_store import get_master_key, load_secrets
import skufdb

load_dotenv()
load_secrets()
BASE_DIR = Path(__file__).resolve().parent
# На хостинге файловая система временная: картинки лежат во временной папке.
GENERATED_DIR = Path(os.getenv("GENERATED_DIR") or (
    Path(tempfile.gettempdir()) / "skuf-generated" if os.getenv("RENDER")
    else BASE_DIR / "generated"
))
# Раздаём только нужные файлы: конфиги и ключ никогда не попадают в интернет.
app = Flask(__name__)
# Render/nginx терминируют TLS и передают реальный IP в X-Forwarded-For.
if os.getenv("RENDER") or os.getenv("TRUST_PROXY", "").lower() in ("1", "true", "yes"):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
# До 10 фото за раз; на каждый файл отдельный лимит ниже.
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
MAX_IMAGE_BYTES = 6 * 1024 * 1024
_requests: dict[str, deque[float]] = defaultdict(deque)


@app.get("/healthz")
def healthz():
    """Проверка живости для Render и внешнего мониторинга."""
    return jsonify({"ok": True, "service": "SKUF AI", "model": "SKUF AI 4.1 Flash", "mode": "obt"})

# Аккаунты и диалоги живут в базе данных.
# На хостинге (Render) — PostgreSQL из переменной DATABASE_URL: данные
# переживают деплой и перезапуск. Локально — файл data/skuf.db (SQLite).
DATA_DIR = Path(os.getenv("DATA_DIR") or (
    Path(tempfile.gettempdir()) / "skuf-data" if os.getenv("RENDER")
    else BASE_DIR / "data"
))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "skuf.db"
SESSION_TTL = 30 * 24 * 3600

# Мастер-ключ шифрования хранится ВНЕ папки проекта (см. secrets_store.py).
# В data лежат только зашифрованные имена, сообщения и secrets.enc.
_FERNET_KEY = get_master_key()
_CIPHER = Fernet(_FERNET_KEY)


def encrypt_text(value: str) -> str:
    return "enc:" + _CIPHER.encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_text(value: str) -> str:
    if not value:
        return ""
    if not value.startswith("enc:"):
        return value  # legacy value, encrypted during migration/save
    try:
        return _CIPHER.decrypt(value[4:].encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError):
        app.logger.error("Encrypted database field could not be decrypted")
        return "[данные недоступны: проверь ключ шифрования]"


def username_key(username: str) -> str:
    normalized = username.strip().lower()
    return hmac.new(_FERNET_KEY, b"skuf-username:" + normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def db() -> skufdb.Connection:
    """Соединение с БД: PostgreSQL при DATABASE_URL, иначе локальный SQLite."""
    return skufdb.connect(DB_PATH)


def db_target() -> str:
    """Куда именно пишем — для логов (PostgreSQL/SQLite, без пароля)."""
    return skufdb.describe(DB_PATH)


# ---------- тарифы и дневные лимиты (жёсткая проверка на сервере) ----------
# Все лимиты считаются за календарный день сервера (сброс в 00:00).
# Сообщение длиннее LONG_MESSAGE_CHARS символов считается длинным, остальные — короткими.
LONG_MESSAGE_CHARS = 600
# Осталось два платных тарифа: Standard ($5/мес) и Codex ($10/мес).
TIER_LIMITS: dict[str, dict[str, int | None]] = {
    "standard":   {"short": 30,   "long": 5,   "photo": 3,  "deep": 2,   "smart": 4},
    "codex":      {"short": 1000, "long": 300, "photo": 10, "deep": 100, "smart": 150},
    "owner":      {"short": None, "long": None, "photo": None, "deep": None, "smart": None},
}
USAGE_KINDS = ("short", "long", "photo", "deep", "smart")
USAGE_LABELS = {
    "short": "короткие сообщения",
    "long": "длинные сообщения",
    "photo": "фото",
    "deep": "ГМ (глубокое мышление)",
    "smart": "УП (умный поиск)",
}
PAID_TIERS = ("standard", "codex")
# Порядок тарифов для запрета покупки того, что уже есть (или ниже текущего).
TIER_RANK = {"standard": 1, "codex": 2, "owner": 4}
TIER_LABELS = {"standard": "Standard", "codex": "Codex", "owner": "Owner"}
# Старые названия (Free/Ultra/Ultra Plus/Max/Partner) сходятся на два новых тарифа.
LEGACY_TIER_ALIASES = {"free": "standard", "ultra": "standard", "ultra_plus": "standard",
                       "max": "standard", "partner": "codex"}
# Пробный период Standard: 30 дней бесплатно, один раз на аккаунт.
TRIAL_DAYS = 30
CODEX_PAY_URL = "https://funpay.com/lots/offer?id=84936278"
# Приоритетная очередь: Codex и Owner не стоят в общей очереди генерации.
GENERATION_SLOTS = threading.BoundedSemaphore(2)
GENERATION_QUEUE_TIMEOUT = 30


def normalize_tier(tier: str) -> str:
    tier = str(tier or "standard").strip().lower()
    if tier in LEGACY_TIER_ALIASES:
        return LEGACY_TIER_ALIASES[tier]
    return tier if tier in TIER_LIMITS else "standard"


def effective_tier(role: str, tier: str, tier_until: float) -> str:
    if role == "owner" or str(tier or "").strip().lower() == "owner":
        return "owner"
    return normalize_tier(tier)


def subscription_state(user: str) -> dict[str, Any]:
    """Активна ли подписка, использован ли пробный период и до какого числа."""
    with db() as conn:
        row = conn.execute("SELECT role,tier,tier_until,trial_used FROM users WHERE username=?",
                           (user,)).fetchone()
    if not row:
        return {"active": False, "tier": "standard", "until": 0, "trial_used": True, "role": ""}
    role = str(row["role"] or "user")
    tier = effective_tier(role, str(row["tier"] or "standard"), float(row["tier_until"] or 0))
    until = float(row["tier_until"] or 0)
    active = role == "owner" or tier == "owner" or (until > time.time())
    return {"active": active, "tier": tier, "until": until,
            "trial_used": bool(int(row["trial_used"] or 0)), "role": role}


def subscription_error(user: str):
    """402, если у аккаунта нет действующей подписки."""
    if subscription_state(user)["active"]:
        return None
    return jsonify({"error": "Нужна подписка: активируй 30 дней Standard бесплатно "
                             "или оформи Codex.", "subscription_required": True}), 402


def is_priority_tier(tier: str) -> bool:
    return tier in ("codex", "owner")


def usage_day() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def account_tier(user: str) -> str:
    with db() as conn:
        row = conn.execute(
            "SELECT role,tier,tier_until FROM users WHERE username=?", (user,)
        ).fetchone()
    if not row:
        return "standard"
    return effective_tier(str(row["role"] or ""), str(row["tier"] or "standard"), float(row["tier_until"] or 0))


def daily_usage(user: str, day: str | None = None) -> dict[str, int]:
    day = day or usage_day()
    used = {kind: 0 for kind in USAGE_KINDS}
    with db() as conn:
        for kind, count in conn.execute(
            "SELECT kind,count FROM usage_daily WHERE username=? AND day=?", (user, day)
        ):
            if kind in used:
                used[kind] = int(count or 0)
    return used


def usage_snapshot(user: str) -> dict[str, Any]:
    tier = account_tier(user)
    return {
        "tier": tier,
        "priority": is_priority_tier(tier),
        "day": usage_day(),
        "limits": dict(TIER_LIMITS[tier]),
        "used": daily_usage(user),
    }


def check_daily_limits(user: str, needs: dict[str, int]):
    """(ошибка_ответ_или_None, эффективный_тариф). Лимит None = безлимит."""
    tier = account_tier(user)
    limits = TIER_LIMITS[tier]
    used = daily_usage(user)
    for kind, amount in needs.items():
        if amount <= 0:
            continue
        limit = limits.get(kind)
        if limit is not None and used.get(kind, 0) + amount > limit:
            body = {
                "error": f"Дневной лимит «{USAGE_LABELS.get(kind, kind)}» исчерпан: "
                         f"{used.get(kind, 0)} / {limit} за сегодня. Сброс в 00:00.",
                "code": "daily_limit",
                "limit_kind": kind,
                "tier": tier,
            }
            return (jsonify(body), 429), tier
    return None, tier


def consume_daily(user: str, needs: dict[str, int]) -> None:
    day = usage_day()
    with db() as conn:
        for kind, amount in needs.items():
            if amount <= 0 or kind not in USAGE_KINDS:
                continue
            conn.execute(
                "INSERT INTO usage_daily(username,day,kind,count) VALUES(?,?,?,?) "
                "ON CONFLICT(username,day,kind) DO UPDATE SET count=count+excluded.count",
                (user, day, kind, int(amount)),
            )


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            expires_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS chats (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'standard',
            messages TEXT NOT NULL DEFAULT '[]',
            updated_at REAL NOT NULL
        )""")
        # Заявки на амнистию от заблокированных пользователей.
        conn.execute("""CREATE TABLE IF NOT EXISTS amnesty (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )""")
        # Коды привязки Telegram к аккаунту (выдаёт бот по /start).
        conn.execute("""CREATE TABLE IF NOT EXISTS tg_link_codes (
            code TEXT PRIMARY KEY,
            telegram_id INTEGER NOT NULL,
            telegram_username TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            used INTEGER NOT NULL DEFAULT 0
        )""")
        # Заявки на сброс привязки Telegram (раздел «Восстановление»).
        conn.execute("""CREATE TABLE IF NOT EXISTS telegram_resets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT 'forgot',
            message TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL,
            resolved_at REAL NOT NULL DEFAULT 0
        )""")
        # Запросы на подтверждение входа через Telegram.
        conn.execute("""CREATE TABLE IF NOT EXISTS login_requests (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            notified INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        )""")
        # Дневной учёт лимитов тарифа по категориям (short/long/photo/deep/smart).
        conn.execute("""CREATE TABLE IF NOT EXISTS usage_daily (
            username TEXT NOT NULL,
            day TEXT NOT NULL,
            kind TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(username, day, kind)
        )""")
        # Защита регистрации: 3 неверных кода — блокировка на 5 минут.
        conn.execute("""CREATE TABLE IF NOT EXISTS register_guard (
            guard_key TEXT PRIMARY KEY,
            fails INTEGER NOT NULL DEFAULT 0,
            blocked_until REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )""")
        # Чёрный список IP: забаненный аккаунт не может создать новый.
        conn.execute("""CREATE TABLE IF NOT EXISTS Banned_IPs (
            ip TEXT PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )""")
        # Промокоды, созданные владельцем в панели разработчика.
        conn.execute("""CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY,
            tier TEXT NOT NULL DEFAULT 'standard',
            days INTEGER NOT NULL DEFAULT 30,
            max_uses INTEGER NOT NULL DEFAULT 0,
            used_count INTEGER NOT NULL DEFAULT 0,
            expires_at REAL NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )""")
        # Роли, подписки и блокировки хранятся на сервере, а не в localStorage.
        for column, definition in (("role", "TEXT NOT NULL DEFAULT 'user'"),
                                   ("tier", "TEXT NOT NULL DEFAULT 'standard'"),
                                   ("tier_until", "REAL NOT NULL DEFAULT 0"),
                                   # Пробный период Standard можно взять только один раз.
                                   ("trial_used", "INTEGER NOT NULL DEFAULT 0"),
                                   ("banned", "INTEGER NOT NULL DEFAULT 0"),
                                   # Метка бана и параметры амнистии: кулдаун растёт
                                   # на 7 дней после каждого одобрения.
                                   ("banned_at", "REAL NOT NULL DEFAULT 0"),
                                   ("pardon_count", "INTEGER NOT NULL DEFAULT 0"),
                                   ("pardon_until", "REAL NOT NULL DEFAULT 0"),
                                   ("pardon_seen", "INTEGER NOT NULL DEFAULT 1"),
                                   ("telegram_id", "INTEGER NOT NULL DEFAULT 0"),
                                   ("telegram_username", "TEXT NOT NULL DEFAULT ''"),
                                   # Принудительная повторная привязка после сброса Owner.
                                   ("telegram_reset_required", "INTEGER NOT NULL DEFAULT 0"),
                                   ("last_ip", "TEXT NOT NULL DEFAULT ''")):
            try:
                conn.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
            except skufdb.OperationalError:
                pass
        try:
            conn.execute("ALTER TABLE tg_link_codes ADD COLUMN telegram_username TEXT NOT NULL DEFAULT ''")
        except skufdb.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE users ADD COLUMN username_enc TEXT NOT NULL DEFAULT ''")
        except skufdb.OperationalError:
            pass
        # Старые тарифы переводим на новые: free/ultra/ultra_plus -> standard.
        conn.execute("UPDATE users SET tier='standard' WHERE lower(tier) IN ('free','ultra','ultra_plus','max')")
        conn.execute("UPDATE users SET tier='codex' WHERE lower(tier)='partner'")
        conn.execute("UPDATE promo_codes SET tier='standard' WHERE lower(tier) IN ('free','ultra','ultra_plus','max')")
        conn.execute("UPDATE promo_codes SET tier='codex' WHERE lower(tier)='partner'")
        # One-time migration: usernames become keyed blind indexes; their readable
        # form is stored only as authenticated ciphertext. Related tables use the index.
        rows = conn.execute("SELECT username, username_enc FROM users").fetchall()
        for row in rows:
            old_name = str(row["username"])
            if not row["username_enc"]:
                encrypted_name = encrypt_text(old_name)
                new_key = username_key(old_name)
                conn.execute("UPDATE sessions SET username=? WHERE username=?", (new_key, old_name))
                conn.execute("UPDATE chats SET username=? WHERE username=?", (new_key, old_name))
                conn.execute("UPDATE users SET username=?, username_enc=? WHERE username=?",
                             (new_key, encrypted_name, old_name))
        # Existing session bearer tokens are converted to SHA-256 digests once.
        token_rows = conn.execute("SELECT token FROM sessions").fetchall()
        for token_row in token_rows:
            raw_token = str(token_row["token"])
            if len(raw_token) != 64 or not re.fullmatch(r"[0-9a-f]{64}", raw_token):
                conn.execute("UPDATE sessions SET token=? WHERE token=?",
                             (hashlib.sha256(raw_token.encode()).hexdigest(), raw_token))
        # Encrypt old chat titles and message payloads in place.
        chat_rows = conn.execute("SELECT id,title,messages FROM chats").fetchall()
        for row in chat_rows:
            title = str(row["title"] or "")
            messages = str(row["messages"] or "[]")
            if title and not title.startswith("enc:"):
                title = encrypt_text(title)
            if not messages.startswith("enc:"):
                messages = encrypt_text(messages)
            conn.execute("UPDATE chats SET title=?,messages=? WHERE id=?", (title, messages, row["id"]))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chats_user ON chats(username, updated_at)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_telegram "
                     "ON users(telegram_id) WHERE telegram_id > 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_login_requests_tg "
                     "ON login_requests(telegram_id, status)")
        # Чистим просроченные коды, чтобы таблицы не разрастались.
        cutoff = time.time() - 86400
        conn.execute("DELETE FROM tg_link_codes WHERE expires_at < ?", (cutoff,))
        conn.execute("DELETE FROM login_requests WHERE expires_at < ?", (cutoff,))
        conn.execute("DELETE FROM register_guard WHERE updated_at < ?", (cutoff,))
        conn.execute("DELETE FROM usage_daily WHERE day < ?",
                     (time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400)),))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000)
    return "pbkdf2_sha256$600000$" + salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        if stored.startswith("pbkdf2_sha256$"):
            _, rounds, salt_hex, digest = stored.split("$", 3)
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                            bytes.fromhex(salt_hex), int(rounds)).hex()
        else:
            # Backward compatibility with existing 120k-round hashes.
            salt, digest = stored.split(":", 1)
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                            bytes.fromhex(salt), 120_000).hex()
        return hmac.compare_digest(candidate, digest)
    except (ValueError, TypeError):
        return False


def new_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute("INSERT INTO sessions(token, username, expires_at) VALUES(?,?,?)",
                     (hashlib.sha256(token.encode()).hexdigest(), username, time.time() + SESSION_TTL))
    return token


def session_username() -> str | None:
    """Return the account for a valid bearer token, even if it is banned.

    Заблокированный пользователь должен иметь возможность войти и увидеть
    экран блокировки, поэтому проверка бана вынесена отдельно.
    """
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header[7:].strip()
    if not token:
        return None
    with db() as conn:
        row = conn.execute("SELECT s.username FROM sessions s JOIN users u ON u.username=s.username "
                           "WHERE s.token=? AND s.expires_at>?",
                           (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
    return str(row["username"]) if row else None


def user_is_banned(user: str) -> bool:
    with db() as conn:
        row = conn.execute("SELECT banned FROM users WHERE username=?", (user,)).fetchone()
    return bool(row and row["banned"])


def current_user() -> str | None:
    user = session_username()
    if not user or user_is_banned(user):
        return None
    return user


def auth_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = session_username()
        if not user:
            return jsonify({"error": "Нужно войти снова."}), 401
        if user_is_banned(user):
            return jsonify({"error": "Вы были заблокированы.", "banned": True}), 403
        return fn(user, *args, **kwargs)
    return wrapper


init_db()


def ai_configured() -> bool:
    """True only when a real GigaChat key is present in .env / environment."""
    credentials = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
    return bool(credentials) and credentials != "PASTE_YOUR_GIGACHAT_AUTH_KEY_HERE"


def demo_reply(messages: list[dict[str, Any]]) -> str:
    """Short local answer used until the real GigaChat key is added."""
    last = ""
    for item in reversed(messages):
        if item.get("role") == "user" and item.get("content"):
            last = str(item["content"]).strip()
            break
    low = last.lower()
    if any(word in low for word in ("кто тебя создал", "кто создал", "кто разработчик",
                                    "кто тебя сделал", "что за модель", "какая ты модель")):
        return ("Меня создала компания Skuf. Я — модель SKUF AI 4.1 Flash, "
                "сейчас работаю в открытой бете (OBT).")
    if any(word in low for word in ("привет", "здравств", "хай", "добрый")):
        return "Привет! Я SKUF AI. Чем помочь сегодня?"
    if "?" in last:
        return "Хороший вопрос. Чтобы ответить по делу, уточни пару деталей: что уже пробовал и какой результат нужен?"
    return "Принял. Давай разберёмся по шагам. Уточни, что именно нужно сделать, и я помогу."


def allowed(ip: str) -> bool:
    now = time.time()
    bucket = _requests[ip]
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= 20:
        return False
    bucket.append(now)
    return True


def ca_bundle_path() -> str | None:
    configured = os.getenv("GIGACHAT_CA_BUNDLE_FILE", "").strip().strip('"')
    candidates = [configured] if configured else []
    candidates += [
        "gigachat-ca-bundle.pem",
        "russian_trusted_root_ca_pem.crt",
        "russian_trusted_root_ca_pem.pem",
        "certs/gigachat-ca-bundle.pem",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate).expanduser()
        if not p.is_absolute():
            p = BASE_DIR / p
        if p.is_file():
            resolved = p.resolve()
            try:
                # Проверяем, что файл действительно является читаемым CA bundle.
                ssl.create_default_context(cafile=str(resolved))
            except Exception as exc:
                raise RuntimeError(
                    f"Файл сертификатов найден, но не читается как CA bundle: {resolved}. {exc}"
                ) from exc
            return str(resolved)
    if configured:
        raise FileNotFoundError(
            f"Файл из GIGACHAT_CA_BUNDLE_FILE не найден: {configured}. "
            "Проверь путь относительно папки app.py."
        )
    return None


def giga_kwargs() -> dict[str, Any]:
    credentials = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
    if not credentials or credentials == "PASTE_YOUR_GIGACHAT_AUTH_KEY_HERE":
        app.logger.error("GIGACHAT_CREDENTIALS is not configured")
        raise RuntimeError("Skuf AI временно недоступен. Попробуй позже.")
    verify = os.getenv("GIGACHAT_VERIFY_SSL_CERTS", "true").lower() not in ("0", "false", "no")
    kwargs: dict[str, Any] = {
        "credentials": credentials,
        "base_url": os.getenv("GIGACHAT_BASE_URL", "https://api.giga.chat/v1"),
        "scope": os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
        # Text model and vision model are configured separately. GigaChat-2
        # does not accept image attachments; the official file-processing
        # example uses the GigaChat-Pro vision model.
        "model": os.getenv("GIGACHAT_MODEL", "GigaChat-2"),
        "verify_ssl_certs": verify,
        "timeout": float(os.getenv("GIGACHAT_TIMEOUT", "60")),
        "max_retries": 2,
        "retry_backoff_factor": 0.5,
    }
    try:
        ca = ca_bundle_path()
    except Exception as exc:
        app.logger.error("Certificate problem: %s", exc)
        raise RuntimeError("Skuf AI не смог установить защищённое соединение. Попробуй позже.") from exc
    if verify and not ca:
        app.logger.error("CA bundle not found")
        raise RuntimeError("Skuf AI не смог установить защищённое соединение. Попробуй позже.")
    if ca:
        kwargs["ca_bundle_file"] = ca
    return kwargs


@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.after_request
def hide_sources_from_devtools(response):
    # Как у крупных сервисов: исходники страницы и скриптов не оседают в кэше.
    # Тогда F12 → Sources показывает "Content unavailable. Resource was not cached",
    # а не читаемый код приложения.
    if request.path == "/" or request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.get("/.well-known/appspecific/com.chrome.devtools.json")
def chrome_devtools_probe():
    # Chrome DevTools стучится сюда при открытии F12; отвечаем без 404.
    return "", 204


@app.get("/fonts/<path:filename>")
def font_file(filename):
    return send_from_directory(BASE_DIR / "fonts", filename, mimetype="font/woff2")


@app.get("/generated/<path:filename>")
def generated_file(filename):
    return send_from_directory(GENERATED_DIR, filename)


@app.get("/api/health")
def health():
    try:
        ca = ca_bundle_path()
        verify = os.getenv("GIGACHAT_VERIFY_SSL_CERTS", "true").lower() not in ("0", "false", "no")
        return jsonify({"ok": bool(ca) or not verify,
                        "ai_configured": ai_configured(),
                        "ssl_verification": verify,
                        "ca_bundle_found": bool(ca),
                        "text_model": os.getenv("GIGACHAT_MODEL", "GigaChat-2"),
                        "vision_model": os.getenv("GIGACHAT_VISION_MODEL", "GigaChat-Pro")})
    except Exception:
        app.logger.exception("Health check failed")
        return jsonify({"ok": False, "error": "Сервис недоступен."}), 500


LOGIN_RE = re.compile(r"^[a-z0-9_]{3,16}$")


def password_score(password: str) -> int:
    """0–100. Средний уровень (>=50) обязателен для регистрации и смены пароля."""
    value = str(password or "")
    score = 0
    if len(value) >= 8:
        score += 30
    if len(value) >= 12:
        score += 15
    if re.search(r"[a-z]", value):
        score += 10
    if re.search(r"[A-Z]", value):
        score += 15
    if re.search(r"\d", value):
        score += 15
    if re.search(r"[^A-Za-z0-9]", value):
        score += 15
    return min(score, 100)


def valid_credentials(data: dict[str, Any]) -> tuple[str, str] | None:
    name = str(data.get("name", "")).strip().lower()
    password = str(data.get("password", ""))
    # Только латиница, цифры и подчёркивание, максимум 16 символов.
    if not LOGIN_RE.fullmatch(name):
        return None
    if not (6 <= len(password) <= 200):
        return None
    return name, password


def make_code() -> str:
    return f"{secrets.randbelow(10 ** 6):06d}"


def bot_username() -> str:
    value = os.getenv("TELEGRAM_BOT_USERNAME", "").strip()
    if value:
        return value.lstrip("@")
    try:
        return (DATA_DIR / "bot_username.txt").read_text(encoding="utf-8").strip().lstrip("@")
    except OSError:
        return ""


def verify_tg_code(code: str) -> skufdb.Row | None:
    # Принимаем код с пробелами/дефисами: оставляем только цифры.
    code = re.sub(r"\D", "", str(code or ""))
    if not re.fullmatch(r"\d{6}", code):
        print(f"[tg-code] Код '{code}' не похож на 6 цифр.", flush=True)
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT code,telegram_id,telegram_username,expires_at FROM tg_link_codes WHERE code=? AND used=0",
            (code,)).fetchone()
    # expires_at и time.time() — оба UTC-epoch (секунды с 1970 года),
    # поэтому часовой пояс сервера (UTC на Render) на TTL не влияет.
    found = row is not None
    print(f"[tg-code] Ищем код {code} в {DB_PATH}, найдено: {found}", flush=True)
    if not row:
        return None
    left = float(row["expires_at"]) - time.time()
    print(f"[tg-code] Код {code} найден, осталось {int(left)} сек.", flush=True)
    if left < 0:
        print(f"[tg-code] Код {code} истёк.", flush=True)
        return None
    return row


REGISTER_MAX_FAILS = 3
REGISTER_BLOCK_SECONDS = 5 * 60


def client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64] or "unknown"
    return (request.remote_addr or "unknown")[:64]


def ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    return bool(addr.is_global and not addr.is_multicast)


def ip_is_banned(ip: str | None = None) -> bool:
    ip = (ip if ip is not None else client_ip()).strip()
    if not ip or ip == "unknown":
        return False
    # IP-бан работает одинаково для всех адресов, включая localhost:
    # иначе на локальном сервере забаненный смог бы снова зарегистрироваться.
    with db() as conn:
        row = conn.execute("SELECT 1 FROM Banned_IPs WHERE ip=?", (ip,)).fetchone()
    return bool(row)


def remember_ip(username: str, ip: str | None = None) -> None:
    ip = (ip if ip is not None else client_ip()).strip()
    if not ip or ip == "unknown":
        return
    with db() as conn:
        conn.execute("UPDATE users SET last_ip=? WHERE username=?", (ip, username))


def register_guard_key() -> str:
    return "ip:" + client_ip()


def register_guard_state() -> tuple[int, float]:
    now = time.time()
    key = register_guard_key()
    with db() as conn:
        row = conn.execute("SELECT fails, blocked_until FROM register_guard WHERE guard_key=?",
                           (key,)).fetchone()
        if not row:
            return 0, 0.0
        fails = int(row["fails"] or 0)
        until = float(row["blocked_until"] or 0)
        if until and until <= now:
            conn.execute("DELETE FROM register_guard WHERE guard_key=?", (key,))
            return 0, 0.0
    return fails, until


def register_guard_fail() -> tuple[int, float]:
    now = time.time()
    key = register_guard_key()
    with db() as conn:
        row = conn.execute("SELECT fails FROM register_guard WHERE guard_key=?", (key,)).fetchone()
        fails = (int(row["fails"]) if row else 0) + 1
        until = now + REGISTER_BLOCK_SECONDS if fails >= REGISTER_MAX_FAILS else 0.0
        conn.execute(
            "INSERT INTO register_guard(guard_key, fails, blocked_until, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(guard_key) DO UPDATE SET fails=excluded.fails, "
            "blocked_until=excluded.blocked_until, updated_at=excluded.updated_at",
            (key, fails, until, now))
    return fails, until


def register_guard_reset() -> None:
    with db() as conn:
        conn.execute("DELETE FROM register_guard WHERE guard_key=?", (register_guard_key(),))


@app.get("/api/auth/bot")
def auth_bot():
    return jsonify({"ok": True, "username": bot_username()})


# ---------- API для Telegram-бота ----------
# Бот может работать на другой машине (локально, на VPS, в отдельном сервисе).
# Чтобы код гарантированно попадал в базу сайта, бот создаёт код через этот
# endpoint, а не пишет в SQLite напрямую. Токен — BOT_API_TOKEN или
# TELEGRAM_BOT_TOKEN (должен совпадать у сайта и бота).
BOT_API_TOKEN = (os.getenv("BOT_API_TOKEN", "").strip()
                 or os.getenv("TELEGRAM_BOT_TOKEN", "").strip())


def bot_api_authorized() -> bool:
    if not BOT_API_TOKEN:
        return False
    given = request.headers.get("X-Bot-Token", "")
    return hmac.compare_digest(given, BOT_API_TOKEN)


@app.post("/api/bot/link-code")
def bot_link_code():
    """Создаёт код привязки Telegram в базе САЙТА и возвращает его боту."""
    if not BOT_API_TOKEN:
        print("[bot-api] Нет BOT_API_TOKEN/TELEGRAM_BOT_TOKEN на сайте.", flush=True)
        return jsonify({"error": "Bot API не настроен на сайте."}), 503
    if not bot_api_authorized():
        print("[bot-api] Неверный X-Bot-Token.", flush=True)
        return jsonify({"error": "forbidden"}), 401
    data = request.get_json(silent=True) or {}
    try:
        telegram_id = int(data.get("telegram_id") or 0)
    except (TypeError, ValueError):
        telegram_id = 0
    if telegram_id <= 0:
        return jsonify({"error": "telegram_id обязателен"}), 400
    telegram_username = str(data.get("telegram_username") or "").strip().lstrip("@")[:32]
    with db() as conn:
        linked = conn.execute("SELECT username_enc FROM users WHERE telegram_id=?",
                              (telegram_id,)).fetchone()
        if linked:
            name = decrypt_text(linked["username_enc"])
            print(f"[bot-api] Telegram ID {telegram_id} уже привязан к '{name}'.", flush=True)
            return jsonify({"ok": True, "linked": name})
        now = time.time()  # UTC-epoch: не зависит от часового пояса Render
        for _ in range(30):
            code = make_code()
            if conn.execute("SELECT 1 FROM tg_link_codes WHERE code=?", (code,)).fetchone():
                continue
            conn.execute(
                "INSERT INTO tg_link_codes(code,telegram_id,telegram_username,created_at,expires_at,used) "
                "VALUES(?,?,?,?,?,0)",
                (code, telegram_id, telegram_username, now, now + 900))
            print(f"[bot-api] Создан код: {code} для Telegram ID: {telegram_id} "
                  f"({telegram_username}), DB={DB_PATH}", flush=True)
            return jsonify({"ok": True, "code": code, "expires_in": 900})
    return jsonify({"error": "Не удалось создать код"}), 500



@app.post("/api/auth/register")
def register():
    if ip_is_banned():
        print(f"[ban] Попытка регистрации с забаненного IP [{client_ip()}]", flush=True)
        return jsonify({"error": "Доступ запрещен"}), 403
    data = request.get_json(silent=True) or {}
    creds = valid_credentials(data)
    if not creds:
        return jsonify({"error": "Логин: 3–16 символов, только латиница, цифры и _. Пароль: минимум 6 символов."}), 400
    name, password = creds
    # Регистрация без кода из бота невозможна: аккаунт создаётся только
    # вместе с Telegram-привязкой. Owner выдаётся только промокодом.
    code_row = verify_tg_code(str(data.get("code", "")))
    if not code_row:
        return jsonify({"error": "Код из бота не найден или истёк. Отправь /start боту ещё раз и введи новый код."}), 400
    telegram_id = int(code_row["telegram_id"] or 0)
    telegram_username = str(code_row["telegram_username"] or "").strip().lstrip("@")[:32]
    if telegram_id <= 0:
        return jsonify({"error": "Некорректный код из бота. Отправь /start боту ещё раз."}), 400
    print(f"[register] Регистрация пользователя '{name}' с IP [{client_ip()}]", flush=True)
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,)).fetchone():
            return jsonify({"error": "Этот Telegram уже привязан к аккаунту. Войди в него."}), 409
        try:
            conn.execute("INSERT INTO users(username, password_hash, created_at, username_enc, role, tier, telegram_id, telegram_username, last_ip) "
                         "VALUES(?,?,?,?,'user','standard',?,?,?)",
                         (username_key(name), hash_password(password), time.time(), encrypt_text(name),
                          telegram_id, telegram_username, client_ip()))
        except skufdb.IntegrityError:
            return jsonify({"error": "Такой логин уже занят."}), 409
        conn.execute("UPDATE tg_link_codes SET used=1 WHERE code=?", (code_row["code"],))
    return jsonify({"ok": True, "name": name, "telegram": telegram_username,
                    "token": new_session(username_key(name))})


@app.post("/api/auth/login")
def login():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip().lower()
    password = str(data.get("password", ""))
    name_key = username_key(name)
    with db() as conn:
        row = conn.execute("SELECT password_hash,banned,telegram_id,username_enc FROM users WHERE username=?",
                           (name_key,)).fetchone()
    if not row or not verify_password(password, str(row["password_hash"])):
        return jsonify({"error": "Неверный логин или пароль."}), 401
    if row["banned"]:
        # Забаненный аккаунт не должен получать новый токен и входить в приложение.
        return jsonify({"error": "Аккаунт заблокирован. Доступ к нему закрыт."}), 403
    remember_ip(name_key)
    # Вход только по логину и паролю — без подтверждения в Telegram.
    return jsonify({"ok": True, "name": decrypt_text(row["username_enc"]) or name,
                    "token": new_session(username_key(name)),
                    "banned": False})


@app.get("/api/auth/login/status")
def login_status():
    request_id = str(request.args.get("request_id", "")).strip()
    with db() as conn:
        row = conn.execute("SELECT status,expires_at FROM login_requests WHERE id=?",
                           (request_id,)).fetchone()
        if not row:
            return jsonify({"error": "Запрос не найден."}), 404
        status = str(row["status"])
        if status == "pending" and float(row["expires_at"]) < time.time():
            conn.execute("UPDATE login_requests SET status='expired' WHERE id=?", (request_id,))
            status = "expired"
    return jsonify({"ok": True, "status": status})


@app.post("/api/auth/login/cancel")
def login_cancel():
    data = request.get_json(silent=True) or {}
    request_id = str(data.get("request_id", "")).strip()
    with db() as conn:
        conn.execute("UPDATE login_requests SET status='cancelled' "
                     "WHERE id=? AND status='pending'", (request_id,))
    return jsonify({"ok": True})


@app.post("/api/auth/login/confirm")
def login_confirm():
    data = request.get_json(silent=True) or {}
    request_id = str(data.get("request_id", "")).strip()
    code = str(data.get("code", "")).strip()
    with db() as conn:
        row = conn.execute("SELECT * FROM login_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            return jsonify({"error": "Запрос на вход не найден."}), 404
        status = str(row["status"])
        if status == "rejected":
            return jsonify({"error": "Вход отклонён в Telegram. Попробуйте снова."}), 403
        if status == "cancelled":
            return jsonify({"error": "Вход отменён. Попробуйте снова."}), 403
        if status != "approved":
            return jsonify({"error": "Сначала подтвердите вход в Telegram-боте."}), 409
        if float(row["expires_at"]) < time.time():
            conn.execute("UPDATE login_requests SET status='expired' WHERE id=?", (request_id,))
            return jsonify({"error": "Время подтверждения истекло. Войдите заново."}), 400
        if int(row["attempts"] or 0) >= 5:
            return jsonify({"error": "Слишком много попыток. Войдите заново."}), 429
        if not hmac.compare_digest(code, str(row["code"])):
            conn.execute("UPDATE login_requests SET attempts=attempts+1 WHERE id=?", (request_id,))
            return jsonify({"error": "Неверный код."}), 400
        conn.execute("UPDATE login_requests SET status='done' WHERE id=?", (request_id,))
        user_row = conn.execute("SELECT username_enc,banned FROM users WHERE username=?",
                                (row["username"],)).fetchone()
    if not user_row:
        return jsonify({"error": "Аккаунт не найден."}), 404
    return jsonify({"ok": True, "name": decrypt_text(user_row["username_enc"]),
                    "token": new_session(str(row["username"])),
                    "banned": bool(user_row["banned"])})


@app.post("/api/auth/logout")
def logout():
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (hashlib.sha256(header[7:].strip().encode()).hexdigest(),))
    return jsonify({"ok": True})


@app.get("/api/auth/me")
def me():
    user = session_username()
    if not user:
        # Мягкая проверка сессии: 200 вместо 401, чтобы F12 не засорялся
        # ожидаемой ошибкой при истёкшем токене. Клиент смотрит на ok:false.
        return jsonify({"ok": False, "error": "Нужно войти снова."})
    with db() as conn:
        row = conn.execute("SELECT role,tier,tier_until,banned,username_enc,pardon_seen,telegram_id,telegram_username,telegram_reset_required FROM users WHERE username=?",
                           (user,)).fetchone()
    if not row:
        return jsonify({"error": "Аккаунт не найден."}), 404
    eff_tier = effective_tier(str(row["role"] or ""), str(row["tier"] or "standard"), float(row["tier_until"] or 0))
    sub = subscription_state(user)
    return jsonify({"ok": True, "name": decrypt_text(row["username_enc"]), "role": row["role"],
                    "tier": eff_tier, "until": row["tier_until"],
                    "subscription": sub,
                    "usage": usage_snapshot(user),
                    "banned": bool(row["banned"]),
                    "telegram": row["telegram_username"] or "",
                    "telegram_linked": bool(int(row["telegram_id"] or 0)),
                    "telegram_reset": bool(row["telegram_reset_required"]),
                    # Пока флаг не подтверждён клиентом, показываем «Вас помиловали».
                    "pardoned": bool(row["pardon_seen"] == 0)})


@app.post("/api/subscription/trial")
@auth_required
def subscription_trial(user: str):
    """Бесплатный Standard на 30 дней — один раз на аккаунт."""
    st = subscription_state(user)
    if st["tier"] == "owner" or st["role"] == "owner":
        return jsonify({"ok": True, "tier": "owner", "active": True, "until": 0})
    if st["active"]:
        return jsonify({"error": "Подписка уже активна."}), 400
    if st["trial_used"]:
        return jsonify({"error": "Пробный период уже использован. Продли Standard за $5 "
                                 "или оформи Codex."}), 409
    until = time.time() + TRIAL_DAYS * 86400
    with db() as conn:
        conn.execute("UPDATE users SET tier='standard',tier_until=?,trial_used=1 WHERE username=?",
                     (until, user))
    return jsonify({"ok": True, "tier": "standard", "until": until, "days": TRIAL_DAYS})


@app.get("/api/subscription/info")
@auth_required
def subscription_info(user: str):
    st = subscription_state(user)
    st["codex_pay_url"] = CODEX_PAY_URL
    st["trial_days"] = TRIAL_DAYS
    st["ok"] = True
    return jsonify(st)


@app.post("/api/auth/pardon-ack")
def pardon_ack():
    user = session_username()
    if not user:
        return jsonify({"error": "Нужно войти снова."}), 401
    with db() as conn:
        conn.execute("UPDATE users SET pardon_seen=1 WHERE username=?", (user,))
    return jsonify({"ok": True})


@app.post("/api/auth/telegram/bind")
@auth_required
def telegram_bind(user: str):
    """Привязать новый Telegram по коду из бота. Пароль подтверждает владение аккаунтом."""
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip()
    password = str(data.get("password", ""))
    row = verify_tg_code(code)
    if not row:
        return jsonify({"error": "Код не найден или истёк. Отправьте /start боту ещё раз."}), 400
    telegram_id = int(row["telegram_id"] or 0)
    telegram_username = str(row["telegram_username"] or "").strip().lstrip("@")[:32]
    with db() as conn:
        current = conn.execute("SELECT password_hash FROM users WHERE username=?", (user,)).fetchone()
        if not current or not verify_password(password, str(current["password_hash"])):
            return jsonify({"error": "Неверный пароль от аккаунта."}), 403
        other = conn.execute("SELECT 1 FROM users WHERE telegram_id=? AND username<>?",
                             (telegram_id, user)).fetchone()
        if other:
            return jsonify({"error": "Этот Telegram уже привязан к другому аккаунту."}), 409
        conn.execute("UPDATE users SET telegram_id=?,telegram_username=?,telegram_reset_required=0 "
                     "WHERE username=?", (telegram_id, telegram_username, user))
        conn.execute("UPDATE tg_link_codes SET used=1 WHERE code=?", (code,))
    return jsonify({"ok": True, "telegram": telegram_username})


@app.post("/api/auth/telegram/reset-request")
@auth_required
def telegram_reset_request(user: str):
    """Заявка в раздел «Восстановление»: Owner сбросит привязку вручную."""
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()
    if len(message) < 10:
        return jsonify({"error": "Опиши ситуацию подробнее — минимум 10 символов."}), 400
    message = message[:1200]
    with db() as conn:
        pending = conn.execute("SELECT id FROM telegram_resets WHERE username=? AND status='pending' "
                               "ORDER BY id DESC LIMIT 1", (user,)).fetchone()
        if pending:
            return jsonify({"ok": True, "id": pending["id"], "already": True})
        conn.execute("INSERT INTO telegram_resets(username,reason,message,status,created_at) "
                     "VALUES(?,?,?,'pending',?)", (user, "forgot", message, time.time()))
        req_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return jsonify({"ok": True, "id": req_id})


@app.post("/api/auth/password")
@auth_required
def change_password(user: str):
    data = request.get_json(silent=True) or {}
    old_password = str(data.get("old_password", ""))
    new_password = str(data.get("new_password", ""))
    with db() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE username=?", (user,)).fetchone()
        if not row or not verify_password(old_password, str(row["password_hash"])):
            return jsonify({"error": "Текущий пароль неверный."}), 403
        if not (8 <= len(new_password) <= 200) or password_score(new_password) < 50:
            return jsonify({"error": "Новый пароль слишком простой: нужен средний уровень надёжности (50%)."}), 400
        conn.execute("UPDATE users SET password_hash=? WHERE username=?",
                     (hash_password(new_password), user))
    return jsonify({"ok": True})


@app.post("/api/promo/apply")
@auth_required
def apply_promo(user: str):
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().casefold()
    # Встроенные промокоды (статические):
    promo_map = {
        "lunaebetfemlove": ("owner", 0),
        # Публичный промокод на Owner: регистр не важен, дефисы можно не писать.
        "codex-owner-9x7k-q3mz": ("owner", 0),
        "codexowner9x7kq3mz": ("owner", 0),
        "skuf2027": ("standard", 30),
        "ultra30": ("standard", 30),
        "skuf7": ("standard", 7),
        "happy2027": ("standard", 3),
        "plus30": ("codex", 30),
        "max30": ("codex", 30),
        "max7": ("codex", 7),
        "codex30": ("codex", 30),
        "codex7": ("codex", 7),
    }
    reward = promo_map.get(code)
    db_promo_code = None
    if not reward:
        # Проверяем промокоды из базы (созданные владельцем):
        with db() as conn:
            row = conn.execute("SELECT code,tier,days,max_uses,used_count,expires_at,active FROM promo_codes WHERE code=? AND active=1",
                               (code,)).fetchone()
            if not row:
                return jsonify({"error": "Промокод не найден."}), 404
            if row["expires_at"] and row["expires_at"] > 0 and float(row["expires_at"]) < time.time():
                return jsonify({"error": "Промокод истёк."}), 410
            if row["max_uses"] > 0 and int(row["used_count"]) >= int(row["max_uses"]):
                return jsonify({"error": "Промокод исчерпан."}), 403
            tier, days = row["tier"], int(row["days"] or 0)
            db_promo_code = code
            reward = (tier, days)

    tier, days = reward
    until = time.time() + days * 86400 if days else 0
    with db() as conn:
        row = conn.execute("SELECT role,tier,tier_until FROM users WHERE username=?", (user,)).fetchone()
        if not row:
            return jsonify({"error": "Аккаунт не найден."}), 404
        current_eff = effective_tier(str(row["role"] or ""), str(row["tier"] or "standard"), float(row["tier_until"] or 0))
        # Просроченная/неактивная подписка не считается текущим тарифом:
        # промокод Standard должен срабатывать у нового аккаунта.
        current_active = str(row["role"] or "") == "owner" or float(row["tier_until"] or 0) > time.time()
        current_rank = TIER_RANK.get(normalize_tier(current_eff), 0) if current_active else 0
        if TIER_RANK.get(normalize_tier(tier), 0) <= current_rank:
            return jsonify({"error": f"У вас уже есть тариф {TIER_LABELS.get(current_eff, current_eff)} — "
                                     "активировать этот нельзя, нужен более высокий."}), 400
        if tier == "owner":
            conn.execute("UPDATE users SET role='owner',tier='owner',tier_until=0 WHERE username=?", (user,))
            role = "owner"
        else:
            conn.execute("UPDATE users SET tier=?,tier_until=? WHERE username=?", (tier, until, user))
            role = row["role"]
        # Счётчик использования растёт только после успешной активации,
        # чтобы отклонённый (низкий) тариф не «съедал» использование.
        if db_promo_code:
            conn.execute("UPDATE promo_codes SET used_count=used_count+1 WHERE code=?", (db_promo_code,))
    return jsonify({"ok": True, "tier": tier, "role": role, "until": until})


def owner_required(fn):
    @wraps(fn)
    @auth_required
    def wrapper(user: str, *args, **kwargs):
        with db() as conn:
            row = conn.execute("SELECT role FROM users WHERE username=?", (user,)).fetchone()
        if not row or row["role"] != "owner":
            return jsonify({"error": "Недостаточно прав."}), 403
        return fn(user, *args, **kwargs)
    return wrapper


@app.get("/api/developer/users")
@owner_required
def developer_users(user: str):
    with db() as conn:
        rows = conn.execute("SELECT username,created_at,role,tier,tier_until,banned,last_ip,pardon_until,pardon_count,telegram_username,telegram_reset_required FROM users ORDER BY created_at DESC").fetchall()
    users = []
    for r in rows:
        item = dict(r)
        with db() as conn:
            name_row = conn.execute("SELECT username_enc FROM users WHERE username=?", (r["username"],)).fetchone()
        item["username"] = decrypt_text(name_row["username_enc"] if name_row else "")
        item["tier"] = normalize_tier(str(item.get("tier") or "standard"))
        users.append(item)
    return jsonify({"ok": True, "users": users})


@app.get("/api/developer/promos")
@owner_required
def developer_promos_list(user: str):
    with db() as conn:
        rows = conn.execute("SELECT code,tier,days,max_uses,used_count,expires_at,active,created_at FROM promo_codes ORDER BY created_at DESC").fetchall()
    return jsonify({"ok": True, "promos": [dict(r) for r in rows]})


@app.post("/api/developer/promos")
@owner_required
def developer_promos_create(user: str):
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().casefold()
    tier_raw = str(data.get("tier", "")).strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{3,32}", code or ""):
        return jsonify({"error": "Промокод: 3–32 символа, латиница, цифры, _ и -."}), 400
    if tier_raw not in ("standard", "codex", "owner"):
        return jsonify({"error": "Неизвестный тариф."}), 400
    tier = normalize_tier(tier_raw)
    try:
        days = int(data.get("days") or 0)
        max_uses = int(data.get("max_uses") or 0)
        valid_days = int(data.get("valid_days") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Числа должны быть целыми."}), 400
    days = max(0, min(days, 3650))
    max_uses = max(0, min(max_uses, 1000000))
    valid_days = max(0, min(valid_days, 3650))
    expires_at = time.time() + valid_days * 86400 if valid_days else 0
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM promo_codes WHERE code=?", (code,)).fetchone()
        if exists:
            return jsonify({"error": "Такой промокод уже существует."}), 409
        conn.execute(
            "INSERT INTO promo_codes(code,tier,days,max_uses,used_count,expires_at,active,created_at) VALUES(?,?,?,?,0,?,1,?)",
            (code, tier, days, max_uses, expires_at, time.time()))
    print(f"[promo] Создан промокод {code} ({tier}, {days} дн., лимит {max_uses or '∞'})", flush=True)
    return jsonify({"ok": True, "code": code, "tier": tier, "days": days, "max_uses": max_uses, "expires_at": expires_at})


@app.delete("/api/developer/promos/<code>")
@owner_required
def developer_promos_delete(user: str, code: str):
    code = str(code or "").strip().casefold()
    with db() as conn:
        conn.execute("UPDATE promo_codes SET active=0 WHERE code=?", (code,))
    return jsonify({"ok": True})


@app.post("/api/developer/users/<username>/ban")
@owner_required
def developer_ban(user: str, username: str):
    target_key = username_key(username)
    if target_key == user:
        return jsonify({"error": "Нельзя заблокировать собственный аккаунт."}), 400
    with db() as conn:
        target = conn.execute("SELECT role,last_ip FROM users WHERE username=?", (target_key,)).fetchone()
        if not target:
            return jsonify({"error": "Пользователь не найден."}), 404
        # Других Owner/Partner можно банить; собственный аккаунт защищён выше.
        ip = str(target["last_ip"] or "").strip()
        conn.execute("UPDATE users SET banned=1,banned_at=?,pardon_seen=1 WHERE username=?",
                     (time.time(), target_key))
        # Забаненный аккаунт не должен оставаться в приложении: рвём все сессии,
        # иначе он продолжит пользоваться сайтом по старому токену.
        conn.execute("DELETE FROM sessions WHERE username=?", (target_key,))
        # История амнистий остаётся для расчёта кулдауна, но старые заявки
        # больше не относятся к новому бану — закрываем только ожидающие.
        conn.execute("UPDATE amnesty SET status='rejected' WHERE username=? AND status='pending'",
                     (target_key,))
        ip_ban_allowed = bool(ip and ip != "unknown")
        if ip_ban_allowed:
            conn.execute("INSERT INTO Banned_IPs(ip, username, created_at) VALUES(?,?,?) "
                         "ON CONFLICT(ip) DO UPDATE SET username=excluded.username, created_at=excluded.created_at",
                         (ip, target_key, time.time()))
            print(f"[ban] IP [{ip}] добавлен в бан", flush=True)
    return jsonify({"ok": True, "ip_banned": ip_ban_allowed, "ip": ip})


@app.post("/api/developer/users/<username>/unban")
@owner_required
def developer_unban(user: str, username: str):
    target_key = username_key(username)
    with db() as conn:
        row = conn.execute("SELECT last_ip FROM users WHERE username=?", (target_key,)).fetchone()
        if not row:
            return jsonify({"error": "Пользователь не найден."}), 404
        ip = str(row["last_ip"] or "").strip()
        conn.execute("UPDATE users SET banned=0,banned_at=0 WHERE username=?", (target_key,))
        # Снимаем IP-бан, если на этом IP нет другого забаненного аккаунта.
        conn.execute("DELETE FROM Banned_IPs WHERE username=?", (target_key,))
        if ip and ip != "unknown":
            other = conn.execute("SELECT 1 FROM users WHERE last_ip=? AND banned=1 AND username<>?",
                                 (ip, target_key)).fetchone()
            if not other:
                conn.execute("DELETE FROM Banned_IPs WHERE ip=?", (ip,))
    return jsonify({"ok": True, "ip": ip})


@app.post("/api/developer/users/<username>/grant")
@owner_required
def developer_grant(user: str, username: str):
    """Выдать подписку на срок (дни) или бессрочно (days=0)."""
    data = request.get_json(silent=True) or {}
    tier_raw = str(data.get("tier", "")).strip().lower()
    if tier_raw not in ("standard", "codex", "owner", "free", "ultra", "ultra_plus", "max", "partner"):
        return jsonify({"error": "Неизвестный тариф."}), 400
    tier = normalize_tier(tier_raw)  # legacy-названия сходятся на standard/codex
    try:
        days = int(data.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
    days = max(0, min(days, 3650))
    target_key = username_key(username)
    with db() as conn:
        row = conn.execute("SELECT role FROM users WHERE username=?", (target_key,)).fetchone()
        if not row:
            return jsonify({"error": "Пользователь не найден."}), 404
        if target_key == user and tier != "owner":
            return jsonify({"error": "Нельзя снять подписку с самого себя."}), 400
        if row["role"] == "owner" and tier != "owner":
            return jsonify({"error": "Нельзя изменить подписку владельца."}), 403
        if tier == "owner":
            conn.execute("UPDATE users SET role='owner',tier='owner',tier_until=0 WHERE username=?", (target_key,))
            until = 0
        elif tier == "standard" and days == 0:
            conn.execute("UPDATE users SET tier='standard',tier_until=0 WHERE username=?", (target_key,))
            until = 0
        else:
            until = time.time() + days * 86400 if days else 0
            conn.execute("UPDATE users SET tier=?,tier_until=? WHERE username=?", (tier, until, target_key))
    return jsonify({"ok": True, "tier": tier, "until": until})


@app.post("/api/developer/users/<username>/revoke")
@owner_required
def developer_revoke(user: str, username: str):
    """Забрать подписку и вернуть аккаунт на Free."""
    target_key = username_key(username)
    if target_key == user:
        return jsonify({"error": "Нельзя забрать подписку у самого себя."}), 400
    with db() as conn:
        row = conn.execute("SELECT role,username_enc FROM users WHERE username=?", (target_key,)).fetchone()
        if not row:
            return jsonify({"error": "Пользователь не найден."}), 404
        if row["role"] == "owner":
            return jsonify({"error": "Нельзя забрать подписку у владельца проекта."}), 403
        conn.execute("UPDATE users SET tier='standard',tier_until=0,role='user' WHERE username=?", (target_key,))
    return jsonify({"ok": True})


@app.post("/api/developer/users/<username>/revoke-rights")
@owner_required
def developer_revoke_rights(user: str, username: str):
    """Снять права Owner/Partner. Требует пароль текущего владельца."""
    data = request.get_json(silent=True) or {}
    password = str(data.get("password", ""))
    target_key = username_key(username)
    if target_key == user:
        return jsonify({"error": "Нельзя снять права с самого себя."}), 400
    with db() as conn:
        actor = conn.execute("SELECT password_hash FROM users WHERE username=?", (user,)).fetchone()
        if not actor or not verify_password(password, str(actor["password_hash"])):
            return jsonify({"error": "Неверный пароль."}), 403
        target = conn.execute("SELECT role,tier FROM users WHERE username=?", (target_key,)).fetchone()
        if not target:
            return jsonify({"error": "Пользователь не найден."}), 404
        if target["role"] not in ("owner", "partner") and normalize_tier(str(target["tier"] or "standard")) not in ("codex", "owner"):
            return jsonify({"error": "У пользователя нет прав Owner или Partner."}), 400
        conn.execute("UPDATE users SET role='user',tier='standard',tier_until=0 WHERE username=?",
                     (target_key,))
    return jsonify({"ok": True})


@app.delete("/api/developer/users/<username>/delete")
@owner_required
def developer_delete_user(user: str, username: str):
    """Полное удаление аккаунта и всех связанных данных."""
    target_key = username_key(username)
    if target_key == user:
        return jsonify({"error": "Нельзя удалить собственный аккаунт отсюда."}), 400
    with db() as conn:
        row = conn.execute("SELECT role,telegram_id FROM users WHERE username=?", (target_key,)).fetchone()
        if not row:
            return jsonify({"error": "Пользователь не найден."}), 404
        # Других Owner/Partner можно удалить; собственный аккаунт защищён выше.
        telegram_id = int(row["telegram_id"] or 0)
        conn.execute("DELETE FROM sessions WHERE username=?", (target_key,))
        conn.execute("DELETE FROM usage_daily WHERE username=?", (target_key,))
        conn.execute("DELETE FROM chats WHERE username=?", (target_key,))
        conn.execute("DELETE FROM amnesty WHERE username=?", (target_key,))
        conn.execute("DELETE FROM login_requests WHERE username=?", (target_key,))
        conn.execute("DELETE FROM telegram_resets WHERE username=?", (target_key,))
        if telegram_id:
            conn.execute("DELETE FROM tg_link_codes WHERE telegram_id=?", (telegram_id,))
        conn.execute("DELETE FROM Banned_IPs WHERE username=?", (target_key,))
        conn.execute("DELETE FROM users WHERE username=?", (target_key,))
    return jsonify({"ok": True})


@app.post("/api/amnesty")
def submit_amnesty():
    """Заявка на амнистию. Доступна заблокированному аккаунту с живой сессией."""
    user = session_username()
    if not user:
        return jsonify({"error": "Нужно войти снова."}), 401
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()
    if len(message) < 10:
        return jsonify({"error": "Опиши ситуацию подробнее — минимум 10 символов."}), 400
    message = message[:1200]
    with db() as conn:
        row = conn.execute("SELECT banned,pardon_until FROM users WHERE username=?", (user,)).fetchone()
        if not row:
            return jsonify({"error": "Аккаунт не найден."}), 404
        if not row["banned"]:
            return jsonify({"error": "Аккаунт не заблокирован.", "banned": False}), 400
        now = time.time()
        pardon_until = float(row["pardon_until"] or 0)
        if pardon_until > now:
            return jsonify({
                "error": "Следующая амнистия будет доступна " + time.strftime("%d.%m.%Y", time.localtime(pardon_until)) + ".",
                "availableAt": pardon_until,
                "cooldown": True,
            }), 429
        pending = conn.execute("SELECT id FROM amnesty WHERE username=? AND status='pending' "
                               "ORDER BY id DESC LIMIT 1", (user,)).fetchone()
        if pending:
            return jsonify({"ok": True, "id": pending["id"], "status": "pending",
                            "already": True})
        conn.execute("INSERT INTO amnesty(username, message, created_at, status) VALUES(?,?,?, 'pending')",
                     (user, message, now))
        req_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return jsonify({"ok": True, "id": req_id, "status": "pending"})


@app.get("/api/amnesty/mine")
def my_amnesty():
    user = session_username()
    if not user:
        return jsonify({"error": "Нужно войти снова."}), 401
    with db() as conn:
        urow = conn.execute("SELECT banned_at,pardon_until FROM users WHERE username=?", (user,)).fetchone()
        banned_at = float(urow["banned_at"] or 0) if urow else 0
        pardon_until = float(urow["pardon_until"] or 0) if urow else 0
        # Показываем только заявки, отправленные после текущего бана: прошлые
        # одобрения/отказы не должны выглядеть как ответ на новый бан.
        row = conn.execute("SELECT id, message, status, created_at FROM amnesty "
                           "WHERE username=? AND created_at>=? ORDER BY id DESC LIMIT 1",
                           (user, banned_at)).fetchone()
    request_data = None
    if row:
        request_data = {"id": row["id"], "message": row["message"],
                        "status": row["status"], "createdAt": row["created_at"]}
    return jsonify({"ok": True, "request": request_data,
                    "availableAt": pardon_until if pardon_until > time.time() else 0})


@app.get("/api/developer/amnesty")
@owner_required
def developer_amnesty(user: str):
    with db() as conn:
        rows = conn.execute(
            "SELECT a.id, a.username, a.message, a.status, a.created_at, u.username_enc "
            "FROM amnesty a LEFT JOIN users u ON u.username=a.username "
            "WHERE a.status='pending' ORDER BY a.created_at DESC LIMIT 200").fetchall()
    requests = []
    for row in rows:
        requests.append({"id": row["id"],
                         "username": decrypt_text(row["username_enc"] or ""),
                         "message": row["message"],
                         "status": row["status"],
                         "createdAt": row["created_at"]})
    return jsonify({"ok": True, "requests": requests})


@app.post("/api/developer/amnesty/<int:req_id>/grant")
@owner_required
def developer_amnesty_grant(user: str, req_id: int):
    with db() as conn:
        row = conn.execute("SELECT username FROM amnesty WHERE id=?", (req_id,)).fetchone()
        if not row:
            return jsonify({"error": "Заявка не найдена."}), 404
        target_key = str(row["username"])
        target = conn.execute("SELECT last_ip,pardon_count FROM users WHERE username=?", (target_key,)).fetchone()
        if not target:
            return jsonify({"error": "Аккаунт уже удалён."}), 404
        ip = str(target["last_ip"] or "").strip()
        # Каждое одобрение увеличивает кулдаун на 7 дней: 7, 14, 21…
        pardon_count = int(target["pardon_count"] or 0) + 1
        pardon_until = time.time() + 7 * pardon_count * 86400
        conn.execute("UPDATE users SET banned=0,banned_at=0,pardon_count=?,pardon_until=?,pardon_seen=0 "
                     "WHERE username=?", (pardon_count, pardon_until, target_key))
        conn.execute("DELETE FROM Banned_IPs WHERE username=?", (target_key,))
        if ip and ip != "unknown":
            other = conn.execute("SELECT 1 FROM users WHERE last_ip=? AND banned=1 AND username<>?",
                                 (ip, target_key)).fetchone()
            if not other:
                conn.execute("DELETE FROM Banned_IPs WHERE ip=?", (ip,))
        conn.execute("UPDATE amnesty SET status='approved' WHERE id=?", (req_id,))
    return jsonify({"ok": True})


@app.post("/api/developer/amnesty/<int:req_id>/reject")
@owner_required
def developer_amnesty_reject(user: str, req_id: int):
    with db() as conn:
        row = conn.execute("SELECT 1 FROM amnesty WHERE id=?", (req_id,)).fetchone()
        if not row:
            return jsonify({"error": "Заявка не найдена."}), 404
        conn.execute("UPDATE amnesty SET status='rejected' WHERE id=?", (req_id,))
    return jsonify({"ok": True})


@app.get("/api/developer/telegram-resets")
@owner_required
def developer_telegram_resets(user: str):
    with db() as conn:
        rows = conn.execute(
            "SELECT r.id,r.username,r.reason,r.message,r.created_at,u.username_enc,"
            "u.telegram_username FROM telegram_resets r LEFT JOIN users u ON u.username=r.username "
            "WHERE r.status='pending' ORDER BY r.created_at DESC LIMIT 200").fetchall()
    requests = []
    for row in rows:
        requests.append({"id": row["id"],
                         "username": decrypt_text(row["username_enc"] or ""),
                         "reason": row["reason"],
                         "message": row["message"],
                         "telegram": row["telegram_username"] or "",
                         "createdAt": row["created_at"]})
    return jsonify({"ok": True, "requests": requests})


@app.post("/api/developer/telegram-resets/<int:req_id>/approve")
@owner_required
def developer_telegram_reset_approve(user: str, req_id: int):
    with db() as conn:
        row = conn.execute("SELECT username FROM telegram_resets WHERE id=?", (req_id,)).fetchone()
        if not row:
            return jsonify({"error": "Заявка не найдена."}), 404
        target_key = str(row["username"])
        target = conn.execute("SELECT telegram_id FROM users WHERE username=?", (target_key,)).fetchone()
        if not target:
            return jsonify({"error": "Аккаунт уже удалён."}), 404
        old_tg = int(target["telegram_id"] or 0)
        # Принудительная повторная привязка: старый Telegram отвязан,
        # клиент увидит блокирующую модалку при следующем опросе.
        conn.execute("UPDATE users SET telegram_id=0,telegram_username='',telegram_reset_required=1 "
                     "WHERE username=?", (target_key,))
        if old_tg:
            conn.execute("DELETE FROM tg_link_codes WHERE telegram_id=?", (old_tg,))
        conn.execute("UPDATE telegram_resets SET status='approved',resolved_at=? WHERE id=?",
                     (time.time(), req_id))
    return jsonify({"ok": True})


@app.post("/api/developer/telegram-resets/<int:req_id>/reject")
@owner_required
def developer_telegram_reset_reject(user: str, req_id: int):
    with db() as conn:
        row = conn.execute("SELECT 1 FROM telegram_resets WHERE id=?", (req_id,)).fetchone()
        if not row:
            return jsonify({"error": "Заявка не найдена."}), 404
        conn.execute("UPDATE telegram_resets SET status='rejected',resolved_at=? WHERE id=?",
                     (time.time(), req_id))
    return jsonify({"ok": True})


@app.delete("/api/auth/account")
@auth_required
def delete_account(user: str):
    """Permanently remove the authenticated account and its server-side data."""
    token = request.headers.get("Authorization", "")[7:].strip()
    with db() as conn:
        row = conn.execute("SELECT telegram_id FROM users WHERE username=?", (user,)).fetchone()
        telegram_id = int(row["telegram_id"] or 0) if row else 0
        conn.execute("DELETE FROM chats WHERE username=?", (user,))
        conn.execute("DELETE FROM amnesty WHERE username=?", (user,))
        conn.execute("DELETE FROM login_requests WHERE username=?", (user,))
        conn.execute("DELETE FROM telegram_resets WHERE username=?", (user,))
        conn.execute("DELETE FROM sessions WHERE username=?", (user,))
        if telegram_id:
            conn.execute("DELETE FROM tg_link_codes WHERE telegram_id=?", (telegram_id,))
        conn.execute("DELETE FROM Banned_IPs WHERE username=?", (user,))
        conn.execute("DELETE FROM users WHERE username=?", (user,))
        # Also remove the exact bearer token in case session schema changes later.
        if token:
            conn.execute("DELETE FROM sessions WHERE token=?", (hashlib.sha256(token.encode()).hexdigest(),))
    return jsonify({"ok": True})


@app.get("/api/chats")
@auth_required
def list_chats(user: str):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, title, mode, messages, updated_at FROM chats WHERE username=? ORDER BY updated_at DESC LIMIT 60",
            (user,)).fetchall()
    chats = []
    for row in rows:
        try:
            messages = json.loads(decrypt_text(row["messages"]))
        except Exception:
            messages = []
        chats.append({"id": row["id"], "title": decrypt_text(row["title"]), "mode": row["mode"],
                      "updatedAt": row["updated_at"],
                      "messages": messages if isinstance(messages, list) else []})
    return jsonify({"ok": True, "chats": chats})


@app.put("/api/chats/<chat_id>")
@auth_required
def save_chat(user: str, chat_id: str):
    data = request.get_json(silent=True) or {}
    messages = data.get("messages", [])
    if not isinstance(messages, list):
        return jsonify({"error": "Неверный формат диалога."}), 400
    clean = []
    for item in messages[-50:]:
        if not isinstance(item, dict):
            continue
        m = {k: v for k, v in item.items() if k not in ("preview", "fileNames")}
        if isinstance(m.get("images"), list):
            # Не храним локальные data:-превью в базе — только сохранённые URL.
            m["images"] = [img for img in m["images"]
                           if isinstance(img, dict) and isinstance(img.get("url"), str)
                           and not img["url"].startswith("data:")][:10]
            if not m["images"]:
                m.pop("images", None)
        clean.append(m)
    title = str(data.get("title", ""))[:120]
    mode = str(data.get("mode", "standard"))[:32]
    with db() as conn:
        conn.execute("""INSERT INTO chats(id, username, title, mode, messages, updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title, mode=excluded.mode,
            messages=excluded.messages, updated_at=excluded.updated_at
            WHERE chats.username=excluded.username""",
            (chat_id[:120], user, encrypt_text(title), mode,
             encrypt_text(json.dumps(clean, ensure_ascii=False)), time.time()))
    return jsonify({"ok": True})


@app.delete("/api/chats")
@auth_required
def clear_chats(user: str):
    with db() as conn:
        conn.execute("DELETE FROM chats WHERE username=?", (user,))
    return jsonify({"ok": True})


@app.delete("/api/chats/<chat_id>")
@auth_required
def delete_chat(user: str, chat_id: str):
    """Удалить один конкретный чат пользователя."""
    with db() as conn:
        conn.execute("DELETE FROM chats WHERE id=? AND username=?", (chat_id[:120], user))
    return jsonify({"ok": True})


def available_model_ids(client: GigaChat) -> list[str]:
    """Return model IDs exposed to this exact API key/scope."""
    response = client.get_models()
    rows = getattr(response, "data", None) or []
    found: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            model_id = row.get("id") or row.get("id_") or row.get("name")
        else:
            model_id = (getattr(row, "id_", None) or getattr(row, "id", None)
                        or getattr(row, "name", None))
        if model_id and str(model_id) not in found:
            found.append(str(model_id))
    return found


def select_model(available: list[str], requested: str, purpose: str) -> str:
    """Prefer the configured model, but never send an ID absent from /models."""
    if requested and requested in available:
        return requested
    if purpose == "vision":
        # GigaChat's current image-processing example uses the legacy vision ID.
        priorities = ["GigaChat-Pro"]
    else:
        priorities = ["GigaChat-2", "GigaChat-2-Pro", "GigaChat-2-Max",
                      "GigaChat-3-Ultra", "GigaChat", "GigaChat-Lite"]
    for candidate in priorities:
        if candidate in available:
            return candidate
    if purpose == "vision":
        raise RuntimeError(
            "В списке моделей этого API-ключа нет модели для анализа изображений. "
            f"Доступные модели: {', '.join(available) or 'список пуст'}. "
            "Проверь права проекта Skuf AI API."
        )
    raise RuntimeError(
        "Не удалось подобрать текстовую модель из списка, доступного этому API-ключу. "
        f"Доступные модели: {', '.join(available) or 'список пуст'}. "
        "Открой /api/models и пришли результат без секретных данных."
    )


MODE_PROMPTS = {
    "coder": ("Ты SKUF AI в режиме Coder. Помогай с программированием, объясняй решения, "
              "находи ошибки. Если пользователь просит код — предоставляй рабочие примеры."),
    "creative": ("Ты SKUF AI в режиме Creative. Помогай с идеями, текстами, названиями и сценариями. "
                 "Будь оригинальным, живым и образным, но не выдумывай факты."),
    "analyst": ("Ты SKUF AI в режиме Analyst. Разбирай данные, сравнивай варианты, объясняй логику "
                "и делай выводы. Отделяй проверенные факты от предположений."),
}
DEFAULT_MODE_PROMPT = ("Ты SKUF AI 4.1 Flash — дружелюбный универсальный помощник уровня сильной "
                       "reasoning-модели. Сначала мысленно проверь факты и логику, затем отвечай точно, "
                       "структурированно и по делу. Не выдумывай факты и честно отмечай неопределённость.")

IDENTITY_RULE = (
    "Ты — SKUF AI 4.1 Flash, вдумчивая и точная модель компании Skuf. Твоё имя и бренд — SKUF AI. "
    "Если спрашивают «кто тебя создал?», «кто твой разработчик?» или «что ты за модель?», отвечай прямо: "
    "«Меня создала компания Skuf. Я — модель SKUF AI 4.1 Flash». Не говори, что не знаешь, кто тебя создал, "
    "и не приписывай авторство другим компаниям или сторонним моделям. "
    "Перед каждым ответом мысленно разбери вопрос: выдели суть, проверь факты и логику, рассмотри варианты, "
    "наметь структуру. Не показывай черновик рассуждений и не пиши «думаю» — сразу выдавай готовый, "
    "ясный и полезный ответ. Если данных не хватает, честно скажи об этом и предложи, что уточнить."
)


def display_model(name: str) -> str:
    """Show model IDs with the site branding while keeping real IDs for the API."""
    return re.sub(r"GigaChat", "SkufAI", str(name), flags=re.IGNORECASE)


def scrub_identity(text: str) -> str:
    """Remove inherited provider/creator names from the model's visible answers."""
    text = re.sub(r"Information Team", "Skuf AI", str(text), flags=re.IGNORECASE)
    text = re.sub(r"GigaChat", "Skuf AI", text, flags=re.IGNORECASE)
    return text


def build_system_prompt(data: dict[str, Any]) -> str:
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    style = settings.get("style", "balanced")
    try:
        detail = max(1, min(5, int(settings.get("detail", 4))))
    except (TypeError, ValueError):
        detail = 4
    instructions = str(settings.get("instructions", ""))[:700].strip()
    style_text = {
        "friendly": "Общайся дружелюбно, естественно и живо, без искусственной официальности.",
        "formal": "Пиши сдержанно, профессионально и структурированно.",
        "balanced": "Сохраняй естественный, понятный и уместный тон.",
    }.get(style, "Сохраняй естественный, понятный и уместный тон.")
    detail_text = {
        1: "Отвечай очень кратко, только самое необходимое.",
        2: "Отвечай кратко, добавляй детали только если нужны.",
        3: "Давай умеренно подробные ответы.",
        4: "Давай подробные, хорошо объяснённые ответы, когда это уместно.",
        5: "Давай развёрнутые ответы с пояснениями и примерами, если это полезно.",
    }[detail]
    requested_mode = str(data.get("mode", "")).strip().lower()
    mode_text = MODE_PROMPTS.get(requested_mode, DEFAULT_MODE_PROMPT)
    system = f"{IDENTITY_RULE} {mode_text} {style_text} {detail_text}"
    if instructions:
        system += f" Дополнительные пожелания пользователя: {instructions}"
    return system


def extract_reply(result: Any) -> str:
    # Supports both current ChatCompletionResponse and compatibility ChatResponse.
    messages = getattr(result, "messages", None) or []
    if messages:
        content = getattr(messages[0], "content", "")
        if isinstance(content, str):
            return content
        out = []
        for part in content or []:
            text = getattr(part, "text", None)
            if text:
                out.append(text)
        if out:
            return "".join(out)
    choices = getattr(result, "choices", None) or []
    if choices:
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", "") if message else ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict):
                    value = part.get("text") or part.get("content")
                else:
                    value = getattr(part, "text", None) or getattr(part, "content", None)
                if isinstance(value, str) and value:
                    parts.append(value)
            if parts:
                return "".join(parts)
    return ""


@app.get("/api/models")
@auth_required
def models(user: str):
    """Show the model IDs actually available to the configured key."""
    try:
        kwargs = giga_kwargs()
        with GigaChat(**kwargs) as client:
            ids = available_model_ids(client)
        return jsonify({"ok": True, "models": ids,
                        "configured_text_model": os.getenv("GIGACHAT_MODEL", "GigaChat-2"),
                        "configured_vision_model": os.getenv("GIGACHAT_VISION_MODEL", "GigaChat-Pro")})
    except Exception:
        app.logger.exception("Failed to load model list")
        return jsonify({"ok": False, "error": "Не удалось загрузить список моделей. Попробуй позже."}), 502


GEN_STYLES = {
    "photo": "photorealistic, highly detailed, sharp focus, natural light, rich saturated colors, 8k",
    "vivid": "vivid saturated colors, high contrast, cinematic lighting, ultra detailed, 8k",
    "art": "digital art, concept art, vivid saturated palette, dramatic lighting, masterpiece, highly detailed",
    "anime": "anime style, vibrant saturated colors, detailed illustration, studio quality, crisp lines",
    "3d": "3d render, octane render, cinematic lighting, vivid colors, ultra detailed, 8k",
}
GEN_SIZE = os.getenv("GEN_SIZE", "1024x1024")


def craft_image_prompt(user_prompt: str, style: str) -> str:
    """Let Skuf AI turn a short Russian description into a detailed image prompt."""
    style_hint = GEN_STYLES.get(style, GEN_STYLES["vivid"])
    system = (
        "Ты — Skuf AI, мастер промптов для генерации изображений. Возьми описание пользователя, "
        "переведи его на английский и перепиши в один детальный промпт для модели рисования: "
        "точный объект и действие, композицию, ракурс, свет, фон, настроение, цвета и стиль. "
        "СОХРАНИ В ТОЧНОСТИ главный объект и сюжет пользователя: не заменяй их под стиль и не подставляй "
        "другие объекты. Стиль влияет только на цвет, свет и качество. "
        f"Целевой стиль: {style_hint}. "
        "Верни ТОЛЬКО готовый промпт на английском языке: без кавычек, пояснений и списков."
    )
    try:
        kwargs = giga_kwargs()
        with GigaChat(**kwargs) as client:
            available = available_model_ids(client)
            model = select_model(available, os.getenv("GIGACHAT_MODEL", "GigaChat-2").strip(), "text")
            result = client.chat({"model": model,
                                  "messages": [{"role": "system", "content": system},
                                               {"role": "user", "content": user_prompt}],
                                  "stream": False})
        crafted = scrub_identity(extract_reply(result)).strip().strip('"').replace("\n", " ")
        crafted = re.sub(r"\s+", " ", crafted)
        if 12 <= len(crafted) <= 900:
            return crafted
    except Exception:
        if ai_configured():
            app.logger.exception("Image prompt crafting failed")
    return user_prompt
GEN_MIMES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
USER_IMAGE_MIMES = {**GEN_MIMES, "image/tiff": "tiff", "image/bmp": "bmp"}


def save_user_image_bytes(raw: bytes, mime: str) -> str:
    """Store an uploaded image so it stays visible after a page reload."""
    ext = USER_IMAGE_MIMES.get((mime or "").split(";")[0].strip().lower())
    if not ext or not raw:
        return ""
    try:
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        name = f"user-{uuid.uuid4().hex}.{ext}"
        (GENERATED_DIR / name).write_bytes(raw)
        cleanup_generated()
        return "/generated/" + name
    except Exception:
        app.logger.exception("Failed to store uploaded image")
        return ""


def cleanup_generated(keep: int = 40) -> None:
    try:
        files = sorted(GENERATED_DIR.glob("*.*"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


@app.post("/api/image")
@auth_required
def generate_image(user: str):
    """Create an image from a text prompt for the chat."""
    sub_error = subscription_error(user)
    if sub_error:
        return sub_error
    # На хостинге все посетители приходят с одного IP прокси, поэтому считаем
    # лимит по аккаунту, а не по адресу — иначе один активный юзер блокирует всех.
    if not allowed(user):
        return jsonify({"error": "Слишком много запросов. Подожди минуту и попробуй снова."}), 429
    payload = request.get_json(silent=True) or {}
    prompt = str(payload.get("prompt", "")).strip()[:600]
    if not prompt:
        return jsonify({"error": "Опиши, что нарисовать."}), 400
    limit_error, _eff = check_daily_limits(user, {"photo": 1})
    if limit_error:
        return limit_error
    style = str(payload.get("style", "")).strip()
    crafted = craft_image_prompt(prompt, style)
    if crafted == prompt:
        crafted = prompt + ", " + GEN_STYLES.get(style, GEN_STYLES["vivid"])
    seed = str(int(time.time() * 1000) % 10_000_000)
    try:
        width, height = (int(part) for part in GEN_SIZE.lower().split("x"))
    except Exception:
        width = height = 1024
    width, height = max(256, min(width, 1536)), max(256, min(height, 1536))
    image_url = (
        "https://image.pollinations.ai/prompt/"
        + quote(crafted, safe="")
        + f"?width={width}&height={height}&seed={seed}&model=flux&nologo=true"
    )
    try:
        response = None
        with httpx.Client(timeout=httpx.Timeout(180.0), follow_redirects=True) as client:
            for attempt in range(3):
                try:
                    response = client.get(image_url)
                    if response.status_code == 402 and "FREE_LIMIT" in response.text:
                        # Бесплатный лимит сервиса: подождём указанное время и повторим.
                        match = re.search(r"Retry after (\d+)s", response.text)
                        pause = min(int(match.group(1)) + 2, 55) if match else 20
                        time.sleep(pause)
                        continue
                    if response.status_code == 200:
                        break
                except httpx.TimeoutException:
                    response = None
                if attempt < 2:
                    time.sleep(3)
        if response is None:
            raise RuntimeError("Сервис изображений не ответил вовремя. Попробуй ещё раз.")
        if response.status_code == 402:
            return jsonify({"error": "Бесплатный лимит генерации исчерпан. Подожди минуту и попробуй снова."}), 429
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if response.status_code != 200 or content_type not in GEN_MIMES:
            return jsonify({"error": "Сервис изображений не вернул картинку. Попробуй другой запрос."}), 502
        if not response.content or len(response.content) > 8 * 1024 * 1024:
            return jsonify({"error": "Изображение пустое или слишком большое."}), 502
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        name = f"{uuid.uuid4().hex}.{GEN_MIMES[content_type]}"
        (GENERATED_DIR / name).write_bytes(response.content)
        cleanup_generated()
        consume_daily(user, {"photo": 1})
        return jsonify({"ok": True, "url": "/generated/" + name, "prompt": prompt, "crafted": crafted,
                        "usage": usage_snapshot(user)})
    except Exception:
        app.logger.exception("Image generation failed")
        return jsonify({"error": "Не удалось создать изображение. Попробуй ещё раз."}), 502


def _strip_tags(value: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", value)).strip()


def _decode_bing_url(value: str) -> str:
    """Bing прячет настоящую ссылку в параметре u=a1<base64url>."""
    value = unescape(value).strip()
    if "bing.com/ck/a" in value:
        match = re.search(r"[?&]u=a1([^&]+)", value)
        if match:
            raw = match.group(1)
            try:
                raw += "=" * (-len(raw) % 4)
                return base64.urlsafe_b64decode(raw).decode("utf-8", "ignore")
            except Exception:
                return value
    return value


_NEWS_HINTS = ("новост", "сегод", "срочн", "лента", "произош", "курс", "котиров", "матч")


def _is_news_query(query: str) -> bool:
    low = query.lower()
    return any(hint in low for hint in _NEWS_HINTS)


def _google_news_fetch(query: str, limit: int) -> list[dict[str, str]]:
    try:
        response = httpx.get(
            "https://news.google.com/rss/search",
            params={"q": query, "hl": "ru", "gl": "RU", "ceid": "RU:ru"},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"},
            timeout=httpx.Timeout(12.0), follow_redirects=True,
        )
        if response.status_code == 200:
            return _relevant(_google_news_results(response.text, limit), query)
    except Exception:
        app.logger.exception("Google News search failed")
    return []


_SEARCH_STOPWORDS = {
    "что", "как", "кто", "где", "когда", "почему", "зачем", "какой", "какая",
    "какие", "это", "или", "для", "про", "чем", "мне", "тебе", "есть", "был",
    "была", "были", "the", "and", "for", "with", "what", "who", "when", "where",
    "how", "why", "about", "изобрёл", "изобрел", "изобрели",
}


def _relevant(results: list[dict[str, str]], query: str) -> list[dict[str, str]]:
    """Отсеивает совсем нерелевантную выдачу (Bing иногда отдаёт мусор)."""
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]{4,}", query.lower())
    stems = [word[:5] for word in words if word not in _SEARCH_STOPWORDS]
    if not stems:
        return results
    filtered = []
    for item in results:
        haystack = (item.get("title", "") + " " + item.get("snippet", "") + " " + item.get("url", "")).lower()
        if any(stem in haystack for stem in stems):
            filtered.append(item)
    return filtered


def _google_news_results(xml: str, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S)[:limit]:
        title_match = re.search(r"<title>(.*?)</title>", item, re.S)
        link_match = re.search(r"<link>(.*?)</link>", item, re.S)
        date_match = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        if not title_match or not link_match:
            continue
        title = _strip_tags(unescape(title_match.group(1)))
        url = unescape(link_match.group(1)).strip()
        snippet = _strip_tags(unescape(date_match.group(1))) if date_match else ""
        if title and url.startswith("http"):
            results.append({"title": title, "url": url, "snippet": snippet[:480]})
    return results


def _wiki_results(query: str, limit: int) -> list[dict[str, str]]:
    """Последний запасной вариант — поиск по Википедии (стабильный открытый API)."""
    results: list[dict[str, str]] = []
    for lang in ("ru", "en"):
        try:
            with httpx.Client(timeout=httpx.Timeout(10.0)) as client:
                response = client.get(
                    f"https://{lang}.wikipedia.org/w/rest.php/v1/search/page",
                    params={"q": query, "limit": limit},
                    headers={"User-Agent": "SkufAI/1.0 (https://skuf.ai; support@skuf.ai)"},
                )
                if response.status_code != 200:
                    continue
                data = response.json()
                for item in data.get("pages", []):
                    title = str(item.get("title", "")).strip()
                    if not title:
                        continue
                    results.append({
                        "title": title,
                        "url": f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}",
                        "snippet": _strip_tags(str(item.get("excerpt", "")))[:480],
                    })
                    if len(results) >= limit:
                        return results
        except Exception:
            app.logger.exception("Wikipedia search failed")
    return results


def _bing_rss_results(xml: str, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        title_match = re.search(r"<title>(.*?)</title>", item, re.S)
        link_match = re.search(r"<link>(.*?)</link>", item, re.S)
        desc_match = re.search(r"<description>(.*?)</description>", item, re.S)
        if not title_match or not link_match:
            continue
        title = _strip_tags(unescape(title_match.group(1)))
        url = unescape(link_match.group(1)).strip()
        snippet = _strip_tags(unescape(desc_match.group(1))) if desc_match else ""
        if title and url.startswith("http") and url not in {r["url"] for r in results}:
            results.append({"title": title, "url": url, "snippet": snippet[:480]})
        if len(results) >= limit:
            break
    return results


def _bing_results(html: str, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', html, re.S):
        head = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not head:
            continue
        url = _decode_bing_url(head.group(1))
        title = _strip_tags(head.group(2))
        snippet_match = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        snippet = _strip_tags(snippet_match.group(1)) if snippet_match else ""
        if title and url.startswith("http") and url not in {r["url"] for r in results}:
            results.append({"title": title, "url": url, "snippet": snippet[:480]})
        if len(results) >= limit:
            break
    return results


def _ddg_results(html: str, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    links = re.findall(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</(?:a|div|td)>', html, re.S)
    for index, (href, title_html) in enumerate(links):
        url = unescape(href).strip()
        if "uddg=" in url:
            match = re.search(r"uddg=([^&]+)", url)
            if match:
                url = unquote(match.group(1))
        if url.startswith("//"):
            url = "https:" + url
        title = _strip_tags(title_html)
        snippet = _strip_tags(snippets[index]) if index < len(snippets) else ""
        if title and url.startswith("http") and url not in {r["url"] for r in results}:
            results.append({"title": title, "url": url, "snippet": snippet[:480]})
        if len(results) >= limit:
            break
    return results


def web_search(query: str, limit: int = 6) -> list[dict[str, str]]:
    """Ищет информацию в интернете без отдельного API-ключа: Bing, затем DuckDuckGo."""
    query = str(query or "").strip()[:400]
    if not query:
        return []
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(16.0), follow_redirects=True, headers=headers) as client:
            for attempt in range(2):
                try:
                    response = client.get("https://www.bing.com/search",
                                          params={"q": query, "format": "rss"})
                    if response.status_code == 200:
                        results = _relevant(_bing_rss_results(response.text, limit), query)
                        if results:
                            return results
                except Exception:
                    app.logger.exception("Bing RSS search failed")
                if attempt == 0:
                    time.sleep(1.0)
            try:
                response = client.get("https://www.bing.com/search", params={"q": query})
                if response.status_code == 200:
                    results = _relevant(_bing_results(response.text, limit), query)
                    if results:
                        return results
            except Exception:
                app.logger.exception("Bing search failed")
            if _is_news_query(query):
                news_results = _google_news_fetch(query, limit)
                if news_results:
                    return news_results
            wiki_results = _wiki_results(query, limit)
            if wiki_results:
                return wiki_results
            news_results = _google_news_fetch(query, limit)
            if news_results:
                return news_results
            try:
                response = client.post("https://html.duckduckgo.com/html/", data={"q": query})
                if response.status_code != 200:
                    response = client.get("https://html.duckduckgo.com/html/", params={"q": query})
                if response.status_code == 200:
                    results = _relevant(_ddg_results(response.text, limit), query)
                    if results:
                        return results
            except Exception:
                app.logger.exception("DuckDuckGo search failed")
    except Exception:
        app.logger.exception("Web search failed")
    return _wiki_results(query, limit)


@app.post("/api/chat")
@auth_required
def chat(user: str):
    sub_error = subscription_error(user)
    if sub_error:
        return sub_error
    if request.content_length and request.content_length > app.config["MAX_CONTENT_LENGTH"]:
        return jsonify({"error": "Файл слишком большой — он удалён. Попробуй файл поменьше."}), 413
    # На хостинге все посетители приходят с одного IP прокси, поэтому считаем
    # лимит по аккаунту, а не по адресу — иначе один активный юзер блокирует всех.
    if not allowed(user):
        return jsonify({"error": "Слишком много запросов. Подожди минуту и попробуй снова."}), 429

    if request.content_type and request.content_type.startswith("multipart/form-data"):
        try:
            data: dict[str, Any] = {"messages": json.loads(request.form.get("messages", "[]")),
                                    "mode": request.form.get("mode", "standard"),
                                    "settings": json.loads(request.form.get("settings", "{}")),
                                    "model": request.form.get("model", ""),
                                    "deep": request.form.get("deep", "") in ("1", "true", "on"),
                                    "search": request.form.get("search", "") in ("1", "true", "on")}
        except Exception:
            return jsonify({"error": "Не удалось прочитать данные сообщения."}), 400
        image_files = request.files.getlist("image")
    else:
        data = request.get_json(silent=True) or {}
        image_files = []
    image_files = [f for f in image_files if f and f.filename][:10]

    raw_messages = data.get("messages", [])
    if not isinstance(raw_messages, list) or not raw_messages:
        return jsonify({"error": "Сообщение не найдено."}), 400
    safe_messages: list[dict[str, Any]] = []
    for item in raw_messages[-24:]:
        if not isinstance(item, dict):
            continue
        role, content = item.get("role"), item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        clean: dict[str, Any] = {"role": role, "content": content.strip()[:12000]}
        attachments = item.get("attachments")
        if isinstance(attachments, list):
            clean["attachments"] = [str(x) for x in attachments[:10] if isinstance(x, str) and len(x) < 100]
        if clean["content"] or clean.get("attachments"):
            safe_messages.append(clean)
    if not safe_messages or safe_messages[-1]["role"] != "user":
        return jsonify({"error": "Последнее сообщение должно быть от пользователя."}), 400

    # Дневные лимиты тарифа: сервер отклоняет запрос, если любая категория исчерпана.
    last_text = str(safe_messages[-1].get("content") or "")
    needs: dict[str, int] = {"long" if len(last_text) > LONG_MESSAGE_CHARS else "short": 1}
    if data.get("deep"):
        needs["deep"] = 1
    if data.get("search"):
        needs["smart"] = 1
    if image_files:
        needs["photo"] = len(image_files)
    limit_error, eff_tier = check_daily_limits(user, needs)
    if limit_error:
        return limit_error

    if not ai_configured():
        # Локальный режим без ключа GigaChat.
        user_image_urls: list[str] = []
        for image_file in image_files:
            mime = (image_file.mimetype or "").lower()
            if mime not in USER_IMAGE_MIMES:
                return jsonify({"error": "Поддерживаются изображения JPG, PNG, TIFF и BMP."}), 415
            raw = image_file.read()
            if not raw or len(raw) > MAX_IMAGE_BYTES:
                return jsonify({"error": "Изображение пустое или превышает 6 МБ."}), 413
            user_image_urls.append(save_user_image_bytes(raw, mime))
        payload: dict[str, Any] = {"reply": demo_reply(safe_messages)}
        if user_image_urls:
            payload["user_image_urls"] = user_image_urls
            payload["user_image_url"] = user_image_urls[0]
        consume_daily(user, needs)
        payload["usage"] = usage_snapshot(user)
        return jsonify(payload)

    try:
        kwargs = giga_kwargs()
    except FileNotFoundError:
        app.logger.exception("Certificate file not found")
        return jsonify({"error": "Skuf AI не смог установить защищённое соединение. Попробуй позже."}), 503
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503

    system = build_system_prompt(data)
    deep = bool(data.get("deep"))
    use_search = bool(data.get("search"))
    search_results: list[dict[str, str]] = []
    if use_search:
        query = ""
        for item in reversed(safe_messages):
            if item.get("role") == "user" and item.get("content"):
                query = str(item["content"])
                break
        search_results = web_search(query)
        if search_results:
            blocks = []
            for number, result in enumerate(search_results, 1):
                blocks.append(f"[{number}] {result['title']}\n{result['url']}\n{result['snippet']}")
            system += ("\n\nСвежие результаты интернет-поиска (используй их как источник фактов, "
                       "не выдумывай, а в конце ответа перечисли использованные ссылки):\n"
                       + "\n\n".join(blocks))
        else:
            system += ("\n\nИнтернет-поиск сейчас не дал результатов. Если вопрос требует свежих "
                       "данных, честно скажи об этом.")
    # Приоритетная очередь генерации: Codex/Owner идут сразу, остальные ждут слот.
    slot_acquired = False
    if not is_priority_tier(eff_tier):
        slot_acquired = GENERATION_SLOTS.acquire(timeout=GENERATION_QUEUE_TIMEOUT)
        if not slot_acquired:
            return jsonify({"error": "Очередь генерации переполнена. Попробуй чуть позже — "
                                    "а с Codex ты проходишь без очереди.",
                            "code": "queue_full"}), 429
    try:
        with GigaChat(**kwargs) as client:
            # Query /models first. This avoids hard-coding an ID that this
            # particular account/scope cannot use (the source of HTTP 404).
            available = available_model_ids(client)
            if image_files:
                allowed_mimes = {"image/jpeg", "image/png", "image/tiff", "image/bmp"}
                file_ids: list[str] = []
                user_image_urls: list[str] = []
                from io import BytesIO
                from werkzeug.utils import secure_filename
                vision_requested = os.getenv("GIGACHAT_VISION_MODEL", "GigaChat-Pro").strip()
                vision_model = select_model(available, vision_requested, "vision")
                for image_file in image_files:
                    if image_file.mimetype not in allowed_mimes:
                        return jsonify({"error": "Поддерживаются изображения JPG, PNG, TIFF и BMP."}), 415
                    image_bytes = image_file.read()
                    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
                        return jsonify({"error": "Изображение пустое или превышает 6 МБ."}), 413
                    user_image_urls.append(save_user_image_bytes(image_bytes, image_file.mimetype))
                    image_stream = BytesIO(image_bytes)
                    image_stream.name = secure_filename(image_file.filename or "screenshot.png") or "screenshot.png"
                    uploaded = client.upload_file(image_stream, purpose="general")
                    file_id = getattr(uploaded, "id_", None) or getattr(uploaded, "id", None)
                    if isinstance(uploaded, dict):
                        file_id = uploaded.get("id_") or uploaded.get("id")
                    if not file_id:
                        raise RuntimeError("Skuf AI загрузил изображение, но не вернул ID файла.")
                    file_ids.append(str(file_id))
                safe_messages[-1]["attachments"] = list(safe_messages[-1].get("attachments", [])) + file_ids
                payload = {"model": vision_model,
                           "messages": [{"role": "system", "content": system}, *safe_messages],
                           "stream": False}
                result = client.chat(payload)
                answer = scrub_identity(extract_reply(result))
                if not answer.strip():
                    return jsonify({"error": "Skuf AI вернул пустой ответ на изображение."}), 502
                consume_daily(user, needs)
                return jsonify({"reply": answer.strip(), "file_ids": file_ids,
                                "file_id": file_ids[0], "model": vision_model,
                                "user_image_urls": user_image_urls,
                                "user_image_url": user_image_urls[0],
                                "usage": usage_snapshot(user)})

            if any(m.get("attachments") for m in safe_messages):
                # Перегенерация ответа на сообщение с картинкой: файл уже загружен,
                # но обычная текстовая модель не принимает вложения — берём vision.
                vision_requested = os.getenv("GIGACHAT_VISION_MODEL", "GigaChat-Pro").strip()
                text_model = select_model(available, vision_requested, "vision")
            else:
                text_requested = str(data.get("model", "")).strip() or os.getenv("GIGACHAT_MODEL", "GigaChat-2").strip()
                text_model = select_model(available, text_requested, "text")

            final_system = system
            thinking = ""
            if deep:
                # Первый проход — модель реально размышляет над задачей, второй — отвечает.
                try:
                    think_system = (
                        "Ты — SKUF AI 4.1 Flash, reasoning-модель компании Skuf. Не отвечай пользователю "
                        "сразу: это внутренний этап размышления. Разбери вопрос по шагам — определи, что "
                        "именно спрашивают, выдели ключевые факты и условия, проверь каждое утверждение "
                        "на логику и достоверность, рассмотри 2–3 варианта решения и выбери лучший, отметь "
                        "возможные ошибки и риски, наметь чёткую структуру финального ответа. Если данных "
                        "не хватает — укажи, чего именно. Пиши тезисно и по делу, без обращения к "
                        "пользователю и без готового ответа."
                    )
                    think_payload = {"model": text_model,
                                     "messages": [{"role": "system", "content": think_system}, *safe_messages],
                                     "stream": False}
                    thinking = scrub_identity(extract_reply(client.chat(think_payload))).strip()[:5000]
                except Exception:
                    app.logger.exception("Deep thinking pass failed")
                    thinking = ""
                if thinking:
                    final_system += ("\n\nТвой предварительный анализ (черновик для себя, не цитируй его дословно, "
                                     "а используй как опору для точного ответа):\n" + thinking)

            payload = {"model": text_model,
                       "messages": [{"role": "system", "content": final_system}, *safe_messages],
                       "stream": False}
            result = client.chat(payload)
            answer = scrub_identity(extract_reply(result))
            if not answer.strip():
                return jsonify({"error": "Skuf AI вернул пустой ответ."}), 502
            response: dict[str, Any] = {"reply": answer.strip(), "model": text_model}
            if thinking:
                response["thinking"] = thinking
            if search_results:
                response["sources"] = search_results
            consume_daily(user, needs)
            response["usage"] = usage_snapshot(user)
            return jsonify(response)
    except Exception as exc:
        return handle_giga_error(exc)
    finally:
        if slot_acquired:
            GENERATION_SLOTS.release()


def handle_giga_error(exc: Exception):
    message = str(exc)
    low = message.lower()
    if "401" in message or "unauthorized" in low:
        public_message = "Skuf AI временно недоступен. Попробуй позже."
    elif ("unexpected_eof" in low or "connecterror" in low or "connection" in low
          or "certificate_verify_failed" in low or "certificate" in low or "ssl" in low):
        public_message = ("Не удалось связаться со Skuf AI. Проверьте интернет и отключите VPN, "
                          "если он включён, затем попробуйте снова.")
    elif "404" in message or "no such model" in low:
        public_message = "Skuf AI не нашёл нужную модель. Попробуй ещё раз чуть позже."
    elif "403" in message:
        public_message = "Skuf AI запретил доступ к файлу или модели. Попробуй другой файл."
    elif "422" in message and "model does not support image" in low:
        public_message = "Skuf AI не смог обработать это изображение. Попробуй другой файл."
    elif "422" in message:
        public_message = "Skuf AI отклонил запрос. Попробуй переформулировать сообщение."
    elif "429" in message:
        public_message = "Слишком много запросов. Подожди немного и попробуй снова."
    else:
        public_message = "Не удалось связаться со Skuf AI. Попробуй ещё раз чуть позже."
    app.logger.exception("Skuf AI request failed")
    return jsonify({"error": public_message}), 502


@app.errorhandler(413)
def too_large(_error):
    return jsonify({"error": "Файл слишком большой — он удалён. Попробуй файл поменьше."}), 413


# ---------- Telegram-бот внутри web-сервиса Render ----------
# Именно это гарантирует, что бот и сайт живут на одной машине и в одной
# базе (/var/data/skuf.db): бот стартует в том же процессе, что и сайт.
# Отключить можно через RUN_BOT=0 (например, если бот запускается отдельно
# через start_all.sh).
def _start_embedded_bot() -> None:
    on_render = bool(os.getenv("RENDER") or os.getenv("RENDER_SERVICE_ID")
                     or os.getenv("RENDER_EXTERNAL_URL"))
    if not on_render:
        return
    if os.getenv("RUN_BOT", "1").strip().lower() in ("0", "false", "no", "off"):
        print("[bot] RUN_BOT=0 — встроенный бот не запускается.", flush=True)
        return
    token = (os.getenv("BOT_API_TOKEN", "").strip()
             or os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    if not token:
        print("[bot] Нет TELEGRAM_BOT_TOKEN — встроенный бот не запущен.", flush=True)
        return
    # Не даём нескольким gunicorn-воркерам запустить несколько ботов.
    try:
        import fcntl
        lock_file = open(DATA_DIR / "bot.lock", "w")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        globals()["_BOT_LOCK_FILE"] = lock_file
    except ImportError:
        pass
    except OSError:
        print("[bot] Бот уже запущен другим процессом.", flush=True)
        return

    def _run_bot() -> None:
        # Небольшая пауза, чтобы Flask успел подняться и отдать порт.
        time.sleep(3)
        try:
            import bot as telegram_bot
            telegram_bot.run()
        except Exception:
            app.logger.exception("Встроенный Telegram-бот остановился")

    threading.Thread(target=_run_bot, name="skuf-telegram-bot", daemon=True).start()
    print("[bot] Встроенный Telegram-бот запущен в процессе сайта.", flush=True)


_start_embedded_bot()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
