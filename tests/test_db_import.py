from __future__ import annotations

import unittest

from scripts.db_import import ImportSafetyError, validate_target


class ImportTargetSafetyTests(unittest.TestCase):
    def test_requires_disposable_confirmation(self):
        with self.assertRaises(ImportSafetyError) as error:
            validate_target(
                "postgresql://user:private-marker@localhost/ok_migration",
                {},
            )
        self.assertNotIn("private-marker", str(error.exception))

    def test_remote_target_requires_exact_host_approval(self):
        url = "postgresql://user:private-marker@db.internal/ok_migration"
        approved = {
            "ISG_CONFIRM_DISPOSABLE_MIGRATION": "1",
            "ISG_DISPOSABLE_MIGRATION_HOST": "other.internal",
        }
        with self.assertRaises(ImportSafetyError):
            validate_target(url, approved)
        approved["ISG_DISPOSABLE_MIGRATION_HOST"] = "db.internal"
        self.assertEqual(
            validate_target(url, approved),
            ("db.internal", "ok_migration"),
        )

    def test_production_like_or_query_overridden_targets_are_rejected(self):
        approved = {"ISG_CONFIRM_DISPOSABLE_MIGRATION": "1"}
        with self.assertRaises(ImportSafetyError):
            validate_target(
                "postgresql://user:private-marker@localhost/instastorygo_test",
                approved,
            )
        with self.assertRaises(ImportSafetyError):
            validate_target(
                "postgresql://user:private-marker@localhost/ok_migration?host=override",
                approved,
            )


if __name__ == "__main__":
    unittest.main()
