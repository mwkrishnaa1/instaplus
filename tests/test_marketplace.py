from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import webapp
from app.accounts import AccountStore
from app.market import MarketStore


def csrf(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "csrf token missing from page"
    return match.group(1)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.accounts = AccountStore(Path(self._tmp.name) / "accounts.db")
        self.market = MarketStore(Path(self._tmp.name) / "market.db")

    def tearDown(self) -> None:
        self.market.close()
        self.accounts.close()
        self._tmp.cleanup()

    def test_password_is_hashed_and_authenticates(self) -> None:
        user = self.accounts.create_user("a@example.com", "password123", "creator", "A")
        self.assertNotIn("password123", user["password_hash"])
        self.assertIsNotNone(self.accounts.authenticate("A@example.com", "password123"))
        self.assertIsNone(self.accounts.authenticate("a@example.com", "wrong-pass"))

    def test_duplicate_email_and_weak_password_rejected(self) -> None:
        self.accounts.create_user("a@example.com", "password123", "creator", "A")
        with self.assertRaises(ValueError):
            self.accounts.create_user("a@example.com", "password123", "creator", "B")
        with self.assertRaises(ValueError):
            self.accounts.create_user("b@example.com", "short", "creator", "B")

    def test_session_expires_and_logout(self) -> None:
        user = self.accounts.create_user("a@example.com", "password123", "creator", "A")
        token = self.accounts.create_session(user["id"], ttl=-1)
        self.assertIsNone(self.accounts.session_user(token))
        live = self.accounts.create_session(user["id"])
        self.assertIsNotNone(self.accounts.session_user(live))
        self.accounts.delete_session(live)
        self.assertIsNone(self.accounts.session_user(live))

    def test_search_filters_and_sort(self) -> None:
        self.accounts.create_user("a@example.com", "password123", "creator", "A")
        self.accounts.create_user("b@example.com", "password123", "creator", "B")
        a = self.market.upsert_creator(1, ig_username="alpha", display_name="Alpha",
                                       category="Beauty", location="Hyderabad", followers=5000,
                                       engagement_rate=4.2)
        self.market.upsert_creator(2, ig_username="beta", display_name="Beta", category="Tech",
                                   location="Pune", followers=90000, engagement_rate=1.1)
        self.assertEqual([r["ig_username"] for r in self.market.search_creators(category="Beauty")], ["alpha"])
        self.assertEqual([r["ig_username"] for r in self.market.search_creators(location="Pune")], ["beta"])
        self.assertEqual([r["ig_username"] for r in self.market.search_creators(min_followers=10000)], ["beta"])
        self.assertEqual([r["ig_username"] for r in self.market.search_creators(sort="engagement")][0], "alpha")
        self.assertEqual(a["ig_username"], "alpha")

    def test_payment_state_machine(self) -> None:
        state = self.market.payment_state(10000, [])
        self.assertEqual(state["state"], "PENDING")
        rows = [{"amount_cents": 3000, "kind": "advance", "status": "ADVANCE_PAID"}]
        self.assertEqual(self.market.payment_state(10000, rows)["state"], "ADVANCE_PAID")
        rows.append({"amount_cents": 7000, "kind": "balance", "status": "PAID"})
        state = self.market.payment_state(10000, rows)
        self.assertEqual(state["state"], "PAID")
        self.assertEqual(state["pending_cents"], 0)
        rows.append({"amount_cents": 2000, "kind": "refund", "status": "REFUNDED"})
        self.assertEqual(self.market.payment_state(10000, rows)["state"], "PARTIALLY_PAID")

    def test_payment_cannot_exceed_agreed_amount(self) -> None:
        self.accounts.create_user("b@example.com", "password123", "brand", "B")
        self.accounts.create_user("c@example.com", "password123", "creator", "C")
        brand = self.market.upsert_brand(1, brand_name="Brand")
        creator = self.market.upsert_creator(2, ig_username="alpha", display_name="Alpha",
                                             category="Beauty", followers=1000)
        campaign = self.market.create_campaign(brand["id"], title="T", description="D",
                                               category="Beauty", budget_cents=100000,
                                               deliverables="1 reel", starts_at="2026-01-01",
                                               ends_at="2026-02-01")
        application = self.market.apply(campaign["id"], creator["id"], "hi")
        self.market.decide_application(application["id"], "ACCEPTED", 10000)
        collab = self.market.collaborations_for_creator(creator["id"])[0]

        with self.assertRaises(ValueError):
            self.market.add_payment(collab["id"], 0, "advance", "PAID")
        self.market.add_payment(collab["id"], 6000, "advance", "PAID")
        with self.assertRaises(ValueError):
            self.market.add_payment(collab["id"], 5000, "balance", "PAID")
        self.assertEqual(len(self.market.payments(collab["id"])), 1)
        self.market.add_payment(collab["id"], 4000, "balance", "PAID")
        summary = self.market.payment_state(collab["agreed_cents"],
                                            self.market.payments(collab["id"]))
        self.assertEqual(summary["state"], "PAID")

    def test_accepting_application_creates_collaboration_once(self) -> None:
        self.accounts.create_user("b@example.com", "password123", "brand", "B")
        self.accounts.create_user("c@example.com", "password123", "creator", "C")
        brand = self.market.upsert_brand(1, brand_name="Brand")
        creator = self.market.upsert_creator(2, ig_username="alpha", display_name="Alpha",
                                             category="Beauty", followers=1000)
        campaign = self.market.create_campaign(brand["id"], title="T", description="D",
                                               category="Beauty", budget_cents=100000,
                                               deliverables="1 reel", starts_at="2026-01-01",
                                               ends_at="2026-02-01")
        application = self.market.apply(campaign["id"], creator["id"], "hi")
        self.market.decide_application(application["id"], "ACCEPTED", 50000)
        self.market.decide_application(application["id"], "ACCEPTED", 50000)
        collabs = self.market.collaborations_for_creator(creator["id"])
        self.assertEqual(len(collabs), 1)
        self.assertEqual(collabs[0]["agreed_cents"], 50000)


class HttpFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        webapp.init(Path(cls._tmp.name))
        cls.client = TestClient(webapp._web().app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        webapp.close_stores()
        cls._tmp.cleanup()

    def _signup(self, client: TestClient, email: str, role: str) -> None:
        page = client.get(f"/signup?role={role}").text
        response = client.post("/signup", data={"name": email.split("@")[0], "email": email,
                                                "password": "password123", "role": role,
                                                "csrf": csrf(page)}, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text[:300])

    def _post(self, client: TestClient, path: str, page: str, data: dict[str, str]):
        return client.post(path, data={**data, "csrf": csrf(client.get(page).text)},
                           follow_redirects=False)

    def test_brand_campaign_creator_application_and_payment(self) -> None:
        brand_client = TestClient(webapp._web().app)
        creator_client = TestClient(webapp._web().app)
        self._signup(brand_client, "brand@example.com", "brand")
        self._signup(creator_client, "creator@example.com", "creator")

        self._post(brand_client, "/app/brand/profile", "/app/brand/profile",
                   {"brand_name": "Acme", "category": "Beauty"})
        self._post(creator_client, "/app/creator/profile", "/app/creator/profile",
                   {"ig_username": "alpha", "display_name": "Alpha", "category": "Beauty",
                    "location": "Hyderabad", "followers": "5000", "engagement_rate": "4.2"})
        self._post(brand_client, "/app/campaigns/new", "/app/campaigns/new",
                   {"title": "Launch", "description": "Reel", "category": "Beauty",
                    "budget": "5000", "currency": "INR", "deliverables": "1 reel",
                    "starts_at": "2026-02-01", "ends_at": "2026-02-28"})

        campaign = webapp.market.open_campaigns()[0]
        self._post(creator_client, f"/app/campaigns/{campaign['id']}/apply",
                   f"/app/campaigns/{campaign['id']}", {"message": "pick me"})
        application = webapp.market.applications_for_campaign(campaign["id"])[0]
        self.assertEqual(application["status"], "PENDING")

        self._post(brand_client, f"/app/applications/{application['id']}/decide",
                   f"/app/campaigns/{campaign['id']}",
                   {"decision": "ACCEPTED", "agreed": "4500"})
        collabs = webapp.market.collaborations_for_creator(application["creator_id"])
        self.assertEqual(len(collabs), 1)
        collab = collabs[0]
        self.assertEqual(collab["agreed_cents"], 450000)

        self._post(brand_client, f"/app/collaborations/{collab['id']}/payment",
                   f"/app/collaborations/{collab['id']}",
                   {"amount": "4500", "kind": "balance", "status": "PAID"})
        state = webapp.market.payment_state(
            collab["agreed_cents"], webapp.market.payments(collab["id"]))
        self.assertEqual(state["state"], "PAID")

        self.assertEqual(creator_client.get(f"/app/collaborations/{collab['id']}").status_code, 200)
        self.assertEqual(creator_client.get("/app/analytics", follow_redirects=False).status_code, 303)


    def test_brand_cannot_modify_another_brands_collaboration(self) -> None:
        owner = TestClient(webapp._web().app)
        outsider = TestClient(webapp._web().app)
        creator = TestClient(webapp._web().app)
        self._signup(owner, "owner-security@example.com", "brand")
        self._signup(outsider, "outsider-security@example.com", "brand")
        self._signup(creator, "creator-security@example.com", "creator")

        self._post(owner, "/app/brand/profile", "/app/brand/profile",
                   {"brand_name": "Owner", "category": "Beauty"})
        self._post(outsider, "/app/brand/profile", "/app/brand/profile",
                   {"brand_name": "Outsider", "category": "Beauty"})
        self._post(creator, "/app/creator/profile", "/app/creator/profile",
                   {"ig_username": "security_creator", "display_name": "Creator",
                    "category": "Beauty", "followers": "1000"})

        owner_user = webapp.accounts.authenticate("owner-security@example.com", "password123")
        owner_brand = webapp.market.brand_by_user(owner_user["id"])
        creator_user = webapp.accounts.authenticate("creator-security@example.com", "password123")
        creator_profile = webapp.market.creator_by_user(creator_user["id"])
        campaign = webapp.market.create_campaign(
            owner_brand["id"], title="Security test", description="Test",
            category="Beauty", budget_cents=100000, deliverables="1 reel",
            starts_at="2026-01-01", ends_at="2026-02-01")
        application = webapp.market.apply(campaign["id"], creator_profile["id"], "test")
        webapp.market.decide_application(application["id"], "ACCEPTED", 50000)
        collab = webapp.market.collaborations_for_creator(creator_profile["id"])[0]
        webapp.market.add_deliverable(collab["id"], "reel", "https://example.com/reel")
        deliverable = webapp.market.deliverables(collab["id"])[0]

        outsider_approve = self._post(
            outsider, f"/app/deliverables/{deliverable['id']}/approve",
            "/app/brand/profile", {})
        outsider_attribution = self._post(
            outsider, f"/app/collaborations/{collab['id']}/attribution",
            "/app/brand/profile", {"followers": "999"})
        self.assertEqual(outsider_approve.status_code, 303)
        self.assertEqual(outsider_attribution.status_code, 303)
        self.assertNotEqual(webapp.market.deliverables(collab["id"])[0]["status"], "APPROVED")
        self.assertNotEqual(webapp.market.collaboration(collab["id"])["attributed_followers"], 999)

        self._post(owner, f"/app/deliverables/{deliverable['id']}/approve",
                   "/app/brand/profile", {})
        self._post(owner, f"/app/collaborations/{collab['id']}/attribution",
                   "/app/brand/profile", {"followers": "999"})
        self.assertEqual(webapp.market.deliverables(collab["id"])[0]["status"], "APPROVED")
        self.assertEqual(webapp.market.collaboration(collab["id"])["attributed_followers"], 999)

    def test_csrf_rejected(self) -> None:
        client = TestClient(webapp._web().app)
        client.get("/signup")
        response = client.post("/signup", data={"name": "x", "email": "x@example.com",
                                                "password": "password123", "role": "creator",
                                                "csrf": "wrong"}, follow_redirects=False)
        self.assertEqual(response.status_code, 400)

    def test_creator_cannot_open_another_collaboration(self) -> None:
        outsider = TestClient(webapp._web().app)
        self._signup(outsider, "outsider@example.com", "creator")
        collab_id = webapp.market.collaborations_for_creator(
            webapp.market.creator_by_user(1)["id"] if False else 1)[0]["id"]
        response = outsider.get(f"/app/collaborations/{collab_id}", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
