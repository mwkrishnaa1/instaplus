from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from threading import RLock
from unittest.mock import patch

from app.db import (
    DatabaseConfigurationError,
    DatabaseUnavailable,
    MigrationError,
    Migrations,
    PostgresConnection,
    _authorize_test_database,
    _postgres_pool,
    close_pool,
    connect,
    database_url,
    pool_cleanup_status,
)


class DatabaseConfigurationTests(unittest.TestCase):
    def tearDown(self) -> None:
        _authorize_test_database(None)

    def test_unittest_process_does_not_fall_back_to_database_url(self) -> None:
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://prod.invalid/prod"}):
            self.assertEqual(database_url(), "")
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "isolated.db"
                connection = connect(path)
                try:
                    self.assertTrue(path.exists())
                    self.assertEqual(
                        connection.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                finally:
                    connection.close()

    def test_non_postgres_database_url_is_not_a_sqlite_fallback(self) -> None:
        with self.assertRaises(DatabaseConfigurationError):
            _authorize_test_database("mysql://user:password@host/test_db")

    def test_production_requires_database_url_before_sqlite_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("app.db._is_test_process", return_value=False),
                patch.dict(os.environ, {"APP_ENV": "production"}, clear=True),
                self.assertRaisesRegex(DatabaseConfigurationError, "required in production"),
            ):
                connect(Path(tmp) / "must-not-exist.db")
            self.assertFalse((Path(tmp) / "must-not-exist.db").exists())

    def test_migrations_are_repeat_safe_and_checksum_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            connection = connect(Path(tmp) / "migrations.db")
            try:
                migration = Migrations(connection, "test_component")
                script = "CREATE TABLE migration_probe (id INTEGER PRIMARY KEY, value TEXT)"
                self.assertEqual(migration.run({1: script}), [1])
                self.assertEqual(migration.run({1: script}), [])
                with self.assertRaises(MigrationError):
                    migration.run({1: script + " "})
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM migration_probe").fetchone()[0],
                    0,
                )
            finally:
                connection.close()

    def test_production_migration_requires_approved_runner(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            connection = sqlite3.connect(Path(tmp) / "production.db")
            try:
                with (
                    patch("app.db._is_test_process", return_value=False),
                    patch.dict(os.environ, {"APP_ENV": "production"}, clear=True),
                    self.assertRaisesRegex(MigrationError, "ledger is missing"),
                ):
                    Migrations(connection, "test_component")
                self.assertIsNone(
                    connection.execute(
                        "SELECT name FROM sqlite_master WHERE name='db_migrations'"
                    ).fetchone()
                )
            finally:
                connection.close()

    def test_migration_versions_must_be_contiguous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            connection = connect(Path(tmp) / "migrations.db")
            try:
                migration = Migrations(connection, "test_component")
                with self.assertRaises(MigrationError):
                    migration.run({
                        1: "CREATE TABLE probe_one (id INTEGER)",
                        3: "CREATE TABLE probe_three (id INTEGER)",
                    })
            finally:
                connection.close()

    def test_failed_migration_rolls_back_and_is_not_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            connection = connect(Path(tmp) / "migrations.db")
            try:
                migration = Migrations(connection, "test_component")
                script = "CREATE TABLE probe_rollback (id INTEGER); INSERT INTO missing_table VALUES (1)"
                with self.assertRaises(MigrationError):
                    migration.run({1: script})
                self.assertIsNone(
                    connection.execute(
                        "SELECT name FROM sqlite_master WHERE name='probe_rollback'"
                    ).fetchone()
                )
                self.assertEqual(migration.applied(), set())
            finally:
                connection.close()

    def test_postgres_pool_is_bounded_and_connection_errors_are_sanitized(self) -> None:
        class FakePool:
            def __init__(self, **options):
                self.options = options

            def getconn(self):
                raise RuntimeError("postgresql://private-marker@db.example/prod")

            def close(self):
                return None

        pool_module = types.ModuleType("psycopg_pool")
        pool_module.ConnectionPool = FakePool
        psycopg_module = types.ModuleType("psycopg")
        psycopg_module.__path__ = []
        rows_module = types.ModuleType("psycopg.rows")
        rows_module.dict_row = object()
        psycopg_module.rows = rows_module
        with patch.dict(sys.modules, {
            "psycopg": psycopg_module,
            "psycopg.rows": rows_module,
            "psycopg_pool": pool_module,
        }), patch.dict(os.environ, {"DB_POOL_MAX_SIZE": "12"}):
            close_pool()
            pool = _postgres_pool("postgresql://private-marker@db.example/test_db")
            self.assertEqual(pool.options["max_size"], 12)
            with self.assertRaises(DatabaseUnavailable) as error:
                PostgresConnection("postgresql://private-marker@db.example/test_db")
            self.assertNotIn("private-marker", str(error.exception))
            with patch.dict(os.environ, {"DB_POOL_MAX_SIZE": "11"}):
                close_pool()
                with self.assertRaisesRegex(DatabaseConfigurationError, "between 12 and 100"):
                    _postgres_pool("postgresql://private-marker@db.example/test_db")
            close_pool()

    def test_postgres_pool_constructor_failure_is_sanitized_and_close_is_repeatable(self) -> None:
        pool_module = types.ModuleType("psycopg_pool")

        class FailingPool:
            def __init__(self, **options):
                raise RuntimeError(
                    "postgresql://private-marker@db.example/prod"
                )

        pool_module.ConnectionPool = FailingPool
        psycopg_module = types.ModuleType("psycopg")
        psycopg_module.__path__ = []
        rows_module = types.ModuleType("psycopg.rows")
        rows_module.dict_row = object()
        psycopg_module.rows = rows_module
        with patch.dict(sys.modules, {
            "psycopg": psycopg_module,
            "psycopg.rows": rows_module,
            "psycopg_pool": pool_module,
        }):
            close_pool()
            with self.assertRaises(DatabaseUnavailable) as error:
                _postgres_pool("postgresql://private-marker@db.example/test_db")
            self.assertNotIn("private-marker", str(error.exception))
            close_pool()
            close_pool()

    def test_postgres_pool_replacement_failure_is_sanitized(self) -> None:
        class FailingOldPool:
            def close(self):
                raise RuntimeError(
                    "postgresql://replacement-user:password@private-db.example/prod"
                )

        from app import db as db_module

        close_pool()
        db_module._PG_POOL = FailingOldPool()
        db_module._PG_POOL_URL = (
            "postgresql://old-user:password@old-db.example/prod"
        )
        with self.assertRaises(DatabaseUnavailable) as error:
            _postgres_pool(
                "postgresql://new-user:password@new-db.example/test_db"
            )
        message = str(error.exception)
        self.assertNotIn("password", message)
        self.assertNotIn("postgresql://", message)
        self.assertNotIn("private-db", message)
        close_pool()
        db_module._PG_PENDING_POOLS[:] = []

    def test_failed_pool_return_fallback_close_is_attempted(self) -> None:
        class CloseableConnection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class FailingPoolReturn:
            def putconn(self, conn):
                raise RuntimeError(
                    "postgresql://return-user:password@private-db.example/prod"
                )

        connection = PostgresConnection.__new__(PostgresConnection)
        connection._operation_lock = RLock()
        closeable = CloseableConnection()
        connection._conn = closeable
        connection._pool = FailingPoolReturn()

        connection.close()

        self.assertTrue(connection._conn is None)
        self.assertTrue(closeable.closed)
        close_pool()

    def test_postgres_pool_shutdown_and_connection_close_failures_are_silent(self) -> None:
        class FailingConnection:
            def close(self):
                raise RuntimeError(
                    "postgresql://close-user:password@private-db.example/prod"
                )

        class FailingClosePool:
            def close(self):
                raise RuntimeError(
                    "postgresql://shutdown-user:password@private-db.example/prod"
                )

        from app import db as db_module

        close_pool()
        db_module._PG_POOL = FailingClosePool()
        db_module._PG_POOL_URL = (
            "postgresql://shutdown-user:password@private-db.example/prod"
        )
        close_pool()
        close_pool()

        connection = PostgresConnection.__new__(PostgresConnection)
        connection._operation_lock = RLock()
        connection._conn = FailingConnection()

        class FailingPoolReturn:
            def putconn(self, conn):
                raise RuntimeError(
                    "postgresql://return-user:password@private-db.example/prod"
                )

        connection._pool = FailingPoolReturn()
        connection.close()
        self.assertIsNone(connection._conn)
        self.assertGreaterEqual(pool_cleanup_status()["pending_connections"], 1)
        from app import db as db_module

        db_module._PG_PENDING_CONNECTIONS[:] = []
        db_module._PG_PENDING_POOLS[:] = []


if __name__ == "__main__":
    unittest.main()
