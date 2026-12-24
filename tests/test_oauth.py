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
from app.providers.instagram_login import InstagramLoginProvider
from app.store import LookupStore
from app.tokens import TokenStore
from tests.test_instagram_login import graph_handler


class OAuthFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self._key_patch = patch.dict(os.environ, {
            "META_TOKEN_ENCRYPTION_KEY": "oauth-flow-test-key-not-a-secret",
        })
        self._key_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TokenStore(Path(self.tmp.name) / "tokens.db")
        self.provider = InstagramLoginProvider(
            "app-id",
            "app-secret",
            "",
            "https://graph.instagram.com",
            "https://api.instagram.com",
            "v23.0",
            "https://example.test/oauth/instagram/callback",
            self.store,
            5.0,
            transport=httpx.MockTransport(graph_handler),
        )
        self.cache = TTLCache(Path(self.tmp.name) / "cache.db")
        self.lookups = LookupStore(Path(self.tmp.name) / "lookups.db")
        self._old_provider = main.provider
        self._old_store = main.token_store
        self._old_cache = main.cache
        self._old_lookups = main.store
        main.provider = self.provider
        main.token_store = self.store
        main.cache = self.cache
        main.store = self.lookups
        self.client = TestClient(main.app)
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.store.close()
        self.cache.close()
        self.lookups.close()
        main.provider = self._old_provider
        main.token_store = self._old_store
        main.cache = self._old_cache
        main.store = self._old_lookups
        self.tmp.cleanup()
        self._key_patch.stop()

    def test_start_redirects_to_instagram_login(self) -> None:
        response = self.client.get("/oauth/instagram/start", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        location = urlparse(response.headers["location"])
        params = parse_qs(location.query)
        self.assertEqual(location.netloc, "api.instagram.com")
        self.assertEqual(params["scope"], ["instagram_business_basic"])
        self.assertIn("ig_oauth_state", response.cookies)

    def test_start_is_locked_once_connected(self) -> None:
        self.store.save("token", "1789", "studio.acme", 3600)
        response = self.client.get("/oauth/instagram/start", follow_redirects=False)
        self.assertEqual(response.status_code, 403)

    def test_callback_rejects_bad_state(self) -> None:
        self.client.cookies.set("ig_oauth_state", "expected")
        response = self.client.get(
            "/oauth/instagram/callback",
            params={"code": "abc", "state": "wrong"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)

    def test_callback_connects_and_serves_profile(self) -> None:
        self.client.cookies.set("ig_oauth_state", "expected")
        response = self.client.get(
            "/oauth/instagram/callback",
            params={"code": "abc", "state": "expected"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/studio.acme/")
        self.assertEqual(self.store.get()["access_token"], "long-token")

        page = self.client.get("/studio.acme/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Acme Studio", page.text)

        health = self.client.get("/api/health").json()
        self.assertTrue(health["connected"])
        self.assertNotIn("long-token", str(health))

    def test_other_account_returns_scope_message(self) -> None:
        self.store.save("token", "1789", "studio.acme", 3600)
        response = self.client.get("/someone.else/")
        self.assertEqual(response.status_code, 403)
        self.assertIn("limited to the connected account", response.text)

    def test_disconnect_clears_token(self) -> None:
        self.store.save("token", "1789", "studio.acme", 3600)
        response = self.client.post(
            "/oauth/instagram/disconnect", follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.store.get())


if __name__ == "__main__":
    unittest.main()
