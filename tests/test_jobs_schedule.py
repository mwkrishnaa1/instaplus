from __future__ import annotations

import tempfile
import time
import unittest
import threading
from pathlib import Path

from app import webapp
from app.billing import SubscriptionStore
from app.jobs import Scheduler


class SchedulerWakeTests(unittest.TestCase):
    def test_wake_runs_new_jobs_without_waiting_for_interval(self):
        runs = []
        ran_twice = threading.Event()

        class FakeJobs:
            def run_pending(self, handler):
                runs.append(time.monotonic())
                if len(runs) >= 2:
                    ran_twice.set()

        scheduler = Scheduler(FakeJobs(), lambda job: None, interval=60)
        scheduler.start()
        try:
            deadline = time.monotonic() + 2
            while not runs and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(runs, "scheduler did not perform its initial poll")
            scheduler.wake()
            self.assertTrue(ran_twice.wait(2), "wake did not trigger an immediate queue poll")
            self.assertLess(runs[1] - runs[0], 2)
        finally:
            scheduler.stop()


class SchedulingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        webapp.init(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        webapp.close_stores()
        cls.tmp.cleanup()

    def test_subscription_expiry_job_downgrades_entitlement(self):
        store = SubscriptionStore(Path(self.tmp.name) / "expiry.db")
        self.addCleanup(store._db.close)
        store.record_order("order_expiry_1", "creator", 42, "creator_pro", 99900)
        store.mark_paid("order_expiry_1", "pay_expiry_1")
        self.assertEqual(store.current("creator", 42)["status"], "ACTIVE")
        future = int(time.time()) + 31 * 86400
        self.assertEqual(store.expire_due(now=future), 1)
        self.assertEqual(store.current("creator", 42)["status"], "EXPIRED")
        entitlement = store.entitlement("creator", 42)
        self.assertEqual(entitlement["plan"], "creator_free")
        self.assertEqual(entitlement["downgraded_from"], "creator_pro")

    def test_expired_plan_loses_quota(self):
        store = SubscriptionStore(Path(self.tmp.name) / "quota.db")
        self.addCleanup(store._db.close)
        store.record_order("order_q", "creator", 43, "creator_pro", 99900)
        store.mark_paid("order_q", "pay_q")
        self.assertTrue(store.can_use("creator", 43, "ai_questions_per_day"))
        store.expire_due(now=int(time.time()) + 31 * 86400)
        for _ in range(3):
            store.consume("creator", 43, "ai_questions_per_day")
        self.assertFalse(store.can_use("creator", 43, "ai_questions_per_day"))

    def test_order_expiry_job(self):
        store = SubscriptionStore(Path(self.tmp.name) / "orders.db")
        self.addCleanup(store._db.close)
        store.record_order("order_stale", "creator", 44, "creator_pro", 99900)
        self.assertEqual(store.expire_orders(now=int(time.time()) + 48 * 3600), 1)
        self.assertEqual(store.order("order_stale")["status"], "EXPIRED")

    def test_daily_enqueue_includes_competitor_refresh_and_is_idempotent(self):
        brand_owner = webapp.accounts.create_user("sched-brand@example.com", "password123",
                                                  "brand", "Sched Brand")
        brand = webapp.market.upsert_brand(brand_owner["id"], brand_name="Sched",
                                           category="Beauty")
        webapp.competitors.add(brand["id"], "rivalone")
        created_first = webapp.enqueue_daily_jobs()
        self.assertGreaterEqual(created_first, 3)
        kinds = {job["kind"] for job in webapp.jobs.recent(50)}
        self.assertTrue({"refresh_competitors", "subscription_expiry", "order_expiry"} <= kinds)
        self.assertEqual(webapp.enqueue_daily_jobs(), 0)

    def test_competitor_job_fails_without_connected_account(self):
        brand_owner = webapp.accounts.create_user("noacct-brand@example.com", "password123",
                                                  "brand", "No Account")
        brand = webapp.market.upsert_brand(brand_owner["id"], brand_name="NoAccount",
                                           category="Beauty")
        webapp.competitors.add(brand["id"], "rivaltwo")
        webapp.jobs.enqueue("refresh_competitors", f"manual:{brand['id']}",
                            {"brand_id": brand["id"]})
        processed = webapp.jobs.run_pending(webapp.run_job, limit=5)
        self.assertGreaterEqual(processed, 1)
        job = [j for j in webapp.jobs.recent(20)
               if j["dedupe_key"] == f"manual:{brand['id']}"][0]
        self.assertEqual(job["status"], "PENDING")
        self.assertIn("no connected brand account", job["last_error"])
