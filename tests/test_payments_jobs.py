from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import payments_gateway as gateway
from app import webapp
from app.billing import SubscriptionStore
from app.jobs import JobsStore


class GatewaySignatureTests(unittest.TestCase):
    def setUp(self):
        self._old = {k: os.environ.get(k) for k in
                     ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET")}
        os.environ.update({"RAZORPAY_KEY_ID": "rzp_test_key",
                           "RAZORPAY_KEY_SECRET": "rzp_test_secret",
                           "RAZORPAY_WEBHOOK_SECRET": "whsec_test"})

    def tearDown(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_checkout_signature_roundtrip(self):
        import hashlib
        import hmac
        sig = hmac.new(b"rzp_test_secret", b"order_1|pay_1", hashlib.sha256).hexdigest()
        self.assertTrue(gateway.verify_checkout("order_1", "pay_1", sig))
        self.assertFalse(gateway.verify_checkout("order_1", "pay_1", "0" * 64))
        self.assertFalse(gateway.verify_checkout("order_2", "pay_1", sig))

    def test_webhook_signature_required(self):
        body = b'{"event":"payment.captured"}'
        self.assertTrue(gateway.verify_webhook(body, gateway.sign(body, "whsec_test")))
        self.assertFalse(gateway.verify_webhook(body, "bad"))
        os.environ.pop("RAZORPAY_WEBHOOK_SECRET")
        self.assertFalse(gateway.verify_webhook(body, "anything"))

    def test_create_order_uses_gateway(self):
        class Response:
            status_code = 200

            def json(self):
                return {"id": "order_abc", "amount": 99900}

        class Client:
            def __init__(self):
                self.calls = []

            def post(self, url, json=None, auth=None):
                self.calls.append((url, json, auth))
                return Response()

        client = Client()
        order = gateway.create_order(99900, "receipt", {"plan": "creator_pro"}, client=client)
        self.assertEqual(order["id"], "order_abc")
        self.assertEqual(client.calls[0][1]["currency"], "INR")


class ActivationTests(unittest.TestCase):
    def test_only_mark_paid_activates(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            store = SubscriptionStore(Path(tmp) / "b.db")
            stack.callback(store._db.close)
            store.record_order("order_1", "creator", 1, "creator_pro", 99900)
            self.assertEqual(store.current("creator", 1)["plan"], "creator_free")
            store.mark_failed("order_1")
            self.assertEqual(store.current("creator", 1)["plan"], "creator_free")
            store.mark_paid("order_1", "pay_1")
            self.assertEqual(store.current("creator", 1)["plan"], "creator_pro")
            self.assertEqual(store.order("order_1")["payment_id"], "pay_1")

    def test_usage_limit_is_enforced_by_atomic_increment(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SubscriptionStore(Path(tmp) / "usage.db")
            try:
                results = [
                    store.consume("creator", 1, "ai_questions_per_day")
                    for _ in range(4)
                ]
                self.assertEqual(results, [True, True, True, False])
                self.assertEqual(store.used("creator", 1, "ai_questions_per_day"), 3)
            finally:
                store._db.close()


class JobsTests(unittest.TestCase):
    def test_dedupe_retry_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            jobs = JobsStore(Path(tmp) / "j.db")
            stack.callback(jobs._db.close)
            self.assertTrue(jobs.enqueue("sync_account", "sync:1:2026-12-08"))
            self.assertFalse(jobs.enqueue("sync_account", "sync:1:2026-12-08"))
            calls = {"n": 0}

            def boom(job):
                calls["n"] += 1
                raise RuntimeError("instagram down")

            jobs.run_pending(boom)
            job = jobs.recent()[0]
            self.assertEqual(job["status"], "PENDING")
            self.assertEqual(job["attempts"], 1)
            self.assertIn("instagram down", job["last_error"])

    def test_retry_exhaustion_marks_failed(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            jobs = JobsStore(Path(tmp) / "j.db")
            stack.callback(jobs._db.close)
            jobs.enqueue("sync_account", "sync:2:2026-12-08")
            later = int(time.time()) + 7200
            for _ in range(3):
                job = jobs.claim(now=later)
                if job is None:
                    break
                jobs.finish(job["id"], False, "boom")
            self.assertEqual(jobs.recent()[0]["status"], "FAILED")

    def test_claim_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            jobs = JobsStore(Path(tmp) / "j.db")
            stack.callback(jobs._db.close)
            jobs.enqueue("sync_account", "sync:3:2026-12-08")
            first = jobs.claim()
            second = jobs.claim()
            self.assertIsNotNone(first)
            self.assertIsNone(second)


class PaymentHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        webapp.init(Path(cls._tmp.name))
        cls._env = {k: os.environ.get(k) for k in
                    ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET")}

    @classmethod
    def tearDownClass(cls):
        for key, value in cls._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        webapp.close_stores()
        cls._tmp.cleanup()

    def _signup(self, email, role):
        client = TestClient(webapp._web().app)
        self.addCleanup(client.close)
        page = client.get(f"/signup?role={role}").text
        token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        client.post("/signup", data={"name": email, "email": email, "password": "password123",
                                     "role": role, "csrf": token}, follow_redirects=False)
        return client

    def _csrf(self, client, path):
        return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)

    def test_self_upgrade_without_payment_is_refused(self):
        for key in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"):
            os.environ.pop(key, None)
        client = self._signup("upgrade@example.com", "creator")
        token = self._csrf(client, "/app/creator/profile")
        client.post("/app/creator/profile", data={"ig_username": "up", "display_name": "Up",
                                                  "category": "Tech", "followers": "100",
                                                  "csrf": token}, follow_redirects=False)
        csrf = self._csrf(client, "/app/subscription")
        response = client.post("/app/subscription", data={"plan": "creator_pro", "csrf": csrf})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Payments are not configured", response.text)
        self.assertEqual(webapp.billing.current("creator", 1)["plan"], "creator_free")

    def test_webhook_activates_after_verified_payment(self):
        os.environ.update({"RAZORPAY_KEY_ID": "k", "RAZORPAY_KEY_SECRET": "s",
                           "RAZORPAY_WEBHOOK_SECRET": "whsec"})
        client = self._signup("hook@example.com", "creator")
        token = self._csrf(client, "/app/creator/profile")
        client.post("/app/creator/profile", data={"ig_username": "hook", "display_name": "H",
                                                  "category": "Tech", "followers": "100",
                                                  "csrf": token}, follow_redirects=False)
        creator = webapp.market.creator_by_user(webapp.accounts.by_email("hook@example.com")["id"])
        webapp.billing.record_order("order_hook", "creator", creator["id"], "creator_pro", 99900)
        body = json.dumps({"event": "payment.captured",
                           "payload": {"payment": {"entity": {"id": "pay_hook",
                                                              "order_id": "order_hook"}}}}).encode()
        bad = client.post("/webhooks/razorpay", content=body,
                          headers={"X-Razorpay-Signature": "deadbeef"})
        self.assertEqual(bad.status_code, 400)
        good = client.post("/webhooks/razorpay", content=body,
                           headers={"X-Razorpay-Signature": gateway.sign(body, "whsec")})
        self.assertEqual(good.status_code, 200)
        self.assertEqual(webapp.billing.current("creator", creator["id"])["plan"], "creator_pro")

    def test_oauth_state_from_another_account_is_rejected(self):
        client = self._signup("state@example.com", "creator")
        token = self._csrf(client, "/app/creator/profile")
        client.post("/app/creator/profile", data={"ig_username": "st", "display_name": "S",
                                                  "category": "Tech", "followers": "100",
                                                  "csrf": token}, follow_redirects=False)
        foreign = webapp.social.start_state("creator", 9999)
        response = client.get(f"/app/instagram/callback?code=abc&state={foreign}")
        self.assertEqual(response.status_code, 403)
        self.assertIn("different account", response.text)
