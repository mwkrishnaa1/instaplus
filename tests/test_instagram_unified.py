from __future__ import annotations

import unittest
from urllib.parse import parse_qs, urlparse

import httpx

from app.instagram import (
    assigned_instagram_accounts,
    authorize_url,
    exchange_code,
)


class UnifiedLoginOAuthTests(unittest.TestCase):
    def test_authorize_url_uses_meta_configuration_not_legacy_scopes(self) -> None:
        url = authorize_url(
            "app-id", "https://example.test/callback", "state-123", "config-456"
        )
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "www.facebook.com")
        self.assertEqual(parsed.path, "/dialog/oauth")
        self.assertEqual(query["client_id"], ["app-id"])
        self.assertEqual(query["config_id"], ["config-456"])
        self.assertEqual(query["redirect_uri"], ["https://example.test/callback"])
        self.assertEqual(query["state"], ["state-123"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertNotIn("scope", query)
        self.assertNotIn("instagram_business_basic", url)

    def test_authorize_url_requires_configuration_id(self) -> None:
        with self.assertRaises(ValueError):
            authorize_url("app-id", "https://example.test/callback", "state", "")

    def test_code_exchange_uses_versioned_facebook_graph_get(self) -> None:
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["url"] = str(request.url)
            return httpx.Response(200, json={"access_token": "opaque-test-token"})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            body = exchange_code(
                client, "app-id", "app-secret",
                "https://example.test/callback", "auth-code"
            )
        self.assertEqual(body["access_token"], "opaque-test-token")
        self.assertEqual(seen["method"], "GET")
        parsed = urlparse(seen["url"])
        self.assertEqual(parsed.netloc, "graph.facebook.com")
        self.assertEqual(parsed.path, "/v27.0/oauth/access_token")
        query = parse_qs(parsed.query)
        self.assertEqual(query["client_id"], ["app-id"])
        self.assertEqual(query["client_secret"], ["app-secret"])
        self.assertEqual(query["code"], ["auth-code"])

    def test_assigned_accounts_uses_graph_me_edge_and_bearer_token(self) -> None:
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["authorization"] = request.headers.get("Authorization")
            return httpx.Response(200, json={"data": [
                {"id": "17840000000000001", "username": "tester"}
            ]})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            accounts = assigned_instagram_accounts(client, "opaque-test-token")
        self.assertEqual(accounts[0]["username"], "tester")
        self.assertEqual(seen["authorization"], "Bearer opaque-test-token")
        self.assertIn("/v27.0/me/assigned_instagram_accounts", seen["url"])


if __name__ == "__main__":
    unittest.main()
