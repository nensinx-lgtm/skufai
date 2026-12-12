"""Слой доступа к базе данных SKUF AI.

Один и тот же код работает с двумя СУБД:

* **PostgreSQL** — если задана переменная окружения ``DATABASE_URL``
  (на Render это Internal Database URL). База постоянная: аккаунты, чаты
  и коды не стираются при деплое и перезапуске.
* **SQLite** — если ``DATABASE_URL`` не задана. Локальная разработка,
  файл ``data/skuf.db``.

Запросы в проекте написаны в стиле SQLite (плейсхолдеры ``?`` и типы
``INTEGER``/``REAL`` в DDL). Слой сам переводит их в синтаксис PostgreSQL
(``%s``, ``BIGINT``/``DOUBLE PRECISION``), поэтому остальной код менять
не нужно.

Пример::

    from skufdb import connect

    with connect(DB_PATH) as conn:
        row = conn.execute("SELECT role FROM users WHERE username=?", (key,)).fetchone()
        print(row["role"])
"""
from __future__ import annotations

import os
import re
import sqlite3 as _sqlite3
from urllib.parse import urlsplit

try:  # psycopg2 есть на хостинге; локально может быть не установлен
    import psycopg2
    import psycopg2.extras
except ImportError:  # pragma: no cover - локальный режим без PostgreSQL
    psycopg2 = None

# Ловим ошибки обеих СУБД: код приложения не должен зависеть от выбранной.
IntegrityError = (psycopg2.IntegrityError, _sqlite3.IntegrityError) if psycopg2 \
    else _sqlite3.IntegrityError
OperationalError = (psycopg2.OperationalError, _sqlite3.OperationalError) if psycopg2 \
    else _sqlite3.OperationalError
DatabaseError = (psycopg2.DatabaseError, _sqlite3.DatabaseError) if psycopg2 \
    else _sqlite3.DatabaseError

_DDL_RE = re.compile(r"^\s*(CREATE|ALTER)\s+TABLE", re.IGNORECASE)
_AUTOINC_RE = re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.IGNORECASE)
_ALTER_ADD_RE = re.compile(r"(\bALTER\s+TABLE\s+\S+\s+ADD\s+COLUMN)(?!\s+IF\s+NOT\s+EXISTS)",
                          re.IGNORECASE)
_LAST_ID_RE = re.compile(r"SELECT\s+last_insert_rowid\s*\(\s*\)", re.IGNORECASE)


def database_url() -> str:
    """Строка подключения из окружения (пустая строка = локальный SQLite)."""
    return os.getenv("DATABASE_URL", "").strip()


def is_postgres() -> bool:
    url = database_url()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def _dsn() -> str:
    url = database_url()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    # Render: internal-подключение работает и без SSL, внешнее требует SSL.
    # prefer = сначала пробуем SSL, иначе обычное соединение.
    if "sslmode=" not in url:
        url += ("&" if "?" in url else "?") + "sslmode=prefer"
    return url


def describe(path: object = "") -> str:
    """Короткое описание цели подключения для логов (без пароля)."""
    if is_postgres():
        try:
            parts = urlsplit(_dsn())
            host = parts.hostname or "?"
            port = parts.port or 5432
            base = (parts.path or "").lstrip("/")
            return f"PostgreSQL {host}:{port}/{base}"
        except ValueError:
            return "PostgreSQL"
    return f"SQLite {path}"


class Row:
    """Строка результата: доступна и по имени колонки, и по индексу.

    Повторяет поведение ``sqlite3.Row`` (``row["role"]``, ``row[0]``,
    ``dict(row)``, распаковка ``for a, b in ...``).
    """

    __slots__ = ("_columns", "_values", "_index")

    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._values = tuple(values)
        self._index = {name: i for i, name in enumerate(self._columns)}

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._values[self._index[key]]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, key) -> bool:
        return key in self._index

    def keys(self):
        return list(self._columns)

    def values(self):
        return list(self._values)

    def items(self):
        return list(zip(self._columns, self._values))

    def get(self, key, default=None):
        try:
            return self[key]
        except (KeyError, IndexError, TypeError):
            return default

    def __repr__(self) -> str:
        return f"Row({dict(self.items())!r})"


class _EmptyCursor:
    """Заглушка для операторов, которых нет в PostgreSQL (PRAGMA)."""

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def __iter__(self):
        return iter(())

    def close(self) -> None:
        pass


class _Cursor:
    def __init__(self, cursor, postgres: bool):
        self._cursor = cursor
        self._postgres = postgres

    def _convert(self, row):
        if row is None:
            return None
        if self._postgres:
            return Row(row.keys(), row.values())
        return row

    def fetchone(self):
        return self._convert(self._cursor.fetchone())

    def fetchall(self):
        return [self._convert(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield self._convert(row)

    def close(self) -> None:
        self._cursor.close()


class Connection:
    """Соединение с БД, совместимое с ``sqlite3.Connection``."""

    def __init__(self, raw, postgres: bool):
        self._raw = raw
        self._postgres = postgres

    # sqlite3.Connection.row_factory — притворяемся, что он есть.
    @property
    def row_factory(self):
        return None

    @row_factory.setter
    def row_factory(self, _value):
        pass

    def execute(self, sql: str, params=()):
        if self._postgres:
            sql = _to_postgres(sql)
            if sql is None:  # PRAGMA — в PostgreSQL такого нет
                return _EmptyCursor()
        cursor = self._raw.cursor()
        args = () if params is None else params
        cursor.execute(sql, args)
        return _Cursor(cursor, self._postgres)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._raw.commit()
            else:
                self._raw.rollback()
        finally:
            self._raw.close()
        return False


def connect(path=None, timeout: int = 15, **_kwargs) -> Connection:
    """Открывает соединение: PostgreSQL при DATABASE_URL, иначе SQLite."""
    if is_postgres():
        if psycopg2 is None:
            raise RuntimeError(
                "Задана DATABASE_URL, но пакет psycopg2 не установлен. "
                "Выполните: pip install psycopg2-binary"
            )
        raw = psycopg2.connect(
            _dsn(),
            connect_timeout=15,
            cursor_factory=psycopg2.extras.RealDictCursor,
        )
        raw.autocommit = False
        return Connection(raw, True)
    raw = _sqlite3.connect(path, timeout=timeout)
    raw.row_factory = _sqlite3.Row
    return Connection(raw, False)


def _placeholders(sql: str) -> str:
    """Заменяет ``?`` на ``%s``, не трогая строковые литералы."""
    out: list[str] = []
    quote = ""
    for char in sql:
        if quote:
            out.append(char)
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            out.append(char)
        elif char == "?":
            out.append("%s")
        else:
            out.append(char)
    return "".join(out)


def _to_postgres(sql: str) -> str | None:
    """Переводит запрос из диалекта SQLite в диалект PostgreSQL."""
    stripped = sql.lstrip()
    if stripped.upper().startswith("PRAGMA"):
        return None
    if _DDL_RE.match(sql):
        sql = _AUTOINC_RE.sub("BIGSERIAL PRIMARY KEY", sql)
        # INTEGER в PostgreSQL 32-битный, а Telegram ID уже больше 2^31.
        sql = re.sub(r"\bINTEGER\b", "BIGINT", sql, flags=re.IGNORECASE)
        sql = re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql, flags=re.IGNORECASE)
        # ADD COLUMN IF NOT EXISTS: повторный запуск init_db не ломает транзакцию.
        sql = _ALTER_ADD_RE.sub(r"\1 IF NOT EXISTS", sql)
    sql = _LAST_ID_RE.sub("SELECT lastval()", sql)
    if re.search(r"\bINSERT\s+OR\s+IGNORE\b", sql, re.IGNORECASE):
        sql = re.sub(r"\bINSERT\s+OR\s+IGNORE\b", "INSERT", sql, flags=re.IGNORECASE)
        if "ON CONFLICT" not in sql.upper():
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return _placeholders(sql)
