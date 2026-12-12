# -*- coding: utf-8 -*-
"""Полная очистка тестовых аккаунтов и привязок Telegram.

По умолчанию ничего не удаляет — только показывает список.
Запуск из папки SkufAI:

    python tools/clean_test_accounts.py
    python tools/clean_test_accounts.py --yes
    python tools/clean_test_accounts.py --yes --keep luna,lunar --reset-ip-bans

Владелец проекта (role=owner) не удаляется никогда.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import app  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Удалить тестовые аккаунты Skuf AI.")
    parser.add_argument("--yes", action="store_true", help="действительно удалить (без флага — только показать)")
    parser.add_argument("--keep", default="", help="логины через запятую, которые нужно сохранить")
    parser.add_argument("--reset-ip-bans", action="store_true", help="очистить весь чёрный список IP")
    args = parser.parse_args()

    keep = {name.strip().lower() for name in args.keep.split(",") if name.strip()}

    with app.db() as conn:
        rows = conn.execute(
            "SELECT username, username_enc, role, telegram_id, last_ip FROM users ORDER BY created_at"
        ).fetchall()

    targets = []
    protected = []
    for row in rows:
        name = app.decrypt_text(row["username_enc"])
        if row["role"] == "owner" or name.lower() in keep:
            protected.append(name)
        else:
            targets.append((row, name))

    print("Защищены:", ", ".join(protected) if protected else "—")
    if not targets:
        print("Нечего удалять.")
        return 0

    print("Будут удалены:")
    for row, name in targets:
        ip = row["last_ip"] or "—"
        tg = row["telegram_id"] or "—"
        print(f"  • {name}  (IP: {ip}, Telegram: {tg})")

    if not args.yes:
        print("\nЭто предварительный просмотр. Добавьте --yes, чтобы удалить.")
        return 0

    with app.db() as conn:
        conn.execute("PRAGMA secure_delete=ON")
        for row, name in targets:
            key = str(row["username"])
            telegram_id = int(row["telegram_id"] or 0)
            for table in ("sessions", "chats", "amnesty", "login_requests"):
                conn.execute(f"DELETE FROM {table} WHERE username=?", (key,))
            if telegram_id:
                conn.execute("DELETE FROM tg_link_codes WHERE telegram_id=?", (telegram_id,))
            conn.execute("DELETE FROM Banned_IPs WHERE username=?", (key,))
            conn.execute("DELETE FROM users WHERE username=?", (key,))
        if args.reset_ip_bans:
            conn.execute("DELETE FROM Banned_IPs")
        conn.execute("DELETE FROM register_guard")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    print(f"\nУдалено аккаунтов: {len(targets)}")
    print("Привязки Telegram очищены.")
    if args.reset_ip_bans:
        print("Чёрный список IP очищен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
