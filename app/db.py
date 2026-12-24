from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from types import TracebackType
from typing import Any

DDL_REWRITES = (
    (re.compile(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", re.IGNORECASE), "SERIAL PRIMARY KEY"),
    (re.compile(r"\bAUTOINCREMENT\b", re.IGNORECASE), ""),
    (re.compile(r"\bREAL\b", re.IGNORECASE), "DOUBLE PRECISION"),
)

_AUTHORIZED_TEST_DATABASE_URL: str | None = None
_PG_POOL: Any = None
_PG_POOL_URL: str | None = None
_PG_POOL_LOCK = RLock()
_PG_PENDING_POOLS: list[Any] = []
_PG_PENDING_CONNECTIONS: list[Any] = []


class DatabaseConfigurationError(RuntimeError):
    pass


class MigrationError(RuntimeError):
    pass


class DatabaseUnavailable(RuntimeError):
    pass


def integrity_error_types() -> tuple[type[BaseException], ...]:
    try:
        import psycopg
    except ImportError:
        return (sqlite3.IntegrityError,)
    return (sqlite3.IntegrityError, psycopg.IntegrityError)


def is_integrity_error(error: BaseException) -> bool:
    return isinstance(error, integrity_error_types())


@contextmanager
def atomic(conn: Any, *, immediate: bool = False):
    """Commit a group of store operations together, rolling all of them back on error."""
    lock = getattr(conn, "_operation_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        if isinstance(conn, sqlite3.Connection):
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        elif immediate:
            conn.execute("BEGIN")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        if lock is not None:
            lock.release()


def _postgres_pool(url: str) -> Any:
    global _PG_POOL, _PG_POOL_URL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None and _PG_POOL_URL == url:
            return _PG_POOL
        if _PG_POOL is not None:
            old_pool = _PG_POOL
            _PG_POOL = None
            _PG_POOL_URL = None
            try:
                old_pool.close()
            except Exception:  # noqa: BLE001 - never expose pool/backend details
                _PG_PENDING_POOLS.append(old_pool)
                raise DatabaseUnavailable("PostgreSQL pool replacement failed.") from None
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except Exception:  # noqa: BLE001 - never expose backend/installation details
            raise DatabaseUnavailable("PostgreSQL pool initialization failed.") from None

        try:
            max_size = int(os.environ.get("DB_POOL_MAX_SIZE", "20"))
        except ValueError as exc:
            raise DatabaseConfigurationError("DB_POOL_MAX_SIZE must be an integer.") from exc
        if not 12 <= max_size <= 100:
            raise DatabaseConfigurationError("DB_POOL_MAX_SIZE must be between 12 and 100.")
        try:
            _PG_POOL = ConnectionPool(
                conninfo=url,
                min_size=1,
                max_size=max_size,
                timeout=5,
                kwargs={"row_factory": dict_row, "connect_timeout": 5},
                open=True,
            )
        except Exception as exc:  # noqa: BLE001 - never expose pool/backend details
            raise DatabaseUnavailable(
                f"PostgreSQL pool unavailable ({type(exc).__name__})."
            ) from None
        _PG_POOL_URL = url
        return _PG_POOL


def close_pool() -> dict[str, int]:
    global _PG_POOL, _PG_POOL_URL
    with _PG_POOL_LOCK:
        pool, _PG_POOL = _PG_POOL, None
        _PG_POOL_URL = None
        if pool is not None:
            try:
                pool.close()
            except Exception:  # noqa: BLE001 - shutdown must not expose backend details
                _PG_PENDING_POOLS.append(pool)
        _retry_pending_pools_locked()
        _retry_pending_connections_locked()
    return pool_cleanup_status()


def _retry_pending_pools_locked() -> None:
    remaining: list[Any] = []
    for pool in _PG_PENDING_POOLS:
        try:
            pool.close()
        except Exception:  # noqa: BLE001 - shutdown must not expose backend details
            remaining.append(pool)
    _PG_PENDING_POOLS[:] = remaining


def _retry_pending_connections_locked() -> None:
    remaining: list[Any] = []
    for connection in _PG_PENDING_CONNECTIONS:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 - close failure must remain redacted
            remaining.append(connection)
    _PG_PENDING_CONNECTIONS[:] = remaining


def pool_cleanup_status() -> dict[str, int]:
    return {
        "pending_pools": len(_PG_PENDING_POOLS),
        "pending_connections": len(_PG_PENDING_CONNECTIONS),
    }


def _is_test_process() -> bool:
    return "unittest" in sys.modules or "pytest" in sys.modules


def _authorize_test_database(url: str | None) -> None:
    """Allow the PostgreSQL integration fixture to opt in after target validation."""
    global _AUTHORIZED_TEST_DATABASE_URL
    if not _is_test_process():
        raise DatabaseConfigurationError("Test database authorization is unavailable.")
    if url is not None:
        if not is_postgres(url):
            raise DatabaseConfigurationError(
                "PostgreSQL test authorization requires a PostgreSQL URL."
            )
        try:
            from tests.postgres_safety import (
                PostgresTestSafetyError,
                validate_postgres_test_target,
            )

            validated = validate_postgres_test_target()
            if url != validated:
                raise PostgresTestSafetyError(
                    "PostgreSQL test authorization target does not match TEST_DATABASE_URL."
                )
            url = validated
        except ImportError:
            raise DatabaseConfigurationError(
                "PostgreSQL test target validation is unavailable."
            ) from None
    _AUTHORIZED_TEST_DATABASE_URL = url


def _is_production_environment() -> bool:
    environment = (
        os.environ.get("APP_ENV", "") or os.environ.get("ENVIRONMENT", "")
    ).strip().lower()
    render_marker = os.environ.get("RENDER", "").strip().lower()
    return (
        environment in {"prod", "production"}
        or bool(os.environ.get("RENDER_SERVICE_ID", "").strip())
        or render_marker in {"1", "true", "yes"}
    )


def database_url() -> str:
    if _is_test_process():
        return _AUTHORIZED_TEST_DATABASE_URL or ""
    return os.environ.get("DATABASE_URL", "").strip()


def is_postgres(url: str | None = None) -> bool:
    url = database_url() if url is None else url
    return url.lower().startswith(("postgres://", "postgresql://"))


class _PgCursor:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor
        self.lastrowid = None
        self.rowcount = cursor.rowcount
        if cursor.description is None:
            self._rows: list[Any] = []
        else:
            self._rows = cursor.fetchall()
        if self._rows:
            first = self._rows[0]
            self.lastrowid = first["id"] if isinstance(first, dict) and "id" in first else None
        cursor.close()

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return self._rows


class PostgresConnection:
    """Minimal sqlite3-compatible surface so existing stores run unchanged."""

    def __init__(self, url: str) -> None:
        self._operation_lock = RLock()
        self._pool = _postgres_pool(url)
        try:
            self._conn = self._pool.getconn()
        except Exception as exc:  # noqa: BLE001 - driver errors may contain connection details
            raise DatabaseUnavailable(
                f"PostgreSQL connection unavailable ({type(exc).__name__})."
            ) from None

    def _table_has_id(self, table: str) -> bool:
        cache = getattr(self, "_id_columns", None)
        if cache is None:
            cache = {}
            self._id_columns = cache
        if table in cache:
            return cache[table]
        row = self._conn.execute(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_schema=current_schema() AND table_name=%s"
            " AND column_name='id'", (table,)).fetchone()
        cache[table] = bool(row)
        return cache[table]

    def _translate(self, sql: str) -> str:
        for pattern, replacement in DDL_REWRITES:
            sql = pattern.sub(replacement, sql)
        sql = sql.replace("?", "%s")
        if sql.lstrip().upper().startswith("INSERT") and "RETURNING" not in sql.upper():
            match = re.search(r"INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.IGNORECASE)
            if match and self._table_has_id(match.group(1)):
                sql = sql.rstrip().rstrip(";") + " RETURNING id"
        return sql

    def execute(self, sql: str, params: Iterable[Any] = ()) -> _PgCursor:
        with self._operation_lock:
            cursor = self._conn.cursor()
            try:
                cursor.execute(self._translate(sql), tuple(params))
            except Exception:
                self._conn.rollback()
                raise
            return _PgCursor(cursor)

    def executescript(self, script: str) -> None:
        for statement in [s.strip() for s in script.split(";") if s.strip()]:
            self.execute(statement)

    def commit(self) -> None:
        with self._operation_lock:
            self._conn.commit()

    def rollback(self) -> None:
        with self._operation_lock:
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
        with self._operation_lock:
            if self._conn is not None:
                conn = self._conn
                self._conn = None
                try:
                    self._pool.putconn(conn)
                except Exception:  # noqa: BLE001 - never expose pool/backend details
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001 - track if close also fails
                        _PG_PENDING_CONNECTIONS.append(conn)


def connect(path: str | Path) -> Any:
    url = database_url()
    if url:
        if is_postgres(url):
            return PostgresConnection(url)
        raise DatabaseConfigurationError(
            "DATABASE_URL must use the PostgreSQL protocol; refusing SQLite fallback."
        )
    if _is_production_environment() and not _is_test_process():
        raise DatabaseConfigurationError(
            "DATABASE_URL is required in production; SQLite fallback is disabled."
        )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, check_same_thread=False, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


class Migrations:
    def __init__(self, conn: Any, component: str, *, allow_production: bool = False) -> None:
        self.conn = conn
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", component):
            raise ValueError("invalid migration component")
        self.component = component
        self._production_apply_allowed = allow_production
        if _is_production_environment() and not allow_production and not _is_test_process():
            if is_postgres():
                row = self.conn.execute(
                    "SELECT to_regclass('db_migrations') AS name"
                ).fetchone()
                exists = bool(row and row["name"])
            else:
                exists = self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='db_migrations'"
                ).fetchone() is not None
            if not exists:
                raise MigrationError(
                    "production migration ledger is missing; run the approved migration command"
                )
        else:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS db_migrations ("
                "component TEXT NOT NULL, version INTEGER NOT NULL, checksum TEXT NOT NULL,"
                " applied_at INTEGER NOT NULL, PRIMARY KEY(component, version))"
            )
            self.conn.commit()

    def applied(self) -> set[int]:
        rows = self.conn.execute(
            "SELECT version FROM db_migrations WHERE component=?", (self.component,)
        ).fetchall()
        return {row["version"] for row in rows}

    def run(
        self,
        migrations: dict[int, str | tuple[str, Callable[[Any], None]]],
    ) -> list[int]:
        ran: list[int] = []
        versions = sorted(migrations)
        if not versions or versions != list(range(1, versions[-1] + 1)):
            raise MigrationError(
                f"migration versions must be contiguous and start at 1 for {self.component}"
            )
        applied_rows = self.conn.execute(
            "SELECT version, checksum FROM db_migrations WHERE component=?",
            (self.component,),
        ).fetchall()
        applied_versions = {int(row["version"]) for row in applied_rows}
        missing_versions = set(versions) - applied_versions
        unexpected_versions = applied_versions - set(versions)
        if unexpected_versions:
            raise MigrationError(
                f"incomplete or incompatible migration ledger for {self.component}"
            )
        if applied_versions and missing_versions.intersection(
            set(range(1, max(applied_versions) + 1))
        ):
            raise MigrationError(
                f"incomplete migration ledger for {self.component}"
            )
        production = _is_production_environment() and not _is_test_process()
        if production and not self._production_apply_allowed:
            for version, migration in migrations.items():
                signature = migration if isinstance(migration, str) else migration[0]
                checksum = hashlib.sha256(signature.encode("utf-8")).hexdigest()
                row = self.conn.execute(
                    "SELECT checksum FROM db_migrations WHERE component=? AND version=?",
                    (self.component, version),
                ).fetchone()
                if row is None or row["checksum"] != checksum:
                    raise MigrationError(
                        f"production migration pending for {self.component}:{version}"
                    )
            return ran
        if is_postgres():
            self.conn.execute("SELECT pg_advisory_lock(738492, 1)")
            self.conn.commit()
        try:
            for version in sorted(migrations):
                if version < 1:
                    raise ValueError("migration versions must be positive")
                migration = migrations[version]
                signature = migration if isinstance(migration, str) else migration[0]
                checksum = hashlib.sha256(signature.encode("utf-8")).hexdigest()
                row = self.conn.execute(
                    "SELECT checksum FROM db_migrations WHERE component=? AND version=?",
                    (self.component, version),
                ).fetchone()
                if row is not None:
                    if row["checksum"] != checksum:
                        raise MigrationError(
                            f"migration checksum changed for {self.component}:{version}"
                        )
                    continue
                try:
                    with atomic(self.conn, immediate=True):
                        if isinstance(migration, str):
                            for statement in [
                                s.strip() for s in migration.split(";") if s.strip()
                            ]:
                                self.conn.execute(statement)
                        else:
                            migration[1](self.conn)
                        self.conn.execute(
                            "INSERT INTO db_migrations(component, version, checksum, applied_at)"
                            " VALUES(?,?,?,?)",
                            (self.component, version, checksum, int(time.time())),
                        )
                except Exception:  # noqa: BLE001 - sanitize migration failure details
                    raise MigrationError(
                        f"migration failed for {self.component}:{version}"
                    ) from None
                ran.append(version)
        finally:
            if is_postgres():
                self.conn.execute("SELECT pg_advisory_unlock(738492, 1)")
                self.conn.commit()
        return ran


def ensure_column(conn: Any, table: str, column: str, ddl: str, *, commit: bool = True) -> bool:
    """Add a column when missing. Works on SQLite and Postgres without migrations."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table) \
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", column):
        raise ValueError("invalid database identifier")
    if is_postgres():
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema=current_schema() AND table_name=? AND column_name=?",
            (table, column)).fetchall()
    else:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        rows = [r for r in rows if r["name"] == column]
    if rows:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    if commit:
        conn.commit()
    return True
