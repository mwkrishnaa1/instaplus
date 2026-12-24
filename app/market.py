from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .db import Migrations, atomic, connect, integrity_error_types, is_postgres

SCHEMA = """
CREATE TABLE IF NOT EXISTS creator_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    ig_username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    category TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    followers INTEGER NOT NULL DEFAULT 0,
    engagement_rate REAL NOT NULL DEFAULT 0,
    bio TEXT NOT NULL DEFAULT '',
    portfolio_url TEXT NOT NULL DEFAULT '',
    source_label TEXT NOT NULL DEFAULT 'CREATOR_REPORTED',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_creator_category ON creator_profiles(category);
CREATE INDEX IF NOT EXISTS idx_creator_followers ON creator_profiles(followers);
CREATE TABLE IF NOT EXISTS brand_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    brand_name TEXT NOT NULL,
    website TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    about TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS creator_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_id INTEGER NOT NULL REFERENCES creator_profiles(id) ON DELETE CASCADE,
    captured_at INTEGER NOT NULL,
    followers INTEGER NOT NULL,
    source_label TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap_creator ON creator_snapshots(creator_id, captured_at);
CREATE TABLE IF NOT EXISTS brand_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id INTEGER NOT NULL REFERENCES brand_profiles(id) ON DELETE CASCADE,
    captured_at INTEGER NOT NULL,
    followers INTEGER NOT NULL,
    source_label TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bsnap_brand ON brand_snapshots(brand_id, captured_at);
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id INTEGER NOT NULL REFERENCES brand_profiles(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    category TEXT NOT NULL,
    budget_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    deliverables TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_campaign_brand ON campaigns(brand_id);
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    creator_id INTEGER NOT NULL REFERENCES creator_profiles(id) ON DELETE CASCADE,
    message TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at INTEGER NOT NULL,
    UNIQUE(campaign_id, creator_id)
);
CREATE TABLE IF NOT EXISTS collaborations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    creator_id INTEGER NOT NULL REFERENCES creator_profiles(id) ON DELETE CASCADE,
    agreed_cents INTEGER NOT NULL DEFAULT 0,
    attributed_followers INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    started_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(campaign_id, creator_id)
);
CREATE TABLE IF NOT EXISTS deliverables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collaboration_id INTEGER NOT NULL REFERENCES collaborations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SUBMITTED',
    submitted_at INTEGER NOT NULL,
    approved_at INTEGER
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collaboration_id INTEGER NOT NULL REFERENCES collaborations(id) ON DELETE CASCADE,
    amount_cents INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    proof_url TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    paid_at INTEGER,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS shortlists (
    brand_id INTEGER NOT NULL REFERENCES brand_profiles(id) ON DELETE CASCADE,
    creator_id INTEGER NOT NULL REFERENCES creator_profiles(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (brand_id, creator_id)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER,
    action TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id INTEGER,
    meta TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
"""

PAYMENT_KINDS = ("advance", "balance", "refund")
PAYMENT_STATES = ("PENDING", "ADVANCE_PAID", "PARTIALLY_PAID", "PAID", "CANCELLED", "REFUNDED")


def _row(row: Any | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class MarketStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(self.path)
        schema = SCHEMA if is_postgres() else SCHEMA.replace(
            " REFERENCES users(id) ON DELETE CASCADE", ""
        )
        Migrations(self._db, "market").run({1: schema})

    def creator_by_user(self, user_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT * FROM creator_profiles WHERE user_id=?", (user_id,)).fetchone())

    def creator(self, creator_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT * FROM creator_profiles WHERE id=?", (creator_id,)).fetchone())

    def upsert_creator(self, user_id: int, **fields: Any) -> dict[str, Any]:
        now = int(time.time())
        values = {
            "ig_username": fields["ig_username"].strip().lstrip("@"),
            "display_name": fields["display_name"].strip(),
            "category": fields["category"].strip(),
            "location": fields.get("location", "").strip(),
            "followers": int(fields.get("followers") or 0),
            "engagement_rate": float(fields.get("engagement_rate") or 0),
            "bio": fields.get("bio", "").strip(),
            "portfolio_url": fields.get("portfolio_url", "").strip(),
            "source_label": fields.get("source_label", "CREATOR_REPORTED"),
        }
        with self._lock:
            self._db.execute(
                "INSERT INTO creator_profiles(user_id, ig_username, display_name, category, location,"
                " followers, engagement_rate, bio, portfolio_url, source_label, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(user_id) DO UPDATE SET ig_username=excluded.ig_username,"
                " display_name=excluded.display_name, category=excluded.category,"
                " location=excluded.location, followers=excluded.followers,"
                " engagement_rate=excluded.engagement_rate, bio=excluded.bio,"
                " portfolio_url=excluded.portfolio_url, source_label=excluded.source_label,"
                " updated_at=excluded.updated_at",
                (user_id, values["ig_username"], values["display_name"], values["category"],
                 values["location"], values["followers"], values["engagement_rate"],
                 values["bio"], values["portfolio_url"], values["source_label"], now, now),
            )
            self._db.commit()
        return self.creator_by_user(user_id)  # type: ignore[return-value]

    def brand_by_user(self, user_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT * FROM brand_profiles WHERE user_id=?", (user_id,)).fetchone())

    def brand(self, brand_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT * FROM brand_profiles WHERE id=?", (brand_id,)).fetchone())

    def upsert_brand(self, user_id: int, **fields: Any) -> dict[str, Any]:
        with self._lock:
            self._db.execute(
                "INSERT INTO brand_profiles(user_id, brand_name, website, category, about, created_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET"
                " brand_name=excluded.brand_name, website=excluded.website,"
                " category=excluded.category, about=excluded.about",
                (user_id, fields["brand_name"].strip(), fields.get("website", "").strip(),
                 fields.get("category", "").strip(), fields.get("about", "").strip(),
                 int(time.time())),
            )
            self._db.commit()
        return self.brand_by_user(user_id)  # type: ignore[return-value]

    def search_creators(self, category: str = "", location: str = "", q: str = "",
                        min_followers: int = 0, max_followers: int = 0,
                        sort: str = "followers") -> list[dict[str, Any]]:
        sql = "SELECT * FROM creator_profiles WHERE 1=1"
        args: list[Any] = []
        if category:
            sql += " AND category=?"; args.append(category)
        if location:
            sql += " AND location LIKE ?"; args.append(f"%{location}%")
        if q:
            sql += " AND (ig_username LIKE ? OR display_name LIKE ?)"
            args += [f"%{q}%", f"%{q}%"]
        if min_followers:
            sql += " AND followers >= ?"; args.append(min_followers)
        if max_followers:
            sql += " AND followers <= ?"; args.append(max_followers)
        order = {
            "engagement": "engagement_rate DESC",
            "recent": "updated_at DESC",
            "followers": "followers DESC",
        }.get(sort, "followers DESC")
        sql += f" ORDER BY {order} LIMIT 60"
        return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def categories(self) -> list[str]:
        return [r["category"] for r in self._db.execute(
            "SELECT DISTINCT category FROM creator_profiles ORDER BY category").fetchall()]

    def add_snapshot(self, table: str, owner_id: int, followers: int,
                     source_label: str, captured_at: int | None = None) -> None:
        if table not in ("creator_snapshots", "brand_snapshots"):
            raise ValueError("unknown snapshot table")
        column = "creator_id" if table == "creator_snapshots" else "brand_id"
        with self._lock:
            self._db.execute(
                f"INSERT INTO {table}({column}, captured_at, followers, source_label)"
                " VALUES(?,?,?,?)",
                (owner_id, captured_at or int(time.time()), followers, source_label),
            )
            self._db.commit()

    def series(self, table: str, owner_id: int, days: int = 365) -> list[dict[str, Any]]:
        column = "creator_id" if table == "creator_snapshots" else "brand_id"
        since = int(time.time()) - days * 86400
        return [dict(r) for r in self._db.execute(
            f"SELECT captured_at, followers, source_label FROM {table}"
            f" WHERE {column}=? AND captured_at >= ? ORDER BY captured_at",
            (owner_id, since)).fetchall()]

    def create_campaign(self, brand_id: int, **fields: Any) -> dict[str, Any]:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO campaigns(brand_id, title, description, category, budget_cents,"
                " currency, deliverables, starts_at, ends_at, status, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?, 'OPEN', ?)",
                (brand_id, fields["title"].strip(), fields["description"].strip(),
                 fields["category"].strip(), int(fields["budget_cents"]),
                 fields.get("currency", "INR"), fields["deliverables"].strip(),
                 fields["starts_at"], fields["ends_at"], int(time.time())),
            )
            self._db.commit()
        return self.campaign(cur.lastrowid)  # type: ignore[return-value]

    def campaign(self, campaign_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT c.*, b.brand_name FROM campaigns c JOIN brand_profiles b ON b.id=c.brand_id"
            " WHERE c.id=?", (campaign_id,)).fetchone())

    def campaigns_for_brand(self, brand_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM campaigns WHERE brand_id=? ORDER BY id DESC", (brand_id,)).fetchall()]

    def open_campaigns(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT c.*, b.brand_name FROM campaigns c JOIN brand_profiles b ON b.id=c.brand_id"
            " WHERE c.status='OPEN' ORDER BY c.id DESC").fetchall()]

    def set_campaign_status(self, campaign_id: int, status: str) -> None:
        with self._lock:
            self._db.execute("UPDATE campaigns SET status=? WHERE id=?", (status, campaign_id))
            self._db.commit()

    def apply(self, campaign_id: int, creator_id: int, message: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                cur = self._db.execute(
                    "INSERT INTO applications(campaign_id, creator_id, message, created_at)"
                    " VALUES(?,?,?,?)", (campaign_id, creator_id, message.strip(), int(time.time())))
                self._db.commit()
            except integrity_error_types() as exc:
                self._db.rollback()
                raise ValueError("You already applied to this campaign.") from exc
        return self.application(cur.lastrowid)  # type: ignore[return-value]

    def application(self, app_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone())

    def applications_for_campaign(self, campaign_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT a.*, cp.ig_username, cp.display_name, cp.followers, cp.engagement_rate"
            " FROM applications a JOIN creator_profiles cp ON cp.id=a.creator_id"
            " WHERE a.campaign_id=? ORDER BY a.id", (campaign_id,)).fetchall()]

    def applications_for_creator(self, creator_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT a.*, c.title, c.budget_cents, b.brand_name FROM applications a"
            " JOIN campaigns c ON c.id=a.campaign_id JOIN brand_profiles b ON b.id=c.brand_id"
            " WHERE a.creator_id=? ORDER BY a.id DESC", (creator_id,)).fetchall()]

    def decide_application(self, app_id: int, status: str, agreed_cents: int = 0) -> dict[str, Any]:
        if status not in ("ACCEPTED", "REJECTED"):
            raise ValueError("invalid decision")
        lock_clause = " FOR UPDATE" if is_postgres() else ""
        with self._lock, atomic(self._db, immediate=True):
            row = self._db.execute(
                "SELECT * FROM applications WHERE id=?" + lock_clause, (app_id,)
            ).fetchone()
            if row is None:
                raise ValueError("application not found")
            app = dict(row)
            self._db.execute("UPDATE applications SET status=? WHERE id=?", (status, app_id))
            if status == "ACCEPTED":
                now = int(time.time())
                self._db.execute(
                    "INSERT INTO collaborations(campaign_id, creator_id, agreed_cents,"
                    " started_at, created_at) VALUES(?,?,?,?,?)"
                    " ON CONFLICT(campaign_id, creator_id) DO NOTHING",
                    (app["campaign_id"], app["creator_id"], agreed_cents, now, now))
        return self.application(app_id)  # type: ignore[return-value]

    def collaboration(self, collab_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT co.*, c.brand_id, c.title, c.budget_cents, c.starts_at, c.ends_at, b.brand_name,"
            " cp.ig_username, cp.display_name, cp.followers"
            " FROM collaborations co JOIN campaigns c ON c.id=co.campaign_id"
            " JOIN brand_profiles b ON b.id=c.brand_id"
            " JOIN creator_profiles cp ON cp.id=co.creator_id WHERE co.id=?", (collab_id,)).fetchone())

    def collaborations_for_creator(self, creator_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT co.*, c.title, b.brand_name FROM collaborations co"
            " JOIN campaigns c ON c.id=co.campaign_id JOIN brand_profiles b ON b.id=c.brand_id"
            " WHERE co.creator_id=? ORDER BY co.id DESC", (creator_id,)).fetchall()]

    def collaborations_for_brand(self, brand_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT co.*, c.title, cp.ig_username FROM collaborations co"
            " JOIN campaigns c ON c.id=co.campaign_id"
            " JOIN creator_profiles cp ON cp.id=co.creator_id"
            " WHERE c.brand_id=? ORDER BY co.id DESC", (brand_id,)).fetchall()]

    def set_attribution(self, collab_id: int, followers: int) -> None:
        with self._lock:
            self._db.execute("UPDATE collaborations SET attributed_followers=? WHERE id=?",
                             (max(0, int(followers)), collab_id))
            self._db.commit()

    def add_deliverable(self, collab_id: int, kind: str, url: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO deliverables(collaboration_id, kind, url, submitted_at)"
                " VALUES(?,?,?,?)", (collab_id, kind.strip(), url.strip(), int(time.time())))
            self._db.commit()

    def deliverables(self, collab_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM deliverables WHERE collaboration_id=? ORDER BY id", (collab_id,)).fetchall()]

    def deliverable(self, deliverable_id: int) -> dict[str, Any] | None:
        return _row(self._db.execute(
            "SELECT d.*, co.campaign_id, c.brand_id FROM deliverables d "
            "JOIN collaborations co ON co.id=d.collaboration_id "
            "JOIN campaigns c ON c.id=co.campaign_id WHERE d.id=?",
            (deliverable_id,),
        ).fetchone())

    def approve_deliverable(self, deliverable_id: int) -> None:
        with self._lock:
            self._db.execute("UPDATE deliverables SET status='APPROVED', approved_at=? WHERE id=?",
                             (int(time.time()), deliverable_id))
            self._db.commit()

    def add_payment(self, collab_id: int, amount_cents: int, kind: str, status: str,
                    proof_url: str = "", note: str = "", paid_at: int | None = None) -> None:
        if kind not in PAYMENT_KINDS:
            raise ValueError("invalid payment kind")
        if status not in PAYMENT_STATES:
            raise ValueError("invalid payment status")
        amount_cents = int(amount_cents)
        if amount_cents <= 0:
            raise ValueError("invalid payment amount")
        with self._lock, atomic(self._db, immediate=True):
            if status in ("ADVANCE_PAID", "PAID", "PARTIALLY_PAID"):
                lock_clause = " FOR UPDATE" if is_postgres() else ""
                collab = self._db.execute(
                    "SELECT agreed_cents FROM collaborations WHERE id=?" + lock_clause,
                    (collab_id,)).fetchone()
                if collab is None:
                    raise ValueError("unknown collaboration")
                paid = self._db.execute(
                    "SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE collaboration_id=?"
                    " AND status IN ('ADVANCE_PAID','PAID','PARTIALLY_PAID')",
                    (collab_id,)).fetchone()[0]
                refunded = self._db.execute(
                    "SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE collaboration_id=?"
                    " AND status='REFUNDED'", (collab_id,)).fetchone()[0]
                if paid - refunded + amount_cents > collab["agreed_cents"]:
                    raise ValueError("payment exceeds agreed amount")
            self._db.execute(
                "INSERT INTO payments(collaboration_id, amount_cents, kind, status, proof_url,"
                " note, paid_at, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (collab_id, int(amount_cents), kind, status, proof_url.strip(),
                 note.strip(), paid_at or int(time.time()), int(time.time())),
            )

    def payments(self, collab_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM payments WHERE collaboration_id=? ORDER BY id", (collab_id,)).fetchall()]

    def payments_for_creator(self, creator_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT p.*, co.agreed_cents, c.title, b.brand_name FROM payments p"
            " JOIN collaborations co ON co.id=p.collaboration_id"
            " JOIN campaigns c ON c.id=co.campaign_id"
            " JOIN brand_profiles b ON b.id=c.brand_id"
            " WHERE co.creator_id=? ORDER BY p.id DESC", (creator_id,)).fetchall()]

    def payments_for_brand(self, brand_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT p.*, co.agreed_cents, c.title, cp.ig_username FROM payments p"
            " JOIN collaborations co ON co.id=p.collaboration_id"
            " JOIN campaigns c ON c.id=co.campaign_id"
            " JOIN creator_profiles cp ON cp.id=co.creator_id"
            " WHERE c.brand_id=? ORDER BY p.id DESC", (brand_id,)).fetchall()]

    @staticmethod
    def payment_state(agreed_cents: int, rows: list[dict[str, Any]]) -> dict[str, Any]:
        paid = sum(r["amount_cents"] for r in rows
                   if r["status"] in ("ADVANCE_PAID", "PAID", "PARTIALLY_PAID"))
        refunded = sum(r["amount_cents"] for r in rows if r["status"] == "REFUNDED")
        paid = max(0, paid - refunded)
        if not rows or paid <= 0:
            state = "PENDING"
        elif paid >= agreed_cents > 0:
            state = "PAID"
        elif any(r["kind"] == "advance" for r in rows) and paid < agreed_cents:
            state = "ADVANCE_PAID" if paid < agreed_cents / 2 else "PARTIALLY_PAID"
        else:
            state = "PARTIALLY_PAID"
        return {"state": state, "paid_cents": paid, "pending_cents": max(0, agreed_cents - paid)}

    def toggle_shortlist(self, brand_id: int, creator_id: int) -> bool:
        with self._lock:
            exists = self._db.execute(
                "SELECT 1 FROM shortlists WHERE brand_id=? AND creator_id=?",
                (brand_id, creator_id)).fetchone()
            if exists:
                self._db.execute("DELETE FROM shortlists WHERE brand_id=? AND creator_id=?",
                                 (brand_id, creator_id))
                added = False
            else:
                self._db.execute("INSERT INTO shortlists(brand_id, creator_id, created_at)"
                                 " VALUES(?,?,?)", (brand_id, creator_id, int(time.time())))
                added = True
            self._db.commit()
        return added

    def shortlist(self, brand_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT cp.* FROM shortlists s JOIN creator_profiles cp ON cp.id=s.creator_id"
            " WHERE s.brand_id=? ORDER BY s.created_at DESC", (brand_id,)).fetchall()]

    def is_shortlisted(self, brand_id: int, creator_id: int) -> bool:
        return bool(self._db.execute(
            "SELECT 1 FROM shortlists WHERE brand_id=? AND creator_id=?",
            (brand_id, creator_id)).fetchone())

    def audit(self, actor_id: int | None, action: str, entity: str,
              entity_id: int | None = None, meta: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO audit(actor_id, action, entity, entity_id, meta, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (actor_id, action, entity, entity_id, json.dumps(meta or {}), int(time.time())),
            )
            self._db.commit()

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]

    def counts(self) -> dict[str, int]:
        def n(table: str) -> int:
            return self._db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        return {t: n(t) for t in ("creator_profiles", "brand_profiles", "campaigns",
                                  "applications", "collaborations", "payments")}

    def close(self) -> None:
        self._db.close()
