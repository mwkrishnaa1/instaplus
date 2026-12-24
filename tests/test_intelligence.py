from __future__ import annotations

import contextlib
import os
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import webapp
from app.ai import Tools, ask
from app.billing import SubscriptionStore
from app.evidence import EvidenceStore
from app.instagram import authorize_url, exchange_code, sync_account
from app.market import MarketStore
from app.matching import match_creators, score_creator
from app.social import SocialStore, decrypt, encrypt


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, **kwargs):
        self.calls.append(("GET", url, params))
        match = max((k for k in self.routes if k in url), key=url.rfind, default=None)
        if match:
            return FakeResponse(self.routes[match])
        return FakeResponse({"error": "not found"}, 404)

    def post(self, url, data=None, **kwargs):
        self.calls.append(("POST", url, data))
        match = max((k for k in self.routes if k in url), key=url.rfind, default=None)
        if match:
            return FakeResponse(self.routes[match])
        return FakeResponse({"error": "not found"}, 404)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EvidenceStore(Path(self._tmp.name) / "e.db")

    def tearDown(self):
        self.store._db.close()
        self._tmp.cleanup()

    def test_rejects_unknown_label(self):
        with self.assertRaises(ValueError):
            self.store.record("creator", 1, "followers", 10, "MADE_UP")

    def test_change_needs_two_points(self):
        now = int(time.time())
        self.store.record("creator", 1, "followers", 100, "API_VERIFIED", now - 86400)
        self.assertIsNone(self.store.change("creator", 1, "followers"))
        self.store.record("creator", 1, "followers", 150, "API_VERIFIED", now)
        change = self.store.change("creator", 1, "followers")
        self.assertEqual(change["delta"], 50)
        self.assertEqual(change["percent"], 50.0)
        self.assertEqual(change["source_label"], "API_VERIFIED")

    def test_tenant_isolation(self):
        now = int(time.time())
        self.store.record("creator", 1, "followers", 100, "API_VERIFIED", now)
        self.store.record("creator", 2, "followers", 999, "API_VERIFIED", now)
        self.assertEqual(self.store.latest("creator", 1, "followers")["value"], 100)
        self.assertNotIn("999", str(self.store.coverage("creator", 1)))


class InstagramTests(unittest.TestCase):
    def test_authorize_url_contains_required_parts(self):
        url = authorize_url("app123", "https://x/cb", "state123", "config456")
        self.assertIn("client_id=app123", url)
        self.assertIn("state=state123", url)
        self.assertIn("config_id=config456", url)

    def test_code_exchange_error_is_raised(self):
        client = FakeClient({"access_token": {"error": "bad"}})
        from app.instagram import InstagramError
        with self.assertRaises(InstagramError):
            exchange_code(client, "a", "s", "https://x/cb", "code")

    def test_sync_records_verified_metrics(self):
        client = FakeClient({
            "graph.facebook.com/v27.0/178": {"id": "178", "username": "alpha", "followers_count": 1200},
            "/178/media": {"data": [{"id": "m1", "like_count": 10, "comments_count": 2,
                                    "timestamp": "2026-01-01T10:00:00+0000"}]},
            "/178/insights": {"data": [{"name": "reach", "values": [{"value": 300}]}]},
        })
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            store = EvidenceStore(Path(tmp) / "e.db")
            stack.callback(store._db.close)
            result = sync_account(client, "token", store, "creator", 1, "178")
            self.assertEqual(result["metrics"]["followers"], 1200)
            self.assertEqual(result["metrics"]["reach"], 300)
            self.assertEqual(store.latest("creator", 1, "followers")["source_label"], "API_VERIFIED")
            self.assertEqual(len(store.media("creator", 1)), 1)


class AiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.evidence = EvidenceStore(base / "e.db")
        self.market = MarketStore(base / "m.db")

    def tearDown(self):
        self.evidence._db.close()
        self.market._db.close()
        self._tmp.cleanup()

    def test_no_data_is_stated_not_invented(self):
        result = ask("how is my growth", "creator", Tools(self.evidence, self.market, "creator", 1))
        self.assertEqual(result["mode"], "rules")
        self.assertIn("no authorised data", result["answer"].lower())

    def test_growth_answer_cites_source(self):
        now = int(time.time())
        self.evidence.record("creator", 1, "followers", 1000, "API_VERIFIED", now - 86400)
        self.evidence.record("creator", 1, "followers", 1100, "API_VERIFIED", now)
        result = ask("how are my followers", "creator",
                     Tools(self.evidence, self.market, "creator", 1))
        self.assertIn("API_VERIFIED", result["answer"])
        self.assertIn("not a proven cause", result["answer"])

    def test_creator_cannot_read_other_creator(self):
        now = int(time.time())
        self.evidence.record("creator", 2, "followers", 5000, "API_VERIFIED", now - 60)
        self.evidence.record("creator", 2, "followers", 9000, "API_VERIFIED", now)
        result = ask("followers", "creator", Tools(self.evidence, self.market, "creator", 1))
        self.assertNotIn("9,000", result["answer"])


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.evidence = EvidenceStore(base / "e.db")
        self.market = MarketStore(base / "m.db")

    def tearDown(self):
        self.evidence._db.close()
        self.market._db.close()
        self._tmp.cleanup()

    def test_scores_are_explained_and_bounded(self):
        creator = self.market.upsert_creator(1, ig_username="alpha", display_name="A",
                                             category="Beauty", location="Pune",
                                             followers=20000, engagement_rate=4.0)
        brand = self.market.upsert_brand(2, brand_name="B", category="Beauty", location="Pune")
        result = score_creator(creator, brand, None, self.evidence)
        self.assertGreaterEqual(result["score"], 0)
        self.assertLessEqual(result["score"], 100)
        self.assertEqual(len(result["parts"]), 8)
        self.assertEqual(result["method"], "rule_based_v2")
        self.assertTrue(all("reason" in part for part in result["parts"]))
        self.assertEqual(result["confidence"], "low")

    def test_verified_creator_ranks_higher(self):
        now = int(time.time())
        for idx, followers in ((1, 10000), (2, 10000)):
            self.market.upsert_creator(idx, ig_username=f"c{idx}", display_name=f"C{idx}",
                                       category="Beauty", followers=followers,
                                       engagement_rate=3.0)
        for metric in ("followers", "reach", "engagement_rate"):
            self.evidence.record("creator", 1, metric, 100, "API_VERIFIED", now)
        brand = self.market.upsert_brand(3, brand_name="B", category="Beauty")
        matches = match_creators(self.market, self.evidence, brand)
        self.assertEqual(matches[0]["creator_id"], 1)
        self.assertEqual(matches[0]["confidence"], "high")


class BillingTests(unittest.TestCase):
    def test_free_plan_limit(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            store = SubscriptionStore(Path(tmp) / "b.db")
            stack.callback(store._db.close)
            self.assertEqual(store.current("creator", 1)["plan"], "creator_free")
            results = [store.consume("creator", 1, "ai_questions_per_day") for _ in range(4)]
            self.assertEqual(results, [True, True, True, False])

    def test_plan_must_match_role(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            store = SubscriptionStore(Path(tmp) / "b.db")
            stack.callback(store._db.close)
            with self.assertRaises(ValueError):
                store.assign("creator", 1, "brand_growth")


class SocialTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_key = os.environ.get("META_TOKEN_ENCRYPTION_KEY")
        os.environ["META_TOKEN_ENCRYPTION_KEY"] = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="

    def tearDown(self) -> None:
        if self._old_key is None:
            os.environ.pop("META_TOKEN_ENCRYPTION_KEY", None)
        else:
            os.environ["META_TOKEN_ENCRYPTION_KEY"] = self._old_key

    def test_tokens_are_encrypted_and_revoked(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            store = SocialStore(Path(tmp) / "s.db")
            stack.callback(store._db.close)
            account = store.connect("creator", 1, "ig1", "alpha", "CREATOR", "secret-token")
            stored = store._db.execute(
                "SELECT ciphertext FROM oauth_tokens WHERE account_id=?",
                (account["id"],)).fetchone()["ciphertext"]
            self.assertNotIn("secret-token", stored)
            self.assertEqual(store.token(account["id"]), "secret-token")
            self.assertTrue(store.disconnect("creator", 1))
            self.assertIsNone(store.token(account["id"]))

    def test_encryption_roundtrip(self):
        self.assertEqual(decrypt(encrypt("abc")), "abc")


class IntelligenceHttpTests(unittest.TestCase):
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
        import re
        token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        response = client.post("/signup", data={"name": email, "email": email,
                                                "password": "password123", "role": role,
                                                "csrf": token}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        return client

    def _csrf(self, client, path):
        import re
        return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)

    def test_creator_pages_render(self):
        client = self._signup("creator-intel@example.com", "creator")
        page = client.get("/app/creator/profile").text
        token = self._csrf(client, "/app/creator/profile")
        client.post("/app/creator/profile", data={
            "ig_username": "alpha", "display_name": "Alpha", "category": "Beauty",
            "followers": "1000", "engagement_rate": "2.5", "csrf": token},
            follow_redirects=False)
        for path in ("/app/", "/app/instagram", "/app/ai", "/app/growth", "/app/subscription"):
            self.assertEqual(client.get(path).status_code, 200, path)
        self.assertEqual(client.get("/app/matches", follow_redirects=False).status_code, 303)

    def test_ai_question_uses_rules_and_records_usage(self):
        client = self._signup("creator-ai@example.com", "creator")
        token = self._csrf(client, "/app/creator/profile")
        client.post("/app/creator/profile", data={
            "ig_username": "beta", "display_name": "Beta", "category": "Tech",
            "followers": "500", "csrf": token}, follow_redirects=False)
        page = client.get("/app/ai").text
        import re
        csrf_token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        response = client.post("/app/ai", data={"question": "how is my growth",
                                                "csrf": csrf_token})
        self.assertEqual(response.status_code, 200)
        self.assertIn("rules", response.text)
        self.assertIn("no authorised data", response.text.lower())

    def test_brand_matches_page(self):
        client = self._signup("brand-intel@example.com", "brand")
        token = self._csrf(client, "/app/brand/profile")
        client.post("/app/brand/profile", data={"brand_name": "Acme", "category": "Beauty",
                                                "csrf": token}, follow_redirects=False)
        response = client.get("/app/matches")
        self.assertEqual(response.status_code, 200)
        self.assertIn("AI creator matches", response.text)

    def test_instagram_page_without_configuration_explains_itself(self):
        client = self._signup("creator-ig@example.com", "creator")
        token = self._csrf(client, "/app/creator/profile")
        client.post("/app/creator/profile", data={
            "ig_username": "gamma", "display_name": "Gamma", "category": "Travel",
            "followers": "800", "csrf": token}, follow_redirects=False)
        response = client.get("/app/instagram")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Instagram", response.text)
