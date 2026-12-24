from __future__ import annotations

import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import webapp
from app.ai import BRAND_SYSTEM, CREATOR_SYSTEM, system_prompt
from app.competitors import CompetitorStore, fetch_public
from app.evidence import EvidenceStore
from app.insights import audience_report, content_report, recommendations


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        return FakeResponse(self.payload, self.status)


class InsightTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.evidence = EvidenceStore(Path(self._tmp.name) / "e.db")

    def tearDown(self):
        self.evidence._db.close()
        self._tmp.cleanup()

    def test_missing_audience_is_explained_not_invented(self):
        report = audience_report(self.evidence, "creator", 1)
        self.assertFalse(report["available"])
        self.assertIn("did not return", report["note"])

    def test_audience_shares(self):
        self.evidence.record("creator", 1, "audience_cities:Mumbai", 60, "API_VERIFIED")
        self.evidence.record("creator", 1, "audience_cities:Pune", 40, "API_VERIFIED")
        report = audience_report(self.evidence, "creator", 1)
        self.assertTrue(report["available"])
        top = report["groups"]["cities"]["top"][0]
        self.assertEqual(top["bucket"], "Mumbai")
        self.assertEqual(top["share"], 60.0)

    def test_content_report_and_recommendations(self):
        for i, (kind, likes) in enumerate((("REELS", 20), ("REELS", 10), ("IMAGE", 2)), 1):
            self.evidence.record_media("creator", 1, {
                "id": f"m{i}", "media_type": kind, "like_count": likes, "comments_count": 1,
                "timestamp": f"2026-01-0{i}T00:00:00+0000"})
        report = content_report(self.evidence, "creator", 1)
        self.assertEqual(report["by_type"]["REELS"]["avg_engagement"], 16.0)
        self.assertEqual(report["best"][0]["media_id"], "m1")
        advice = recommendations(self.evidence, "creator", 1)
        self.assertTrue(advice[0]["evidence"])

    def test_missing_media_metrics_and_timestamps_remain_unknown(self):
        self.evidence.record_media("creator", 1, {"id": "missing", "media_type": "IMAGE"})
        media = self.evidence.media("creator", 1)[0]
        self.assertIsNone(media["posted_at"])
        self.assertEqual(media["posted_at_status"], "missing")
        self.assertEqual(media["likes_status"], "missing")
        self.assertEqual(media["comments_status"], "missing")
        report = content_report(self.evidence, "creator", 1)
        self.assertFalse(report["engagement_available"])
        self.assertEqual(report["unknown_engagement_count"], 1)
        self.assertEqual(report["best"], [])

    def test_observed_zero_is_not_treated_as_missing(self):
        self.evidence.record_media("creator", 1, {
            "id": "zero", "like_count": 0, "comments_count": 0,
            "timestamp": "2026-01-01T00:00:00+0000",
        })
        media = self.evidence.media("creator", 1)[0]
        self.assertEqual(media["likes_status"], "observed")
        self.assertEqual(media["comments_status"], "observed")
        report = content_report(self.evidence, "creator", 1)
        self.assertTrue(report["engagement_available"])
        self.assertEqual(report["best"][0]["engagement"], 0)

    def test_agents_have_separate_instructions(self):
        self.assertNotEqual(CREATOR_SYSTEM, BRAND_SYSTEM)
        self.assertEqual(system_prompt("creator"), CREATOR_SYSTEM)
        self.assertEqual(system_prompt("brand"), BRAND_SYSTEM)
        self.assertIn("creator", CREATOR_SYSTEM.lower())
        self.assertIn("brand", BRAND_SYSTEM.lower())


class RouteClient:
    """Matches by substring in order of specificity, like the Meta graph paths."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params or {}))
        for fragment, payload in self.routes:
            if fragment in url:
                return FakeResponse(payload)
        return FakeResponse({"error": {"message": "no route"}}, 404)


class MediaInsightTests(unittest.TestCase):
    def test_per_post_reach_is_stored(self):
        from app.instagram import sync_account
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        evidence = EvidenceStore(Path(tmp.name) / "e.db")
        self.addCleanup(evidence._db.close)
        client = RouteClient([
            ("/178/media", {"data": [
                {"id": "m1", "media_type": "REELS", "like_count": 10, "comments_count": 2,
                 "timestamp": "2026-01-01T00:00:00+0000"},
                {"id": "m2", "media_type": "IMAGE", "like_count": 4, "comments_count": 1,
                 "timestamp": "2026-01-02T00:00:00+0000"}]}),
            ("/m1/insights", {"data": [{"name": "reach", "values": [{"value": 900}]},
                                       {"name": "impressions", "values": [{"value": 1500}]}]}),
            ("/m2/insights", {"data": [{"name": "reach", "values": [{"value": 300}]}]}),
            ("/178/insights", {"data": []}),
            ("/178", {"id": "178", "user_id": "178", "username": "reachuser", "account_type": "MEDIA_CREATOR",
                     "followers_count": 5000, "follows_count": 100, "media_count": 2}),
        ])
        result = sync_account(client, "token", evidence, "creator", 77, "178")
        self.assertEqual(result["per_post_metrics"], 3)
        self.assertEqual(evidence.media_metric("creator", 77, "m1"), 900.0)
        self.assertEqual(evidence.media_metric("creator", 77, "m2", "impressions"), None)
        report = content_report(evidence, "creator", 77)
        self.assertTrue(report["reach_available"])
        self.assertEqual(report["best"][0]["reach"], 900.0)

    def test_missing_per_post_insights_are_explained(self):
        from app.instagram import sync_account
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        evidence = EvidenceStore(Path(tmp.name) / "e.db")
        self.addCleanup(evidence._db.close)
        client = RouteClient([
            ("/179/media", {"data": [{"id": "m9", "media_type": "IMAGE", "like_count": 1,
                                     "comments_count": 0, "timestamp": "2026-01-01T00:00:00+0000"}]}),
            ("/m9/insights", {"error": {"message": "unsupported"}}),
            ("/179/insights", {"data": []}),
            ("/179", {"id": "179", "user_id": "179", "username": "noreach", "followers_count": 10,
                     "media_count": 1}),
        ])
        sync_account(client, "token", evidence, "creator", 78, "179")
        report = content_report(evidence, "creator", 78)
        self.assertFalse(report["reach_available"])
        self.assertIn("not returned", report["note"])


class CompetitorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CompetitorStore(Path(self._tmp.name) / "c.db")

    def tearDown(self):
        self.store._db.close()
        self._tmp.cleanup()

    def test_accounts_are_tenant_scoped(self):
        self.store.add(1, "@rival")
        self.assertFalse(self.store.add(1, "rival"))
        self.assertEqual(len(self.store.list(1)), 1)
        self.assertEqual(self.store.list(2), [])

    def test_snapshot_and_compare(self):
        self.store.add(1, "rival")
        account = self.store.list(1)[0]
        self.store.record(account["id"], {"followers_count": 1000, "media_count": 4,
                                          "media": {"data": [{"like_count": 10, "comments_count": 2},
                                                             {"like_count": 20, "comments_count": 4}]}},
                          captured_on=1000)
        self.store.record(account["id"], {"followers_count": 1300, "media_count": 5}, captured_on=2000)
        self.store.record(account["id"], {"followers_count": 1560, "media_count": 6}, captured_on=3000)
        entry = self.store.compare(1)[0]
        self.assertEqual(entry["latest"]["followers"], 1560)
        self.assertEqual(entry["follower_delta"], 260)
        self.assertEqual(entry["follower_growth_pct"], 20.0)
        self.assertEqual(entry["snapshots"], 3)
        self.assertEqual(entry["latest"]["source_label"], "META_API")
        self.assertEqual(
            entry["follower_history"],
            [{"captured_on": 1000, "followers": 1000},
             {"captured_on": 2000, "followers": 1300},
             {"captured_on": 3000, "followers": 1560}],
        )
        self.assertEqual(entry["engagement_history"][0]["avg_likes"], 15.0)
        self.assertEqual(entry["engagement_history"][0]["avg_comments"], 3.0)
        self.assertAlmostEqual(entry["engagement_history"][0]["engagement_rate"], 1.8)

    def test_missing_engagement_components_do_not_create_zero_rates(self):
        self.store.add(1, "rival")
        account = self.store.list(1)[0]
        self.store.record(account["id"], {
            "followers_count": 1000,
            "media": {"data": [{"like_count": 10}]},
        }, captured_on=1000)
        self.store.record(account["id"], {
            "followers_count": 1000,
            "media": {"data": [{"like_count": True, "comments_count": None}]},
        }, captured_on=2000)
        history = self.store.compare(1)[0]["engagement_history"]
        self.assertIsNone(history[0]["avg_comments"])
        self.assertIsNone(history[0]["engagement_rate"])
        self.assertIsNone(history[1]["avg_likes"])
        self.assertIsNone(history[1]["avg_comments"])
        self.assertIsNone(history[1]["engagement_rate"])

    def test_removing_competitor_removes_only_its_snapshots(self):
        self.store.add(1, "rival")
        self.store.add(2, "rival")
        first, second = self.store.list(1)[0], self.store.list(2)[0]
        self.store.record(first["id"], {"followers_count": 100})
        self.store.record(second["id"], {"followers_count": 200})

        self.store.remove(1, first["id"])

        self.assertEqual(self.store.list(1), [])
        self.assertEqual(self.store.latest(first["id"]), None)
        self.assertEqual(self.store.latest(second["id"])["followers"], 200)

    def test_existing_researcher_label_is_migrated_to_meta_source(self):
        self.store.add(1, "rival")
        competitor_id = self.store.list(1)[0]["id"]
        self.store.record(competitor_id, {"followers_count": 100})
        self.store._db.execute(
            "UPDATE competitor_snapshots SET source_label='RESEARCHER_VERIFIED'")
        self.store._db.commit()

        reopened = CompetitorStore(self.store.path)
        self.addCleanup(reopened._db.close)

        self.assertEqual(reopened.latest(competitor_id)["source_label"], "META_API")

    def test_fetch_public_uses_business_discovery(self):
        client = FakeClient({"business_discovery": {"followers_count": 500, "media_count": 2}})
        data = fetch_public(client, "token", "17841400000", "rival")
        self.assertEqual(data["followers_count"], 500)
        self.assertIn("business_discovery.username(rival)", client.calls[0][1]["fields"])

    def test_fetch_public_reports_api_errors(self):
        client = FakeClient({"error": {"message": "not allowed"}}, status=403)
        with self.assertRaises(RuntimeError):
            fetch_public(client, "token", "1", "rival")


class CompetitorHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        webapp.init(Path(cls._tmp.name))
        cls.clients = []

    @classmethod
    def tearDownClass(cls):
        for client in cls.clients:
            client.close()
        webapp.close_stores()
        cls._tmp.cleanup()

    def _signup(self, email, role):
        client = TestClient(webapp._web().app)
        self.__class__.clients.append(client)
        page = client.get(f"/signup?role={role}").text
        token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        client.post("/signup", data={"name": email, "email": email, "password": "password123",
                                     "role": role, "csrf": token}, follow_redirects=False)
        return client

    def test_brand_can_manage_competitors(self):
        client = self._signup("brand-comp@example.com", "brand")
        csrf = re.search(r'name="csrf" value="([^"]+)"',
                         client.get("/app/brand/profile").text).group(1)
        client.post("/app/brand/profile", data={"brand_name": "Acme", "category": "Beauty",
                                                "csrf": csrf}, follow_redirects=False)
        page = client.get("/app/competitors")
        self.assertEqual(page.status_code, 200)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        client.post("/app/competitors/add", data={"username": "rivalbrand", "csrf": csrf},
                    follow_redirects=False)
        user = webapp.accounts.session_user(client.cookies.get(webapp.SESSION_COOKIE))
        brand = webapp.market.brand_by_user(user["id"])
        account = webapp.competitors.list(brand["id"])[0]
        webapp.competitors.record(account["id"], {
            "followers_count": 100,
            "media": {"data": [{"like_count": 10, "comments_count": 2}]},
        }, captured_on=1000)
        webapp.competitors.record(account["id"], {
            "followers_count": 120,
            "media": {"data": [{"like_count": 12, "comments_count": 3}]},
        }, captured_on=2000)
        webapp.competitors.add(brand["id"], "secondrival")
        second = webapp.competitors.list(brand["id"])[1]
        webapp.competitors.record(second["id"], {"followers_count": 180}, captured_on=2000)
        page = client.get("/app/competitors")
        self.assertIn("rivalbrand", page.text)
        self.assertIn("Competitor comparison", page.text)
        self.assertIn("data-chart=", page.text)

    def test_invalid_competitor_username_is_rejected(self):
        client = self._signup("brand-invalid@example.com", "brand")
        csrf = re.search(
            'name="csrf" value="([^"]+)"',
            client.get("/app/brand/profile").text,
        ).group(1)
        client.post(
            "/app/brand/profile",
            data={"brand_name": "Invalid Brand", "category": "Tech", "csrf": csrf},
            follow_redirects=False,
        )
        csrf = re.search(
            'name="csrf" value="([^"]+)"',
            client.get("/app/competitors").text,
        ).group(1)
        response = client.post(
            "/app/competitors/add",
            data={"username": "invalid username", "csrf": csrf},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("valid public Instagram username", response.text)

    def test_creator_cannot_open_competitors(self):
        client = self._signup("creator-comp@example.com", "creator")
        self.assertEqual(client.get("/app/competitors", follow_redirects=False).status_code, 303)


class RouteStub:
    """Ordered substring router so one test can mix successes and failures."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, params or {}, headers or {}))
        haystack = url + " " + " ".join(f"{k}={v}" for k, v in (params or {}).items())
        for fragment, payload, status in self.routes:
            if fragment in haystack:
                return FakeResponse(payload, status)
        return FakeResponse({"error": {"message": "not found", "code": 803}}, 404)


class MetaErrorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        import os

        from cryptography.fernet import Fernet
        self._key = os.environ.get("TOKEN_ENCRYPTION_KEY")
        os.environ["TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
        webapp.init(self.dir)
        self.addCleanup(webapp.close_stores)

    def tearDown(self):
        import os
        if self._key is None:
            os.environ.pop("TOKEN_ENCRYPTION_KEY", None)
        else:
            os.environ["TOKEN_ENCRYPTION_KEY"] = self._key

    def test_auth_error_is_classified_and_revokes_account(self):
        from app.instagram import InstagramError
        account = webapp.social.connect("creator", 900, "1789", "authfail", "MEDIA_CREATOR",
                                        "token-value")
        stub = RouteStub([("/v27.0/1789", {"error": {"message": "Invalid token", "code": 190}}, 401)])
        with self.assertRaises(InstagramError) as caught:
            webapp.sync_one(account, client=stub)
        self.assertTrue(caught.exception.auth_failed)
        self.assertIn("Reconnect", str(caught.exception.reconnect_hint))
        refreshed = webapp.social.account("creator", 900)
        self.assertEqual(refreshed["status"], "REVOKED")
        self.assertEqual(refreshed["last_sync_status"], "FAILED")
        self.assertIn("Reconnect", refreshed["last_sync_error"])

    def test_rate_limit_is_not_swallowed(self):
        from app.instagram import InstagramError
        account = webapp.social.connect("creator", 901, "1790", "ratelimit", "MEDIA_CREATOR",
                                        "token-value")
        stub = RouteStub([
            ("/1790/media", {"data": [{"id": "m1", "media_type": "IMAGE", "like_count": 1,
                                     "comments_count": 0,
                                     "timestamp": "2026-01-01T00:00:00+0000"}]}, 200),
            ("/m1/insights", {"error": {"message": "too many", "code": 4}}, 429),
            ("/1790", {"id": "1790", "user_id": "1790", "username": "ratelimit", "followers_count": 10,
                     "media_count": 1}, 200),
        ])
        with self.assertRaises(InstagramError) as caught:
            webapp.sync_one(account, client=stub)
        self.assertTrue(caught.exception.rate_limited)
        refreshed = webapp.social.account("creator", 901)
        self.assertEqual(refreshed["last_sync_status"], "FAILED")
        self.assertEqual(refreshed["status"], "CONNECTED")

    def test_competitor_instagram_http_error_is_redacted(self):
        brand_owner = webapp.accounts.create_user(
            "http-redact-brand@example.com", "password123", "brand", "HTTP Redact"
        )
        brand = webapp.market.upsert_brand(
            brand_owner["id"], brand_name="HTTP Redact", category="Tech"
        )
        webapp.social.connect(
            "brand", brand["id"], "503", "httpredact",
            "BUSINESS", "secret-token",
        )
        webapp.competitors.add(brand["id"], "http-rival")

        from app.instagram import InstagramError
        def fail(*args, **kwargs):
            raise InstagramError(
                "https://graph.instagram.com/http-rival?access_token=secret-token",
                status=400,
                code=100,
            )

        with patch.object(webapp, "fetch_public", side_effect=fail):
            result = webapp.refresh_competitors(brand["id"], client=object())
        rendered = json.dumps(result)
        attempts = webapp.competitors.compare(brand["id"])
        audit = json.dumps(attempts)
        self.assertNotIn("secret-token", rendered)
        self.assertNotIn("graph.instagram.com", rendered)
        self.assertNotIn("secret-token", audit)
        self.assertNotIn("graph.instagram.com", audit)
        self.assertIn("Instagram could not complete", rendered)

    def test_competitor_unexpected_error_is_redacted(self):
        brand_owner = webapp.accounts.create_user(
            "redact-brand@example.com", "password123", "brand", "Redact Brand"
        )
        brand = webapp.market.upsert_brand(
            brand_owner["id"], brand_name="Redact", category="Tech"
        )
        webapp.social.connect(
            "brand", brand["id"], "501", "redactbrand",
            "BUSINESS", "secret-token",
        )
        webapp.competitors.add(brand["id"], "rival-secret")

        def explode(*args, **kwargs):
            raise RuntimeError(
                "https://graph.example/secret?access_token=secret-token"
            )

        with patch.object(webapp, "fetch_public", side_effect=explode):
            result = webapp.refresh_competitors(brand["id"], client=object())

        rendered = json.dumps(result)
        self.assertNotIn("secret-token", rendered)
        self.assertNotIn("graph.example", rendered)
        self.assertIn("unexpected sync error", rendered)
        attempts = webapp.competitors.compare(brand["id"])
        self.assertTrue(attempts)

    def test_competitor_partial_failure_is_reported_per_account(self):
        brand_owner = webapp.accounts.create_user("meta-brand@example.com", "password123",
                                                  "brand", "Meta Brand")
        brand = webapp.market.upsert_brand(brand_owner["id"], brand_name="Meta",
                                           category="Tech")
        webapp.social.connect("brand", brand["id"], "500", "metabrand", "BUSINESS", "token")
        webapp.competitors.add(brand["id"], "rivalok")
        webapp.competitors.add(brand["id"], "rivalbad")
        stub = RouteStub([
            ("rivalok", {"business_discovery": {"username": "rivalok", "followers_count": 1200,
                                                "media_count": 3,
                                                "media": {"data": []}}}, 200),
            ("rivalbad", {"error": {"message": "user not found", "code": 803}}, 400),
        ])
        result = webapp.refresh_competitors(brand["id"], client=stub)
        self.assertEqual(result["updated"], 1)
        self.assertTrue(any("rivalbad" in error for error in result["errors"]))
        entries = {e["account"]["ig_username"]: e["account"]
                   for e in webapp.competitors.compare(brand["id"])}
        self.assertEqual(entries["rivalok"]["last_error"], "")
        self.assertIn("rivalbad", entries["rivalbad"]["last_error"])
        self.assertIsNotNone(entries["rivalbad"]["last_attempt_at"])

    def test_competitor_refresh_renews_expired_token_when_configured(self):
        brand_owner = webapp.accounts.create_user("refresh-brand@example.com", "password123",
                                                  "brand", "Refresh Brand")
        brand = webapp.market.upsert_brand(brand_owner["id"], brand_name="Refresh",
                                           category="Tech")
        account = webapp.social.connect(
            "brand", brand["id"], "502", "refreshbrand", "BUSINESS", "expired-token",
            expires_at=int(time.time()) - 1)
        webapp.competitors.add(brand["id"], "rivalrefresh")
        stub = RouteStub([
            ("refresh_access_token", {"access_token": "renewed-token", "expires_in": 3600}, 200),
            ("rivalrefresh", {"business_discovery": {"username": "rivalrefresh",
                                                      "followers_count": 90}}, 200),
        ])
        with patch.object(
            webapp._web(), "settings", SimpleNamespace(meta_app_secret="secret")
        ):
            result = webapp.refresh_competitors(brand["id"], client=stub)

        self.assertEqual(result["updated"], 1)
        self.assertNotIn("access_token", stub.calls[0][1])
        self.assertNotIn("access_token", stub.calls[1][1])
        self.assertEqual(
            stub.calls[0][2]["Authorization"],
            "Bearer expired-token",
        )
        self.assertEqual(
            stub.calls[1][2]["Authorization"],
            "Bearer renewed-token",
        )
        self.assertEqual(webapp.social.token(account["id"]), "renewed-token")

    def test_competitor_auth_failure_stops_and_marks_sync(self):
        brand_owner = webapp.accounts.create_user("meta-brand2@example.com", "password123",
                                                  "brand", "Meta Brand 2")
        brand = webapp.market.upsert_brand(brand_owner["id"], brand_name="Meta2",
                                           category="Tech")
        webapp.social.connect("brand", brand["id"], "501", "metabrand2",
                              "BUSINESS", "token")
        webapp.competitors.add(brand["id"], "rivalthird")
        stub = RouteStub([("rivalthird", {"error": {"message": "expired", "code": 190}}, 401)])
        result = webapp.refresh_competitors(brand["id"], client=stub)
        self.assertEqual(result["updated"], 0)
        self.assertIn("Reconnect", result["errors"][0])
        self.assertEqual(webapp.social.account("brand", brand["id"])["last_sync_status"],
                         "FAILED")
