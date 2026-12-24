from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx

from app.providers.errors import (
    AccountNotAssigned,
    AuthFailure,
    ProviderNotConfigured,
    UpstreamFailure,
)
from app.providers.unified_login import UnifiedLoginProvider
from app.tokens import TokenStore

ACCOUNTS = {"data": [{"id": "17841400000000000", "username": "studio.acme"}]}
PROFILE = {
    "id": "17841400000000000",
    "username": "studio.acme",
    "name": "Acme Studio",
    "biography": "Product photography",
    "website": "https://acme.example/",
    "profile_picture_url": "https://scontent.cdninstagram.com/avatar.jpg",
    "followers_count": 1200,
    "follows_count": 42,
    "media_count": 3,
}
MEDIA = {
    "data": [
        {
            "id": "m1",
            "media_type": "IMAGE",
            "media_url": "https://scontent.cdninstagram.com/m1.jpg",
            "permalink": "https://www.instagram.com/p/m1/",
            "timestamp": "2026-12-01T10:00:00+0000",
            "caption": "Studio",
        }
    ]
}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if not path.endswith("/oauth/access_token") and not request.headers.get(
        "Authorization"
    ):
        return httpx.Response(
            401,
            json={"error": {"message": "An active access token must be used", "code": 190}},
        )
    if path.endswith("/oauth/access_token"):
        return httpx.Response(200, json={"access_token": "system-token", "token_type": "bearer"})
    if path.endswith("/me/assigned_instagram_accounts"):
        return httpx.Response(200, json=ACCOUNTS)
    if path.endswith("/media"):
        return httpx.Response(200, json=MEDIA)
    if path.endswith("/17841400000000000"):
        return httpx.Response(200, json=PROFILE)
    return httpx.Response(404, json={})


class UnifiedProviderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._key_patch = patch.dict(os.environ, {
            "META_TOKEN_ENCRYPTION_KEY": "unified-login-test-key-not-a-secret",
        })
        self._key_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TokenStore(Path(self.tmp.name) / "tokens.db")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()
        self._key_patch.stop()

    def make(self, token: str = "env-token", transport_handler=handler) -> UnifiedLoginProvider:
        return UnifiedLoginProvider(
            "app-id",
            "app-secret",
            "config-id",
            token,
            "https://graph.facebook.com",
            "v23.0",
            "https://example.test/auth/callback",
            self.store,
            5.0,
            transport=httpx.MockTransport(transport_handler),
        )

    def test_authorize_url_uses_config_id(self) -> None:
        url = self.make().authorize_url("state-123")
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "www.facebook.com")
        self.assertEqual(parsed.path, "/v23.0/dialog/oauth")
        self.assertEqual(params["client_id"], ["app-id"])
        self.assertEqual(params["config_id"], ["config-id"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["state"], ["state-123"])
        self.assertNotIn("scope", params)

    def test_connect_exchanges_code_and_stores_token(self) -> None:
        provider = self.make(token="")
        accounts = asyncio.run(provider.connect("auth-code"))
        self.assertEqual(accounts[0]["username"], "studio.acme")
        record = self.store.get()
        self.assertEqual(record["access_token"], "system-token")
        self.assertEqual(record["username"], "studio.acme")

    def test_fetch_assigned_account(self) -> None:
        profile = asyncio.run(self.make().fetch("studio.acme"))
        self.assertEqual(profile.username, "studio.acme")
        self.assertEqual(profile.full_name, "Acme Studio")
        self.assertEqual(profile.followers, 1200)
        self.assertEqual(profile.source, "unified_login")
        self.assertEqual(profile.verification_status, "verified")
        self.assertEqual(len(profile.posts), 1)

    def test_unassigned_account_is_rejected(self) -> None:
        with self.assertRaises(AccountNotAssigned) as ctx:
            asyncio.run(self.make().fetch("someone.else"))
        self.assertIn("shared with the app", str(ctx.exception))

    def test_missing_token(self) -> None:
        with self.assertRaises(ProviderNotConfigured):
            asyncio.run(self.make(token="").fetch("studio.acme"))

    def test_invalid_token(self) -> None:
        def invalid(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, json={"error": {"message": "Invalid OAuth access token", "code": 190}}
            )

        with self.assertRaises(AuthFailure):
            asyncio.run(self.make(transport_handler=invalid).fetch("studio.acme"))

    def test_http_exception_does_not_leak_request_secrets(self) -> None:
        secret_marker = "authorization-code=secret-code&access_token=secret-token"

        def transport(request: httpx.Request):
            raise httpx.ConnectError(
                secret_marker,
                request=request,
            )

        provider = self.make(transport_handler=transport)
        with self.assertRaises(UpstreamFailure) as ctx:
            asyncio.run(provider.assigned_accounts("stored-access-token"))
        rendered = str(ctx.exception)
        self.assertNotIn("secret-code", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertEqual(rendered, "Unable to retrieve profile.")


if __name__ == "__main__":
    unittest.main()
