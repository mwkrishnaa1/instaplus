from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.evidence import EvidenceStore
from app.social import SocialStore


class SocialTenantIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key = patch.dict(os.environ, {"TOKEN_ENCRYPTION_KEY": "test-only-key-for-social-isolation"})
        self.key.start()
        self.addCleanup(self.key.stop)
        root = Path(self.tmp.name)
        self.social = SocialStore(root / "social.db")
        self.evidence = EvidenceStore(root / "evidence.db")
        self.addCleanup(self.social._db.close)
        self.addCleanup(self.evidence._db.close)

    def test_same_instagram_identity_is_stored_separately_per_owner(self):
        first = self.social.connect(
            "creator", 101, "ig-123", "creator_one", "PROFESSIONAL",
            "secret-token-one", "instagram_basic", None,
        )
        second = self.social.connect(
            "brand", 202, "ig-123", "brand_two", "PROFESSIONAL",
            "secret-token-two", "instagram_basic", None,
        )

        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.social.account("creator", 101)["id"], first["id"])
        self.assertEqual(self.social.account("brand", 202)["id"], second["id"])
        self.assertIsNone(self.social.account("creator", 202))
        self.assertEqual(self.social.token(first["id"]), "secret-token-one")
        self.assertEqual(self.social.token(second["id"]), "secret-token-two")

        rows = self.social._db.execute(
            "SELECT ciphertext FROM oauth_tokens ORDER BY account_id"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertNotIn("secret-token-one", rows[0]["ciphertext"])
        self.assertNotIn("secret-token-two", rows[1]["ciphertext"])

    def test_metric_evidence_is_scoped_to_owner(self):
        self.evidence.record("creator", 101, "followers", 17, "API_VERIFIED")
        self.evidence.record("brand", 202, "followers", 900, "API_VERIFIED")

        self.assertEqual(self.evidence.latest("creator", 101, "followers")["value"], 17)
        self.assertEqual(self.evidence.latest("brand", 202, "followers")["value"], 900)
        self.assertIsNone(self.evidence.latest("creator", 202, "followers"))


    def test_meta_identity_lookup_returns_all_workspace_owners(self):
        first = self.social.connect(
            "creator", 101, "ig-shared", "creator_one", "PROFESSIONAL",
            "secret-token-one", "instagram_basic", None,
        )
        second = self.social.connect(
            "brand", 202, "ig-shared", "brand_two", "PROFESSIONAL",
            "secret-token-two", "instagram_basic", None,
        )

        matches = self.social.accounts_by_ig_user_id("ig-shared")
        self.assertEqual({row["id"] for row in matches}, {first["id"], second["id"]})

    def test_delete_account_removes_tokens_and_sync_history(self):
        account = self.social.connect(
            "creator", 101, "ig-delete", "creator_one", "PROFESSIONAL",
            "secret-token", "instagram_basic", None,
        )
        self.social.start_sync(account["id"])

        self.assertTrue(self.social.delete_account(account["id"]))
        self.assertIsNone(self.social.account_by_id(account["id"]))
        self.assertIsNone(self.social.token(account["id"]))
        self.assertEqual(self.social.sync_history(account["id"]), [])

    def test_oauth_state_is_single_use_and_bound_to_owner(self):
        state = self.social.start_state("creator", 101)
        consumed = self.social.consume_state(state)
        self.assertEqual(consumed["owner_type"], "creator")
        self.assertEqual(consumed["owner_id"], 101)
        self.assertIsNone(self.social.consume_state(state))


if __name__ == "__main__":
    unittest.main()
