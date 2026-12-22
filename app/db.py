from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from types import TracebackType
from typing import Any, Iterable

DDL_REWRITES = (
    (re.compile(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", re.I), "SERIAL PRIMARY KEY"),
    (re.compile(r"\bAUTOINCREMENT\b", re.I), ""),
    (re.compile(r"INSERT\s+OR\s+IGNORE\s+INTO", re.I), "INSERT INTO"),
    (re.compile(r"\bREAL\b", re.I), "DOUBLE PRECISION"),
)


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "").strip()


def is_postgres(url: str | None = None) -> bool:
    url = database_url() if url is None else url
    return url.startswith(("postgres://", "postgresql://"))


class _PgCursor:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor
        self.lastrowid = None
        self.rowcount = cursor.rowcount
        if cursor.description is None:
            self._rows: list[Any] = []
        else:
            self._rows = cursor.fetchall()
        if self._rows and cursor.rowcount in (0, 1):
            first = self._rows[0]
            self.lastrowid = first["id"] if isinstance(first, dict) and "id" in first else None

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return self._rows


class PostgresConnection:
    """Minimal sqlite3-compatible surface so existing stores run unchanged."""

    def __init__(self, url: str) -> None:
        import psycopg
        from psycopg.rows import dict_row

        self._conn = psycopg.connect(url, row_factory=dict_row)

    def _table_has_id(self, table: str) -> bool:
        cache = getattr(self, "_id_columns", None)
        if cache is None:
            cache = {}
            self._id_columns = cache
        if table in cache:
            return cache[table]
        row = self._conn.execute(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_name=%s AND column_name='id'", (table,)).fetchone()
        cache[table] = bool(row)
        return cache[table]

    def _translate(self, sql: str) -> str:
        for pattern, replacement in DDL_REWRITES:
            sql = pattern.sub(replacement, sql)
        sql = sql.replace("?", "%s")
        if sql.lstrip().upper().startswith("INSERT") and "RETURNING" not in sql.upper():
            match = re.search(r"INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.I)
            if match and self._table_has_id(match.group(1)):
                sql = sql.rstrip().rstrip(";") + " RETURNING id"
        return sql

    def execute(self, sql: str, params: Iterable[Any] = ()) -> _PgCursor:
        cursor = self._conn.cursor()
        try:
            cursor.execute(self._translate(sql), tuple(params))
        except Exception:
            # A failed statement poisons the transaction; recover so the store stays usable.
            self._conn.rollback()
            raise
        return _PgCursor(cursor)

    def executescript(self, script: str) -> None:
        for statement in [s.strip() for s in script.split(";") if s.strip()]:
            self.execute(statement)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def __enter__(self) -> Any:
        return self

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc_value: BaseException | None,
                 traceback: TracebackType | None) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def close(self) -> None:
        self._conn.close()


def connect(path: str | Path) -> Any:
    url = database_url()
    if is_postgres(url):
        return PostgresConnection(url)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


class Migrations:
    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL)"
        )
        self.conn.commit()

    def applied(self) -> set[int]:
        rows = self.conn.execute("SELECT version FROM schema_migrations").fetchall()
        return {row["version"] for row in rows}

    def run(self, migrations: dict[int, str]) -> list[int]:
        done = self.applied()
        ran: list[int] = []
        for version in sorted(migrations):
            if version in done:
                continue
            for statement in [s.strip() for s in migrations[version].split(";") if s.strip()]:
                self.conn.execute(statement)
            self.conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(?, strftime('%s','now'))"
                if not is_postgres() else
                "INSERT INTO schema_migrations(version, applied_at) VALUES(?, EXTRACT(EPOCH FROM NOW())::int)",
                (version,),
            )
            self.conn.commit()
            ran.append(version)
        return ran


def ensure_column(conn: Any, table: str, column: str, ddl: str) -> bool:
    """Add a column when missing. Works on SQLite and Postgres without migrations."""
    if is_postgres():
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name=? AND column_name=?", (table, column)).fetchall()
    else:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        rows = [r for r in rows if r["name"] == column]
    if rows:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.commit()
    return True
