from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from .db import (
    Migrations,
    atomic,
    connect,
    ensure_column,
    integrity_error_types,
    is_postgres,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    started_at INTEGER NOT NULL,
    UNIQUE(owner_type, owner_id)
);
CREATE TABLE IF NOT EXISTS subscription_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL UNIQUE,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'CREATED',
    payment_id TEXT,
    created_at INTEGER NOT NULL,
    verified_at INTEGER
);
CREATE TABLE IF NOT EXISTS mandates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    subscription_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    total_count INTEGER NOT NULL DEFAULT 0,
    paid_count INTEGER NOT NULL DEFAULT 0,
    current_start INTEGER,
    current_end INTEGER,
    charge_at INTEGER,
    last_event TEXT NOT NULL DEFAULT '',
    last_payment_id TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mandates_owner ON mandates(owner_type, owner_id, id);
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_counters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    feature TEXT NOT NULL,
    period TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    UNIQUE(owner_type, owner_id, feature, period)
);
"""

PLANS: dict[str, dict[str, Any]] = {
    "creator_free": {"audience": "creator", "price_inr": 0, "period_days": 0, "limits": {
        "ai_questions_per_day": 3, "instagram_accounts": 1, "campaigns": 0, "exports": 1}},
    "creator_pro": {"audience": "creator", "price_inr": 999, "period_days": 30, "limits": {
        "ai_questions_per_day": 50, "instagram_accounts": 1, "campaigns": 0, "exports": 10}},
    "creator_intelligence": {"audience": "creator", "price_inr": 1999, "period_days": 30, "limits": {
        "ai_questions_per_day": 500, "instagram_accounts": 3, "campaigns": 0, "exports": 100}},
    "brand_starter": {"audience": "brand", "price_inr": 2999, "period_days": 30, "limits": {
        "ai_questions_per_day": 20, "instagram_accounts": 1, "campaigns": 5, "exports": 10}},
    "brand_growth": {"audience": "brand", "price_inr": 9999, "period_days": 30, "limits": {
        "ai_questions_per_day": 200, "instagram_accounts": 3, "campaigns": 100, "exports": 100}},
    "brand_enterprise": {"audience": "brand", "price_inr": 0, "period_days": 0, "limits": {
        "ai_questions_per_day": 2000, "instagram_accounts": 10, "campaigns": 1000, "exports": 1000}},
}

DEFAULTS = {"creator": "creator_free", "brand": "brand_starter"}


def _upgrade_subscription_expiry(conn: Any) -> None:
    ensure_column(conn, "subscriptions", "expires_at", "INTEGER", commit=False)
    ensure_column(conn, "subscriptions", "cancelled_at", "INTEGER", commit=False)


class SubscriptionStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._db = connect(self.path)
        Migrations(self._db, "billing").run({
            1: SCHEMA,
            2: ("subscription_expiry_and_cancellation_columns_v2", _upgrade_subscription_expiry),
        })

    def current(self, owner_type: str, owner_id: int) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT plan, status, started_at, expires_at FROM subscriptions"
            " WHERE owner_type=? AND owner_id=?", (owner_type, owner_id)).fetchone()
        plan = row["plan"] if row else DEFAULTS.get(owner_type, "creator_free")
        status = row["status"] if row else "TRIAL"
        if row and row["status"] == "ACTIVE" and row["expires_at"] \
                and int(row["expires_at"]) <= int(time.time()):
            status = "EXPIRED"
        return {"plan": plan, "status": status,
                "limits": PLANS.get(plan, PLANS["creator_free"])["limits"],
                "price_inr": PLANS.get(plan, {}).get("price_inr", 0),
                "expires_at": row["expires_at"] if row else None}

    def record_order(self, order_id: str, owner_type: str, owner_id: int, plan: str,
                     amount_paise: int) -> dict[str, Any]:
        if plan not in PLANS or PLANS[plan]["audience"] != owner_type:
            raise ValueError("plan does not match account type")
        self._db.execute(
            "INSERT INTO subscription_orders(order_id, owner_type, owner_id, plan,"
            " amount_paise, status, created_at) VALUES(?,?,?,?,?, 'CREATED', ?)",
            (order_id, owner_type, owner_id, plan, int(amount_paise), int(time.time())))
        self._db.commit()
        return self.order(order_id) or {}

    def order(self, order_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM subscription_orders WHERE order_id=?",
                               (order_id,)).fetchone()
        return dict(row) if row else None

    def orders_for(self, owner_type: str, owner_id: int, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM subscription_orders WHERE owner_type=? AND owner_id=?"
            " ORDER BY id DESC LIMIT ?", (owner_type, owner_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def orders_for_admin(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM subscription_orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def mark_paid(self, order_id: str, payment_id: str) -> dict[str, Any]:
        """The only path that activates a plan. Callers must verify the payment first."""
        lock_clause = " FOR UPDATE" if is_postgres() else ""
        with self._lock, atomic(self._db, immediate=True):
            row = self._db.execute(
                "SELECT * FROM subscription_orders WHERE order_id=?" + lock_clause,
                (order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown order")
            order = dict(row)
            if order["status"] == "PAID":
                return self.current(order["owner_type"], order["owner_id"])
            self._db.execute(
                "UPDATE subscription_orders SET status='PAID', payment_id=?, verified_at=?"
                " WHERE order_id=?", (payment_id, int(time.time()), order_id))
            now = int(time.time())
            days = PLANS[order["plan"]].get("period_days") or 0
            expires_at = now + days * 86400 if days else None
            self._db.execute(
                "INSERT INTO subscriptions(owner_type, owner_id, plan, status, started_at,"
                " expires_at, cancelled_at) VALUES(?,?,?, 'ACTIVE', ?, ?, NULL)"
                " ON CONFLICT(owner_type, owner_id) DO UPDATE SET plan=excluded.plan,"
                " status='ACTIVE', started_at=excluded.started_at,"
                " expires_at=excluded.expires_at, cancelled_at=NULL",
                (order["owner_type"], order["owner_id"], order["plan"], now, expires_at),
            )
            return self.current(order["owner_type"], order["owner_id"])

    def create_mandate(self, owner_type: str, owner_id: int, plan: str,
                       subscription_id: str, total_count: int = 0,
                       status: str = "CREATED") -> dict[str, Any]:
        now = int(time.time())
        self._db.execute(
            "INSERT INTO mandates(owner_type, owner_id, plan, subscription_id, status,"
            " total_count, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (owner_type, owner_id, plan, subscription_id, status, int(total_count), now, now))
        self._db.commit()
        return self.mandate_by_subscription(subscription_id) or {}

    def mandate(self, owner_type: str, owner_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM mandates WHERE owner_type=? AND owner_id=?"
            " ORDER BY id DESC LIMIT 1", (owner_type, owner_id)).fetchone()
        return dict(row) if row else None

    def mandate_by_subscription(self, subscription_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM mandates WHERE subscription_id=?",
                               (subscription_id,)).fetchone()
        return dict(row) if row else None

    def update_mandate(self, subscription_id: str, event: str = "",
                       **fields: Any) -> dict[str, Any] | None:
        allowed = {"status", "paid_count", "current_start", "current_end", "charge_at",
                   "last_payment_id", "total_count"}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        updates["last_event"] = event
        updates["updated_at"] = int(time.time())
        columns = ", ".join(f"{name}=?" for name in updates)
        self._db.execute(f"UPDATE mandates SET {columns} WHERE subscription_id=?",
                         (*updates.values(), subscription_id))
        self._db.commit()
        return self.mandate_by_subscription(subscription_id)

    def activate_until(self, owner_type: str, owner_id: int, plan: str,
                       expires_at: int | None) -> dict[str, Any]:
        now = int(time.time())
        self._db.execute(
            "INSERT INTO subscriptions(owner_type, owner_id, plan, status, started_at,"
            " expires_at, cancelled_at) VALUES(?,?,?, 'ACTIVE', ?, ?, NULL)"
            " ON CONFLICT(owner_type, owner_id) DO UPDATE SET plan=excluded.plan,"
            " status='ACTIVE', expires_at=excluded.expires_at, cancelled_at=NULL",
            (owner_type, owner_id, plan, now, expires_at))
        self._db.commit()
        return self.current(owner_type, owner_id)

    def set_expiry(self, owner_type: str, owner_id: int, expires_at: int | None) -> None:
        self._db.execute(
            "UPDATE subscriptions SET expires_at=? WHERE owner_type=? AND owner_id=?",
            (expires_at, owner_type, owner_id))
        self._db.commit()

    def revoke(self, owner_type: str, owner_id: int) -> None:
        self._db.execute(
            "UPDATE subscriptions SET status='CANCELLED', cancelled_at=?"
            " WHERE owner_type=? AND owner_id=?", (int(time.time()), owner_type, owner_id))
        self._db.commit()

    def claim_event(self, event_id: str, provider: str = "razorpay") -> bool:
        """True the first time an event is seen; False for a replay."""
        try:
            with self._lock, atomic(self._db, immediate=True):
                self._db.execute(
                    "INSERT INTO webhook_events(event_id, provider, received_at) VALUES(?,?,?)",
                    (event_id, provider, int(time.time())))
        except integrity_error_types():
            return False
        return True

    def mark_refunded(self, order_id: str) -> None:
        lock_clause = " FOR UPDATE" if is_postgres() else ""
        with self._lock, atomic(self._db, immediate=True):
            row = self._db.execute(
                "SELECT * FROM subscription_orders WHERE order_id=?" + lock_clause,
                (order_id,),
            ).fetchone()
            self._db.execute("UPDATE subscription_orders SET status='REFUNDED' WHERE order_id=?",
                             (order_id,))
            if row:
                order = dict(row)
                self._db.execute(
                    "UPDATE subscriptions SET status='CANCELLED', cancelled_at=?"
                    " WHERE owner_type=? AND owner_id=?",
                    (int(time.time()), order["owner_type"], order["owner_id"]))

    def mark_failed(self, order_id: str, reason: str = "") -> None:
        self._db.execute(
            "UPDATE subscription_orders SET status='FAILED' WHERE order_id=? AND status!='PAID'",
            (order_id,))
        self._db.commit()

    def cancel(self, owner_type: str, owner_id: int) -> dict[str, Any]:
        now = int(time.time())
        self._db.execute(
            "UPDATE subscriptions SET status='CANCELLED', cancelled_at=?"
            " WHERE owner_type=? AND owner_id=?", (now, owner_type, owner_id))
        self._db.commit()
        return self.current(owner_type, owner_id)

    def assign(self, owner_type: str, owner_id: int, plan: str) -> dict[str, Any]:
        if plan not in PLANS:
            raise ValueError("unknown plan")
        if PLANS[plan]["audience"] != owner_type:
            raise ValueError("plan does not match account type")
        now = int(time.time())
        days = PLANS[plan].get("period_days") or 0
        expires_at = now + days * 86400 if days else None
        self._db.execute(
            "INSERT INTO subscriptions(owner_type, owner_id, plan, status, started_at, expires_at,"
            " cancelled_at) VALUES(?,?,?, 'ACTIVE', ?, ?, NULL)"
            " ON CONFLICT(owner_type, owner_id) DO UPDATE SET plan=excluded.plan,"
            " status='ACTIVE', started_at=excluded.started_at, expires_at=excluded.expires_at,"
            " cancelled_at=NULL",
            (owner_type, owner_id, plan, now, expires_at))
        self._db.commit()
        return self.current(owner_type, owner_id)

    def expire_orders(self, hours: int = 24, now: int | None = None) -> int:
        """Abandon unpaid orders so a stale checkout cannot be reused later."""
        now = now or int(time.time())
        cursor = self._db.execute(
            "UPDATE subscription_orders SET status='EXPIRED'"
            " WHERE status='CREATED' AND created_at<=?", (now - hours * 3600,))
        self._db.commit()
        return getattr(cursor, "rowcount", 0) or 0

    def expire_due_rows(self, now: int | None = None) -> list[dict[str, Any]]:
        now = now or int(time.time())
        rows = self._db.execute(
            "SELECT * FROM subscriptions WHERE status='ACTIVE'"
            " AND expires_at IS NOT NULL AND expires_at<=?", (now,)).fetchall()
        if rows:
            self._db.execute(
                "UPDATE subscriptions SET status='EXPIRED'"
                " WHERE status='ACTIVE' AND expires_at IS NOT NULL AND expires_at<=?", (now,))
            self._db.commit()
        return [dict(r) for r in rows]

    def expire_due(self, now: int | None = None) -> int:
        """Downgrade every active subscription whose paid period has ended."""
        return len(self.expire_due_rows(now))

    def renewals_due(self, within_days: int = 3, now: int | None = None) -> list[dict[str, Any]]:
        now = now or int(time.time())
        rows = self._db.execute(
            "SELECT * FROM subscriptions WHERE status='ACTIVE' AND expires_at IS NOT NULL"
            " AND expires_at<=? ORDER BY expires_at", (now + within_days * 86400,)).fetchall()
        return [dict(r) for r in rows]

    def entitlement(self, owner_type: str, owner_id: int) -> dict[str, Any]:
        """Limits actually in force. Expired or cancelled paid plans fall back to free."""
        current = self.current(owner_type, owner_id)
        if current["status"] in ("EXPIRED", "CANCELLED") and current["price_inr"] > 0:
            fallback = "creator_free" if owner_type == "creator" else "brand_starter"
            base = self.current(owner_type, owner_id)
            base = dict(base)
            base.update({"plan": fallback, "status": current["status"],
                         "limits": PLANS[fallback]["limits"],
                         "price_inr": PLANS[fallback]["price_inr"], "downgraded_from": current["plan"]})
            return base
        return current

    def used(self, owner_type: str, owner_id: int, feature: str, period: str | None = None) -> int:
        period = period or time.strftime("%Y-%m-%d")
        row = self._db.execute(
            "SELECT used FROM usage_counters WHERE owner_type=? AND owner_id=?"
            " AND feature=? AND period=?", (owner_type, owner_id, feature, period)).fetchone()
        return int(row["used"]) if row else 0

    def can_use(self, owner_type: str, owner_id: int, feature: str) -> bool:
        limit = self.entitlement(owner_type, owner_id)["limits"].get(feature)
        if limit is None:
            return False
        return self.used(owner_type, owner_id, feature) < int(limit)

    def consume(self, owner_type: str, owner_id: int, feature: str) -> bool:
        limit = self.entitlement(owner_type, owner_id)["limits"].get(feature)
        if limit is None or int(limit) <= 0:
            return False
        period = time.strftime("%Y-%m-%d")
        with self._lock, atomic(self._db, immediate=True):
            cursor = self._db.execute(
                "INSERT INTO usage_counters(owner_type, owner_id, feature, period, used)"
                " VALUES(?,?,?,?,1)"
                " ON CONFLICT(owner_type, owner_id, feature, period)"
                " DO UPDATE SET used=used+1 WHERE usage_counters.used < ?",
                (owner_type, owner_id, feature, period, int(limit)))
            return cursor.rowcount == 1
