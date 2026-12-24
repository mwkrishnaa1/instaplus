from __future__ import annotations

import asyncio
import unittest

from tests.live_gate import live_skip_reason

LIVE_ENV = ("IG_UNIFIED_ACCESS_TOKEN",)

from pathlib import Path

from app.config import get_settings
from app.providers.unified_login import UnifiedLoginProvider
from app.tokens import TokenStore


@unittest.skipUnless(
    not live_skip_reason(*LIVE_ENV),
    live_skip_reason(*LIVE_ENV),
)
class LiveUnifiedLoginTest(unittest.TestCase):
    """Hits graph.facebook.com with a real Business Integration System User token."""

    def test_assigned_accounts_and_profile(self) -> None:
        settings = get_settings()
        store = TokenStore(Path(settings.data_dir) / "unified_live.db")
        try:
            provider = UnifiedLoginProvider(
                settings.unified_app_id,
                settings.unified_app_secret,
                settings.unified_config_id,
                settings.unified_access_token,
                settings.unified_api_base,
                settings.unified_version,
                settings.unified_redirect_uri,
                store,
                settings.request_timeout,
            )
            accounts = asyncio.run(provider.assigned_accounts())
            self.assertTrue(accounts, "token has no assigned Instagram accounts")
            username = accounts[0]["username"]
            profile = asyncio.run(provider.fetch(username))
            self.assertEqual(profile.username, username)
            self.assertEqual(profile.source, "unified_login")
            self.assertEqual(profile.verification_status, "verified")
            self.assertIsNotNone(profile.retrieved_at)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
