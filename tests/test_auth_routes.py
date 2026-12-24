from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from app import main
from app.cache import TTLCache
from app.providers.unified_login import UnifiedLoginProvider
from app.store import LookupStore
from app.tokens import TokenStore
from tests.test_unified_login import handler


class AuthRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._key_patch = patch.dict(os.environ, {
            "META_TOKEN_ENCRYPTION_KEY": "auth-routes-test-key-not-a-secret",
        })
        self._key_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.unified_store = TokenStore(Path(self.tmp.name) / "unified.db")
        self.provider = UnifiedLoginProvider(
            "app-id",
            "app-secret",
            "config-id",
            "",
            "https://graph.facebook.com",
            "v23.0",
            "https://example.test/auth/callback",
            self.unified_store,
            5.0,
            transport=httpx.MockTransport(handler),
        )
        self.cache = TTLCache(Path(self.tmp.name) / "cache.db")
        self.lookups = LookupStore(Path(self.tmp.name) / "lookups.db")
        self._old = (main.provider, main.unified_token_store, main.cache, main.store)
        main.provider = self.provider
        main.unified_token_store = self.unified_store
        main.cache = self.cache
        main.store = self.lookups
        self.client = TestClient(main.app)
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.unified_store.close()
        self.cache.close()
        self.lookups.close()
        main.provider, main.unified_token_store, main.cache, main.store = self._old
        self.tmp.cleanup()
        self._key_patch.stop()

    def test_start_redirects_with_config_id_and_state(self) -> None:
        response = self.client.get("/auth/start", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        location = urlparse(response.headers["location"])
        params = parse_qs(location.query)
        self.assertEqual(location.netloc, "www.facebook.com")
        self.assertEqual(params["config_id"], ["config-id"])
        self.assertEqual(params["redirect_uri"], ["https://example.test/auth/callback"])
        self.assertIn("oauth_state", response.cookies)

    def test_callback_rejects_bad_state(self) -> None:
        self.client.cookies.set("oauth_state", "expected")
        response = self.client.get(
            "/auth/callback",
            params={"code": "abc", "state": "wrong"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)

    def test_callback_stores_token_and_serves_profile(self) -> None:
        self.client.cookies.set("oauth_state", "expected")
        response = self.client.get(
            "/auth/callback",
            params={"code": "abc", "state": "expected"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/studio.acme/")
        self.assertEqual(self.unified_store.get()["access_token"], "system-token")

        page = self.client.get("/studio.acme/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Acme Studio", page.text)

        health = self.client.get("/api/health").json()
        self.assertTrue(health["connected"])
        self.assertEqual(health["provider"], "unified_login")
        self.assertNotIn("system-token", str(health))

    def test_unassigned_account_returns_403(self) -> None:
        self.unified_store.save("system-token", "1789", "studio.acme", None)
        response = self.client.get("/someone.else/")
        self.assertEqual(response.status_code, 403)
        self.assertIn("shared with the app", response.text)

    def test_start_locked_after_connect(self) -> None:
        self.unified_store.save("system-token", "1789", "studio.acme", None)
        response = self.client.get("/auth/start", follow_redirects=False)
        self.assertEqual(response.status_code, 403)

    def test_disconnect_clears_token(self) -> None:
        self.unified_store.save("system-token", "1789", "studio.acme", None)
        response = self.client.post("/auth/disconnect", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.unified_store.get())


if __name__ == "__main__":
    unittest.main()
