from __future__ import annotations

import builtins
import os
import unittest
from unittest.mock import patch

from tests.postgres_safety import (
    CONFIRMATION_ENV,
    REMOTE_HOST_ENV,
    PostgresTestSafetyError,
    validate_postgres_test_target,
)


class PostgresTestSafetyTests(unittest.TestCase):
    def assert_rejected_without_secrets(self, environ):
        url = environ.get("TEST_DATABASE_URL", "")
        with self.assertRaises(PostgresTestSafetyError) as error:
            validate_postgres_test_target(environ)
        message = str(error.exception)
        self.assertNotIn("secret-marker", message)
        if url:
            self.assertNotIn(url, message)

    def test_missing_test_url_does_not_fall_back_to_database_url(self):
        self.assert_rejected_without_secrets({
            "DATABASE_URL": "postgresql://user:secret-marker@prod-db.example/production",
            CONFIRMATION_ENV: "1",
        })

    def test_confirmation_is_required(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@test-db.example/ok_test",
        })

    def test_production_like_host_is_rejected(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@prod-db.example/ok_test",
            CONFIRMATION_ENV: "1",
        })

    def test_production_like_database_is_rejected(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@test-db.example/instastorygo",
            CONFIRMATION_ENV: "1",
        })

    def test_unmarked_remote_target_is_rejected(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@db.example/ok",
            CONFIRMATION_ENV: "1",
        })

    def test_remote_target_requires_exact_host_approval(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@test-db.example/ok_test",
            CONFIRMATION_ENV: "1",
        })
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@test-db.example/ok_test",
            CONFIRMATION_ENV: "1",
            REMOTE_HOST_ENV: "other-test-db.example",
        })

    def test_remote_target_with_exact_host_approval_is_allowed(self):
        url = "postgresql://user:secret-marker@test-db.example/ok_test"
        self.assertEqual(
            validate_postgres_test_target({
                "TEST_DATABASE_URL": url,
                CONFIRMATION_ENV: "1",
                REMOTE_HOST_ENV: "test-db.example",
            }),
            url,
        )

    def test_connection_target_query_overrides_are_rejected(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": (
                "postgresql://user:secret-marker@test-db.example/ok_test"
                "?host=prod-db.example"
            ),
            CONFIRMATION_ENV: "1",
            REMOTE_HOST_ENV: "test-db.example",
        })

    def test_malformed_database_url_is_rejected_without_secrets(self):
        self.assert_rejected_without_secrets({
            "TEST_DATABASE_URL": "postgresql://user:secret-marker@test-db.example:invalid/ok_test",
            CONFIRMATION_ENV: "1",
        })

    def test_confirmed_loopback_database_is_allowed(self):
        url = "postgresql://user:secret-marker@localhost/ok_test"
        self.assertEqual(
            validate_postgres_test_target({
                "TEST_DATABASE_URL": url,
                CONFIRMATION_ENV: "1",
            }),
            url,
        )

    def test_confirmed_remote_test_database_is_allowed(self):
        url = "postgresql://user:secret-marker@test-db.example/ok_test"
        self.assertEqual(
            validate_postgres_test_target({
                "TEST_DATABASE_URL": url,
                CONFIRMATION_ENV: "1",
                REMOTE_HOST_ENV: "test-db.example",
            }),
            url,
        )

    def test_unsafe_setup_fails_before_app_import_or_environment_change(self):
        from tests.test_postgres import PostgresTests

        original_import = builtins.__import__

        def reject_app_import(name, *args, **kwargs):
            if name == "app" or name.startswith("app."):
                raise AssertionError("application modules imported before target validation")
            return original_import(name, *args, **kwargs)

        unsafe_environments = (
            {
                "DATABASE_URL": "sentinel-existing-database-url",
            },
            {
                "TEST_DATABASE_URL": "postgresql://user:secret-marker@test-db.example/ok_test",
                "DATABASE_URL": "sentinel-existing-database-url",
            },
            {
                "TEST_DATABASE_URL": "postgresql://user:secret-marker@prod-db.example/ok_test",
                "DATABASE_URL": "sentinel-existing-database-url",
                CONFIRMATION_ENV: "1",
            },
        )
        for values in unsafe_environments:
            with (
                self.subTest(test_url_present="TEST_DATABASE_URL" in values),
                patch.dict(os.environ, clear=False),
            ):
                os.environ.pop("TEST_DATABASE_URL", None)
                os.environ.pop(CONFIRMATION_ENV, None)
                os.environ.update(values)
                with (
                    patch.object(builtins, "__import__", side_effect=reject_app_import),
                    self.assertRaises(PostgresTestSafetyError),
                ):
                    PostgresTests.setUpClass()
                self.assertEqual(
                    os.environ.get("DATABASE_URL"),
                    values.get("DATABASE_URL"),
                )

    def test_private_authorization_rejects_mismatched_url(self):
        from app.db import _authorize_test_database

        with (
            patch.dict(os.environ, {
                "TEST_DATABASE_URL": "postgresql://user:secret-marker@localhost/ok_test",
                CONFIRMATION_ENV: "1",
            }),
            self.assertRaises(PostgresTestSafetyError),
        ):
            _authorize_test_database(
                "postgresql://user:secret-marker@localhost/other_database"
            )

    def test_migration_probe_rejects_direct_call_without_safe_target(self):
        from tests.test_postgres import PostgresTests

        with patch.dict(os.environ, clear=False):
            os.environ.pop("TEST_DATABASE_URL", None)
            os.environ.pop(CONFIRMATION_ENV, None)
            with self.assertRaises(PostgresTestSafetyError):
                PostgresTests().test_column_migration_preserves_existing_rows()
