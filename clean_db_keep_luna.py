"""
Очистка базы SkufAI: остаётся только аккаунт luna с правами Owner.

Что делает:
  1. Делает резервную копию data/skuf.db -> data/skuf_backup_<дата-время>.db
  2. Удаляет ВСЕХ пользователей, кроме luna
  3. Удаляет связанные данные всех аккаунтов: сессии, чаты, заявки на
     амнистию/восстановление, коды привязки Telegram
  4. Привязку Telegram у самой luna сбрасывает, роль выставляет в owner
     (пароль и тариф luna НЕ трогает)

ВАЖНО: перед запуском останови сервер (serve_skuf.py), иначе он может
держать файл базы / пересоздать сессии.

Запуск:
    python clean_db_keep_luna.py

SQL-эквивалент (username в таблице — это ключ-хеш, его значение — из
username_key('luna'); в этом скрипте он вычисляется автоматически):
    DELETE FROM sessions;
    DELETE FROM chats;
    DELETE FROM amnesty;
    DELETE FROM login_requests;
    DELETE FROM telegram_resets;
    DELETE FROM tg_link_codes;
    UPDATE users SET role='owner', telegram_id=0,
           telegram_username='', telegram_reset_required=0
     WHERE username = '<ключ luna>';
    DELETE FROM users WHERE username <> '<ключ luna>';
"""

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "skuf.db"
KEEP_NAME = "luna"

sys.path.insert(0, str(ROOT))
import app as A  # noqa: E402  (username_key, decrypt_text)


def find_keep_key(conn: sqlite3.Connection) -> str:
    """Ключ аккаунта luna: сначала по username_key, затем — перебор с расшифровкой."""
    key = A.username_key(KEEP_NAME)
    row = conn.execute("SELECT username FROM users WHERE username=?", (key,)).fetchone()
    if row:
        return row[0]
    for username, enc in conn.execute("SELECT username, username_enc FROM users"):
        if A.decrypt_text(enc or "") == KEEP_NAME:
            return username
    raise SystemExit(f"Аккаунт {KEEP_NAME!r} не найден в базе — очистка отменена, ничего не удалено.")


def main() -> None:
    if not DB_PATH.exists():
        raise SystemExit(f"Не найден файл базы: {DB_PATH}")

    backup = DB_PATH.with_name(f"skuf_backup_{datetime.now():%Y%m%d-%H%M%S}.db")
    shutil.copy2(DB_PATH, backup)
    print(f"Резервная копия: {backup}")

    with A.db() as conn:
        keep_key = find_keep_key(conn)
        names_before = [
            A.decrypt_text(r[1] or "")
            for r in conn.execute("SELECT username, username_enc FROM users")
        ]
        print("Пользователи до очистки:", ", ".join(names_before) or "(нет)")

        # Связанные данные — у всех аккаунтов (чистый лист).
        for table in ("sessions", "chats", "amnesty", "login_requests",
                      "telegram_resets", "tg_link_codes", "usage_daily"):
            cur = conn.execute(f'DELETE FROM "{table}"')
            print(f"  {table}: удалено строк — {cur.rowcount}")

        # Сама luna: права Owner, привязка Telegram сброшена; пароль/тариф не трогаем.
        conn.execute(
            "UPDATE users SET role='owner', telegram_id=0, "
            "telegram_username='', telegram_reset_required=0 WHERE username=?",
            (keep_key,),
        )

        # Все остальные пользователи.
        cur = conn.execute("DELETE FROM users WHERE username<>?", (keep_key,))
        print(f"  users (все, кроме {KEEP_NAME}): удалено — {cur.rowcount}")

        conn.commit()

        rows = conn.execute(
            "SELECT username_enc, role, tier FROM users"
        ).fetchall()
        print("Пользователи после очистки:",
              [(A.decrypt_text(r[0] or ""), r[1], r[2]) for r in rows])

    # Сжимаем файл после удалений.
    conn = sqlite3.connect(DB_PATH)
    conn.execute("VACUUM")
    conn.close()
    print("Готово. Запусти сервер снова: python serve_skuf.py (старт — как обычно).")


if __name__ == "__main__":
    main()
