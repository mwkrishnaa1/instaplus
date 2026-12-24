from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from app import main, webapp
from app.cache import TTLCache
from app.main import app
from app.providers.errors import AccountNotAssigned
from app.providers.thirdparty import ThirdPartyProvider
from app.social import MissingEncryptionKey
from app.store import LookupStore
from app.tokens import TokenStore
from tests.graph_fixtures import default_handler, graph_error, make_provider


class AppTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls._old = (
            main.cache,
            main.store,
            main.token_store,
            main.unified_token_store,
            main.provider,
        )
        main.cache = TTLCache(root / "cache.db")
        main.store = LookupStore(root / "lookups.db")
        main.token_store = TokenStore(root / "login.db")
        main.unified_token_store = TokenStore(root / "unified.db")
        main.provider = make_provider(default_handler)
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        (
            main.cache,
            main.store,
            main.token_store,
            main.unified_token_store,
            main.provider,
        ) = cls._old
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self._old_meta_key = os.environ.get("META_TOKEN_ENCRYPTION_KEY")
        self._old_token_key = os.environ.get("TOKEN_ENCRYPTION_KEY")
        os.environ["META_TOKEN_ENCRYPTION_KEY"] = "app-test-key-not-a-secret"
        main.cache.clear()
        main.provider = make_provider(default_handler)

    def tearDown(self) -> None:
        if self._old_meta_key is None:
            os.environ.pop("META_TOKEN_ENCRYPTION_KEY", None)
        else:
            os.environ["META_TOKEN_ENCRYPTION_KEY"] = self._old_meta_key
        if self._old_token_key is None:
            os.environ.pop("TOKEN_ENCRYPTION_KEY", None)
        else:
            os.environ["TOKEN_ENCRYPTION_KEY"] = self._old_token_key

    def test_health_reports_configured_provider(self) -> None:
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["provider"], "instagram_business_discovery")

    def test_liveness_and_readiness_are_separate(self) -> None:
        live = self.client.get("/api/live")
        self.assertEqual(live.status_code, 200)
        self.assertTrue(live.json()["ok"])
        ready = self.client.get("/api/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json()["database"], "available")

    def test_readiness_fails_when_encryption_key_is_missing(self) -> None:
        live = self.client.get("/api/live")
        self.assertEqual(live.status_code, 200)
        with patch.dict(os.environ, {
            "META_TOKEN_ENCRYPTION_KEY": "",
            "TOKEN_ENCRYPTION_KEY": "",
        }):
            ready = self.client.get("/api/ready")
        self.assertEqual(ready.status_code, 503)
        self.assertEqual(ready.json()["database"], "unavailable")

    def test_ready_rejects_tampered_sqlite_migration_ledger(self) -> None:
        db = webapp.accounts._db
        row = db.execute(
            "SELECT checksum FROM db_migrations WHERE component='accounts' AND version=1"
        ).fetchone()
        self.assertIsNotNone(row)
        db.execute(
            "UPDATE db_migrations SET checksum='tampered' "
            "WHERE component='accounts' AND version=1"
        )
        db.commit()
        try:
            ready = self.client.get("/api/ready")
            self.assertEqual(ready.status_code, 503)
        finally:
            db.execute(
                "UPDATE db_migrations SET checksum=? "
                "WHERE component='accounts' AND version=1",
                (row["checksum"],),
            )
            db.commit()

    def test_ready_rejects_missing_sqlite_migration_component(self) -> None:
        db = webapp.accounts._db
        row = db.execute(
            "SELECT checksum FROM db_migrations WHERE component='accounts' AND version=1"
        ).fetchone()
        db.execute(
            "DELETE FROM db_migrations WHERE component='accounts' AND version=1"
        )
        db.commit()
        try:
            ready = self.client.get("/api/ready")
            self.assertEqual(ready.status_code, 503)
        finally:
            db.execute(
                "INSERT INTO db_migrations(component, version, checksum, applied_at)"
                " VALUES('accounts',1,?,0)",
                (row["checksum"],),
            )
            db.commit()

    def test_ready_rejects_extra_sqlite_migration_component(self) -> None:
        db = webapp.accounts._db
        db.execute(
            "INSERT INTO db_migrations(component, version, checksum, applied_at)"
            " VALUES('unexpected_component',1,'unexpected',0)"
        )
        db.commit()
        try:
            ready = self.client.get("/api/ready")
            self.assertEqual(ready.status_code, 503)
        finally:
            db.execute(
                "DELETE FROM db_migrations WHERE component='unexpected_component'"
            )
            db.commit()

    def test_migration_ledger_requires_exact_versions_and_checksums(self) -> None:
        catalog = {"accounts": {1: "CREATE TABLE accounts (id INTEGER)"}}
        checksum = hashlib.sha256(b"CREATE TABLE accounts (id INTEGER)").hexdigest()
        complete = [{"component": "accounts", "version": 1, "checksum": checksum}]
        with patch("scripts.db_migrate.migration_catalog", return_value=catalog):
            self.assertTrue(webapp._migration_ledger_matches(complete))
            self.assertFalse(webapp._migration_ledger_matches([]))
            self.assertFalse(webapp._migration_ledger_matches(
                [{"component": "accounts", "version": 1, "checksum": "tampered"}]
            ))
            self.assertFalse(webapp._migration_ledger_matches(
                complete + [{"component": "accounts", "version": 2, "checksum": checksum}]
            ))
            self.assertFalse(webapp._migration_ledger_matches(
                complete + [{"component": "accounts", "version": 1, "checksum": checksum}]
            ))
            self.assertFalse(webapp._migration_ledger_matches(
                [{"component": "unexpected", "version": 1, "checksum": checksum}]
            ))

    def test_admin_token_exchange_does_not_return_or_log_access_token(self) -> None:
        secret_token = "short-lived-secret-marker"
        exchanged_token = "exchanged-secret-marker"

        class ExchangeResponse:
            is_success = True

            def json(self):
                return {
                    "access_token": exchanged_token,
                    "token_type": "bearer",
                    "expires_in": 3600,
                    "user_id": "1789",
                }

        class ExchangeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, *args, **kwargs):
                return ExchangeResponse()

        fake_settings = SimpleNamespace(
            oauth_setup_key="setup-test-key",
            meta_app_id="test-app-id",
            meta_app_secret="test-app-secret",
            meta_graph_version="v23.0",
            request_timeout=15,
        )
        fake_log = MagicMock()
        with (
            patch.object(main, "settings", fake_settings),
            patch.object(main, "log", fake_log),
            patch.object(main.httpx, "AsyncClient", ExchangeClient),
            patch.object(main.unified_token_store, "save") as save,
        ):
            response = self.client.post(
                "/api/admin/token-exchange",
                headers={"X-Setup-Key": "setup-test-key"},
                json={"access_token": secret_token},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("access_token", payload)
        self.assertNotIn(secret_token, json.dumps(payload))
        self.assertNotIn(exchanged_token, json.dumps(payload))
        save.assert_called_once()
        for call in fake_log.method_calls:
            rendered = repr(call.args) + repr(call.kwargs)
            self.assertNotIn(secret_token, rendered)
            self.assertNotIn(exchanged_token, rendered)

    def test_admin_token_exchange_missing_key_never_returns_token(self) -> None:
        exchanged_token = "exchanged-secret-marker"

        class ExchangeResponse:
            is_success = True

            def json(self):
                return {"access_token": exchanged_token, "expires_in": 3600}

        class ExchangeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, *args, **kwargs):
                return ExchangeResponse()

        fake_settings = SimpleNamespace(
            oauth_setup_key="setup-test-key",
            meta_app_id="test-app-id",
            meta_app_secret="test-app-secret",
            meta_graph_version="v23.0",
            request_timeout=15,
        )
        with (
            patch.object(main, "settings", fake_settings),
            patch.object(main.httpx, "AsyncClient", ExchangeClient),
            patch.object(
                main.unified_token_store,
                "save",
                side_effect=MissingEncryptionKey("key required"),
            ),
        ):
            response = self.client.post(
                "/api/admin/token-exchange",
                headers={"X-Setup-Key": "setup-test-key"},
                json={"access_token": "short-secret-marker"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("access_token", json.dumps(response.json()))
        self.assertNotIn(exchanged_token, json.dumps(response.json()))

    def test_lifespan_reports_unresolved_pool_cleanup(self) -> None:
        fake_log = MagicMock()
        status = {"pending_pools": 1, "pending_connections": 2}
        async def run_lifespan():
            async with main.lifespan(SimpleNamespace()):
                return

        with (
            patch.object(main, "close_pool", return_value=status),
            patch.object(main, "log", fake_log),
            patch.object(main.cache, "close"),
            patch.object(main.store, "close"),
            patch.object(main.token_store, "close"),
            patch.object(main.unified_token_store, "close"),
            patch.object(main.webapp, "close_stores"),
        ):
            asyncio.run(run_lifespan())

        fake_log.error.assert_called()
        rendered = repr(fake_log.error.call_args)
        self.assertNotIn("postgresql://", rendered)
        self.assertNotIn("password", rendered)

    def test_admin_token_exchange_never_returns_upstream_message(self) -> None:
        upstream_message = "secret-account-marker authorization_code=private-code"

        class ExchangeResponse:
            is_success = False

            def json(self):
                return {
                    "error": {
                        "message": upstream_message,
                        "code": 190,
                    }
                }

        class ExchangeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, *args, **kwargs):
                return ExchangeResponse()

        fake_settings = SimpleNamespace(
            oauth_setup_key="setup-test-key",
            meta_app_id="test-app-id",
            meta_app_secret="test-app-secret",
            meta_graph_version="v23.0",
            request_timeout=15,
        )
        with (
            patch.object(main, "settings", fake_settings),
            patch.object(main.httpx, "AsyncClient", ExchangeClient),
        ):
            response = self.client.post(
                "/api/admin/token-exchange",
                headers={"X-Setup-Key": "setup-test-key"},
                json={"access_token": "short-secret-marker"},
            )

        rendered = json.dumps(response.json())
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(upstream_message, rendered)
        self.assertNotIn("authorization_code", rendered)
        self.assertIn("Request failed.", rendered)

    def test_landing_pages(self) -> None:
        english = self.client.get("/en/")
        self.assertEqual(english.status_code, 200)
        self.assertIn("Instagram Story Viewer", english.text)
        self.assertIn('lang="en"', english.text)

        spanish = self.client.get("/es/")
        self.assertEqual(spanish.status_code, 200)
        self.assertIn("La curiosidad empieza aquí.", spanish.text)

    def test_landing_page_seo_urls(self) -> None:
        base_url = "https://instastorygo.com"
        language_codes = ("en", "es", "de", "fr", "it")

        for language in language_codes:
            with self.subTest(language=language):
                response = self.client.get(f"/{language}/")
                self.assertEqual(response.status_code, 200)
                self.assertIn(
                    f'<link rel="canonical" href="{base_url}/{language}/">',
                    response.text,
                )
                self.assertIn(
                    f'<meta property="og:url" content="{base_url}/{language}/">',
                    response.text,
                )
                self.assertNotIn("localhost", response.text)
                self.assertEqual(
                    response.text.count(
                        "pagead2.googlesyndication.com/pagead/js/adsbygoogle.js"
                    ),
                    1,
                )

                for alternate in language_codes:
                    self.assertIn(
                        f'<link rel="alternate" hreflang="{alternate}" '
                        f'href="{base_url}/{alternate}/">',
                        response.text,
                    )

                jsonld_blocks = re.findall(
                    r'<script type="application/ld\+json">(.*?)</script>',
                    response.text,
                )
                site_data = json.loads(jsonld_blocks[0])
                website, organization = site_data["@graph"]
                self.assertEqual(website["url"], f"{base_url}/")
                self.assertEqual(website["@id"], f"{base_url}/#website")
                self.assertEqual(organization["url"], f"{base_url}/")
                self.assertEqual(organization["@id"], f"{base_url}/#organization")
                self.assertEqual(
                    organization["logo"], f"{base_url}/static/img/favicon.svg"
                )

    def test_info_pages_render(self) -> None:
        for slug in ("about", "contact", "privacy", "terms", "data-deletion"):
            response = self.client.get(f"/{slug}/")
            self.assertEqual(response.status_code, 200, slug)
            self.assertIn("InstaStoryGo", response.text)
            self.assertIn(f'rel="canonical" href="{main.settings.base_url}/{slug}/"', response.text)

    def test_privacy_policy_covers_data_handling(self) -> None:
        response = self.client.get("/privacy/")
        for section in (
            "Information collected",
            "How information is used",
            "Instagram and Meta API processing",
            "Sharing and service providers",
            "Cookies and browser storage",
            "Retention",
            "Data deletion instructions",
            "Security",
            "Contact",
            "dvskwork@gmail.com",
        ):
            self.assertIn(section, response.text)
        self.assertIn('href="/data-deletion/"', response.text)

    def test_data_deletion_instructions_are_public(self) -> None:
        response = self.client.get("/data-deletion/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'href="mailto:dvskwork@gmail.com"', response.text
        )
        self.assertIn("does not automatically delete data", response.text)

    def test_trust_page(self) -> None:
        response = self.client.get("/trust/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Trust Centre", response.text)
        self.assertIn("Public-content restrictions", response.text)

    def test_faq_pages(self) -> None:
        root = self.client.get("/faq/", follow_redirects=False)
        self.assertIn(root.status_code, (307, 308))
        english = self.client.get("/en/faq/")
        self.assertEqual(english.status_code, 200)
        self.assertIn("Can I view someone&#39;s Stories?", english.text)
        spanish = self.client.get("/es/faq/")
        self.assertEqual(spanish.status_code, 200)
        self.assertIn("historias de otra persona", spanish.text)
        self.assertEqual(self.client.get("/xx/faq/").status_code, 404)

    def test_footer_links_info_pages(self) -> None:
        response = self.client.get("/en/")
        for slug in ("about", "contact", "privacy", "terms", "trust", "data-deletion"):
            self.assertIn(f'href="/{slug}/"', response.text)
        self.assertIn('href="/en/faq/"', response.text)

    def test_sitemap_lists_info_pages(self) -> None:
        xml = self.client.get("/sitemap.xml").text
        for slug in ("about", "contact", "privacy", "terms", "trust", "data-deletion"):
            self.assertIn(f"/{slug}/</loc>", xml)
        self.assertIn("/en/faq/</loc>", xml)

    def test_root_serves_english(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('lang="en"', response.text)

    def test_search_accepts_username_and_url_forms(self) -> None:
        for query in (
            "acme",
            "@acme",
            "https://www.instagram.com/acme/",
            "https://www.instagram.com/stories/acme/123456/",
        ):
            response = self.client.get("/api/search", params={"q": query})
            self.assertEqual(response.status_code, 200, query)
            payload = response.json()
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["username"], "acme")
            self.assertEqual(payload["url"], "/acme/")
            self.assertEqual(payload["source"], "instagram_business_discovery")
            self.assertEqual(payload["verification_status"], "verified")
            self.assertGreater(payload["retrieved_at"], 0)

    def test_profile_api_returns_source_metadata(self) -> None:
        response = self.client.get("/api/profile/acme")
        self.assertEqual(response.status_code, 200)
        profile = response.json()["profile"]
        self.assertEqual(profile["username"], "acme")
        self.assertEqual(profile["source"], "instagram_business_discovery")
        self.assertEqual(profile["verification_status"], "verified")
        self.assertEqual(profile["profile_url"], "https://www.instagram.com/acme/")
        self.assertGreater(profile["retrieved_at"], 0)
        self.assertFalse(profile["stories_supported"])
        self.assertGreater(len(profile["posts"]), 0)
        album = next(item for item in profile["posts"] if item["id"] == "m4")
        self.assertEqual(len(album["children"]), 2)

    def test_profile_page_shows_provenance_and_no_demo_assets(self) -> None:
        response = self.client.get("/acme/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Acme Studio", response.text)
        self.assertIn("Instagram Graph API · Business Discovery", response.text)
        self.assertIn("Verified against source", response.text)
        self.assertIn("Stories are not available from this source", response.text)
        self.assertIn('data-gallery-tab="posts"', response.text)
        self.assertIn("https://www.instagram.com/acme/", response.text)
        self.assertNotIn("/demo/", response.text)

    def test_missing_fields_are_not_invented(self) -> None:
        response = self.client.get("/minimal/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("avatar-empty", response.text)
        self.assertNotIn('class="stats"', response.text)
        self.assertIn('"followers": null', response.text)
        self.assertNotIn("Acme Studio", response.text)
        self.assertIn("No posts were returned for this account.", response.text)

    def test_account_not_found(self) -> None:
        page = self.client.get("/ghost/")
        self.assertEqual(page.status_code, 404)
        self.assertIn("Account not found.", page.text)

        api = self.client.get("/api/search", params={"q": "ghost"})
        self.assertEqual(api.status_code, 404)
        self.assertEqual(api.json()["message"], "Account not found.")
        self.assertFalse(api.json()["ok"])

    def test_private_or_inaccessible(self) -> None:
        page = self.client.get("/secret/")
        self.assertEqual(page.status_code, 403)
        self.assertIn("Profile data unavailable.", page.text)

    def test_unsupported_account_type(self) -> None:
        page = self.client.get("/personal/")
        self.assertEqual(page.status_code, 422)
        self.assertIn("Account type not supported by this source.", page.text)

    def test_authentication_failure(self) -> None:
        main.provider = make_provider(
            lambda request: graph_error(401, "Invalid OAuth access token", 190)
        )
        response = self.client.get("/api/profile/acme")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json()["message"],
            "Instagram authentication required. Check the server access token.",
        )
        self.assertEqual(response.json()["error"], "auth")

    def test_not_assigned_explains_the_two_paths(self) -> None:
        class NotAssigned:
            name = "stub"
            label = "Stub"
            enabled = True

            async def fetch(self, username):
                raise AccountNotAssigned()

        main.provider = NotAssigned()
        page = self.client.get("/someone/")
        self.assertEqual(page.status_code, 403)
        self.assertIn("shared with the app", page.text)
        self.assertIn("public Business or Creator accounts", page.text)
        self.assertIn("/trust/", page.text)

    def test_unconfigured_provider(self) -> None:
        main.provider = make_provider(default_handler, token="", business_id="")
        response = self.client.get("/api/profile/acme")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["message"], "Instagram API not configured.")

        health = self.client.get("/api/health").json()
        self.assertFalse(health["configured"])

    def test_rate_limit_reaches_the_client(self) -> None:
        main.provider = make_provider(
            lambda request: graph_error(429, "Application request limit reached", 4)
        )
        response = self.client.get("/api/search", params={"q": "acme"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            response.json()["message"],
            "Instagram API rate limit reached. Try again shortly.",
        )

    def test_timeout_reaches_the_client(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        main.provider = make_provider(handler)
        response = self.client.get("/api/profile/acme")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["message"], "Unable to retrieve profile.")

    def test_invalid_instagram_url(self) -> None:
        response = self.client.get(
            "/api/search", params={"q": "https://example.com/someone"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid")

    def test_profile_name_search_is_rejected(self) -> None:
        response = self.client.get("/api/search", params={"q": "John Doe"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "name_search_unsupported")
        self.assertIn("Search by username only", response.json()["message"])

    def test_name_search_uses_capable_provider_and_dedupes(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/search"):
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {"username": "Acme"},
                            {"username": "acme"},
                            {"username": "other"},
                        ]
                    },
                )
            return httpx.Response(404, json={})

        main.provider = ThirdPartyProvider(
            "https://vendor.test",
            "key",
            5.0,
            transport=httpx.MockTransport(handler),
            name_search=True,
        )
        response = self.client.get("/api/search", params={"q": "Jane Doe"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            [item["username"] for item in payload["results"]], ["Acme", "other"]
        )
        self.assertEqual(payload["results"][0]["verification_status"], "unverified")

    def test_lookup_audit_records_provenance(self) -> None:
        self.client.get("/api/profile/audituser")
        rows = [row for row in main.store.recent(20) if row["requested_username"] == "audituser"]
        self.assertTrue(rows)
        row = rows[0]
        self.assertEqual(row["returned_username"], "audituser")
        self.assertEqual(row["source"], "instagram_business_discovery")
        self.assertEqual(row["verification_status"], "verified")
        self.assertEqual(row["profile_url"], "https://www.instagram.com/audituser/")
        self.assertEqual(row["status"], "ok")
        self.assertGreater(row["retrieved_at"], 0)

    def test_lookup_audit_records_failures(self) -> None:
        self.client.get("/api/profile/ghost")
        rows = [row for row in main.store.recent(20) if row["requested_username"] == "ghost"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["status"], "not_found")

    def test_lookup_and_cache_records_can_be_removed_by_username(self) -> None:
        main.store.record(requested="delete-me", returned="delete-me", source="test", status="ok")
        main.store.record(requested="keep-me", returned="keep-me", source="test", status="ok")
        main.cache.set(
            "profile:test:delete-me",
            {"username": "delete-me", "requested_username": "delete-me"},
            900,
        )
        main.cache.set(
            "profile:test:keep-me",
            {"username": "keep-me", "requested_username": "keep-me"},
            900,
        )

        self.assertEqual(main.store.delete_for_username("DELETE-ME"), 1)
        self.assertEqual(main.cache.delete_profile("DELETE-ME"), 1)
        self.assertFalse(
            [
                row
                for row in main.store.recent(200)
                if row["requested_username"] == "delete-me"
            ]
        )
        self.assertIsNone(main.cache.get("profile:test:delete-me"))
        self.assertIsNotNone(main.cache.get("profile:test:keep-me"))

    def test_download_proxy_blocks_foreign_hosts(self) -> None:
        response = self.client.get(
            "/api/download", params={"u": "https://evil.example.com/file.jpg"}
        )
        self.assertEqual(response.status_code, 403)

    def test_download_proxy_blocks_plain_http(self) -> None:
        response = self.client.get(
            "/api/download", params={"u": "http://scontent.cdninstagram.com/file.jpg"}
        )
        self.assertEqual(response.status_code, 403)

    def test_robots_and_sitemap(self) -> None:
        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn("Sitemap:", robots.text)

        sitemap = self.client.get("/sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("<urlset", sitemap.text)

    def test_reserved_words_are_not_profiles(self) -> None:
        for name in ("api", "data", "health"):
            response = self.client.get(f"/{name}/")
            self.assertEqual(response.status_code, 404, name)
        self.assertEqual(self.client.get("/en/").status_code, 200)


if __name__ == "__main__":
    unittest.main()
