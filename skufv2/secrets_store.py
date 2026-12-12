"""Защищённое хранение секретов SKUF AI.

Ключи (GigaChat, Telegram-бот и другие) лежат не в .env открытым текстом,
а в зашифрованном файле data/secrets.enc. Мастер-ключ хранится ВНЕ папки
проекта: %LOCALAPPDATA%\\SkufAI\\master.key (Windows) или ~/.local/share/SkufAI.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR") or (
    Path(os.environ.get("TEMP", ".")) / "skuf-data" if os.getenv("RENDER")
    else BASE_DIR / "data"
))
DATA_DIR.mkdir(parents=True, exist_ok=True)

SECRETS_FILE = DATA_DIR / "secrets.enc"
LEGACY_KEY_FILE = DATA_DIR / ".skuf-data.key"


def _external_key_dir() -> Path:
    override = os.getenv("SKUF_KEY_DIR", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "SkufAI"


def master_key_path() -> Path:
    override = os.getenv("SKUF_KEY_FILE", "").strip()
    if override:
        return Path(override)
    return _external_key_dir() / "master.key"


def get_master_key() -> bytes:
    """Возвращает Fernet-ключ. При первом запуске переносит старый ключ наружу."""
    env_key = os.getenv("DATA_ENCRYPTION_KEY", "").strip()
    if env_key:
        return env_key.encode("ascii")

    key_path = master_key_path()
    if not key_path.exists():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        if LEGACY_KEY_FILE.exists():
            key_path.write_bytes(LEGACY_KEY_FILE.read_bytes().strip())
        else:
            key_path.write_bytes(Fernet.generate_key())
        try:
            key_path.chmod(0o600)
        except OSError:
            pass
    return key_path.read_bytes().strip()


def _cipher() -> Fernet:
    return Fernet(get_master_key())


def load_secrets() -> dict[str, str]:
    """Расшифровывает secrets.enc и подставляет значения в os.environ."""
    if not SECRETS_FILE.exists():
        return {}
    try:
        payload = _cipher().decrypt(SECRETS_FILE.read_bytes())
        values = json.loads(payload.decode("utf-8"))
    except (InvalidToken, ValueError, UnicodeError):
        print("[secrets] Не удалось расшифровать secrets.enc — проверьте мастер-ключ.")
        return {}
    if not isinstance(values, dict):
        return {}
    result: dict[str, str] = {}
    for key, value in values.items():
        text = str(value)
        result[str(key)] = text
        # .env и переменные окружения имеют приоритет над зашифрованным файлом.
        os.environ.setdefault(str(key), text)
    return result


def save_secrets(values: dict[str, Any]) -> None:
    """Добавляет/обновляет секреты и сохраняет их в зашифрованном виде."""
    current: dict[str, str] = {}
    if SECRETS_FILE.exists():
        try:
            current = json.loads(_cipher().decrypt(SECRETS_FILE.read_bytes()).decode("utf-8"))
        except (InvalidToken, ValueError, UnicodeError):
            current = {}
    for key, value in values.items():
        if value is None:
            current.pop(str(key), None)
        else:
            current[str(key)] = str(value)
    SECRETS_FILE.write_bytes(_cipher().encrypt(
        json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8")))
    try:
        SECRETS_FILE.chmod(0o600)
    except OSError:
        pass
    for key, value in current.items():
        os.environ[key] = value
