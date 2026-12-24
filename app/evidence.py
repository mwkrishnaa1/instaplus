from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .db import Migrations, connect, ensure_column, is_postgres

SCHEMA = """
CREATE TABLE IF NOT EXISTS metric_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    metric TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    source_label TEXT NOT NULL,
    captured_on INTEGER NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    verification TEXT NOT NULL DEFAULT 'unverified'
);
CREATE INDEX IF NOT EXISTS idx_metric_owner ON metric_snapshots(owner_type, owner_id, metric);
CREATE TABLE IF NOT EXISTS media_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    media_id TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    permalink TEXT NOT NULL DEFAULT '',
    posted_at INTEGER NOT NULL,
    likes INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    captured_on INTEGER NOT NULL,
    UNIQUE(owner_type, owner_id, media_id)
);
"""

LABELS = ("API_VERIFIED", "RESEARCHER_VERIFIED", "CREATOR_REPORTED",
          "BRAND_REPORTED", "ESTIMATED", "UNKNOWN")

VERIFICATION = {"API_VERIFIED": "verified", "RESEARCHER_VERIFIED": "verified",
                "CREATOR_REPORTED": "self_reported", "BRAND_REPORTED": "self_reported",
                "ESTIMATED": "estimated", "UNKNOWN": "unverified"}

TRUST = {"API_VERIFIED": 3, "RESEARCHER_VERIFIED": 3, "CREATOR_REPORTED": 2,
         "BRAND_REPORTED": 2, "ESTIMATED": 1, "UNKNOWN": 0}


def _upgrade_media_metric_availability(conn: Any) -> None:
    if is_postgres():
        for column in ("posted_at", "likes", "comments"):
            conn.execute(f"ALTER TABLE media_items ALTER COLUMN {column} DROP NOT NULL")
        for column in ("posted_at_status", "likes_status", "comments_status"):
            conn.execute(
                f"ALTER TABLE media_items ADD COLUMN {column} TEXT"
                " NOT NULL DEFAULT 'legacy_unknown'"
            )
        conn.execute(
            "ALTER TABLE media_items ADD COLUMN source_label TEXT"
            " NOT NULL DEFAULT 'LEGACY_UNKNOWN'"
        )
        return

    conn.execute(
        "CREATE TABLE media_items_v2 ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "owner_type TEXT NOT NULL, owner_id INTEGER NOT NULL, media_id TEXT NOT NULL,"
        "caption TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT '',"
        "permalink TEXT NOT NULL DEFAULT '', posted_at INTEGER, likes INTEGER, comments INTEGER,"
        "captured_on INTEGER NOT NULL,"
        "posted_at_status TEXT NOT NULL DEFAULT 'legacy_unknown',"
        "likes_status TEXT NOT NULL DEFAULT 'legacy_unknown',"
        "comments_status TEXT NOT NULL DEFAULT 'legacy_unknown',"
        "source_label TEXT NOT NULL DEFAULT 'LEGACY_UNKNOWN',"
        "UNIQUE(owner_type, owner_id, media_id))"
    )
    conn.execute(
        "INSERT INTO media_items_v2(id, owner_type, owner_id, media_id, caption, media_type,"
        " permalink, posted_at, likes, comments, captured_on)"
        " SELECT id, owner_type, owner_id, media_id, caption, media_type, permalink,"
        " posted_at, likes, comments, captured_on FROM media_items"
    )
    conn.execute("DROP TABLE media_items")
    conn.execute("ALTER TABLE media_items_v2 RENAME TO media_items")


def _upgrade_metric_provenance(conn: Any) -> None:
    ensure_column(conn, "metric_snapshots", "ref", "TEXT NOT NULL DEFAULT ''", commit=False)
    ensure_column(
        conn, "metric_snapshots", "verification",
        "TEXT NOT NULL DEFAULT 'unverified'", commit=False,
    )


class EvidenceStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._db = connect(self.path)
        Migrations(self._db, "evidence").run({
            1: SCHEMA,
            2: ("media_metric_availability_v2", _upgrade_media_metric_availability),
            3: ("metric_source_provenance_v3", _upgrade_metric_provenance),
        })

    def record(self, owner_type: str, owner_id: int, metric: str, value: float,
               source_label: str, captured_on: int | None = None, ref: str = "") -> None:
        if source_label not in LABELS:
            raise ValueError(f"unknown source label: {source_label}")
        self._db.execute(
            "INSERT INTO metric_snapshots(owner_type, owner_id, metric, value, source_label,"
            " captured_on, ref, verification) VALUES(?,?,?,?,?,?,?,?)",
            (owner_type, owner_id, metric, float(value), source_label,
             captured_on or int(time.time()), ref, VERIFICATION.get(source_label, "unverified")),
        )
        self._db.commit()

    def media_metric(self, owner_type: str, owner_id: int, media_id: str,
                     metric: str = "reach") -> float | None:
        row = self._db.execute(
            "SELECT value FROM metric_snapshots WHERE owner_type=? AND owner_id=?"
            " AND metric=? ORDER BY captured_on DESC, id DESC LIMIT 1",
            (owner_type, owner_id, f"media_{metric}:{media_id}")).fetchone()
        return float(row["value"]) if row else None

    def audience(self, owner_type: str, owner_id: int) -> dict[str, dict[str, float]]:
        """Return stored audience buckets, grouped. Empty when the API gave none."""
        rows = self._db.execute(
            "SELECT metric, value FROM metric_snapshots"
            " WHERE owner_type=? AND owner_id=? AND metric LIKE 'audience_%'"
            " ORDER BY captured_on", (owner_type, owner_id)).fetchall()
        groups: dict[str, dict[str, float]] = {}
        for row in rows:
            key = row["metric"][len("audience_"):]
            group, _, bucket = key.partition(":")
            groups.setdefault(group, {})[bucket] = float(row["value"])
        return groups

    def record_media(self, owner_type: str, owner_id: int, item: dict[str, Any],
                     captured_on: int | None = None,
                     source_label: str = "API_VERIFIED") -> None:
        stamp = captured_on or int(time.time())
        posted = item.get("timestamp")
        try:
            from datetime import datetime
            if not isinstance(posted, str) or not posted:
                raise ValueError("timestamp is missing")
            posted_at = int(datetime.fromisoformat(posted).timestamp())
            posted_status = "observed"
        except (TypeError, ValueError, OverflowError):
            posted_at = None
            posted_status = "missing" if not posted else "invalid"

        def metric(name: str) -> tuple[int, str]:
            value = item.get(name)
            if value is None:
                return 0, "missing"
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return 0, "invalid"
            return value, "observed"

        likes, likes_status = metric("like_count")
        comments, comments_status = metric("comments_count")
        self._db.execute(
            "INSERT INTO media_items(owner_type, owner_id, media_id, caption, media_type,"
            " permalink, posted_at, likes, comments, captured_on, posted_at_status,"
            " likes_status, comments_status, source_label)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(owner_type, owner_id, media_id) DO UPDATE SET"
            " caption=excluded.caption, posted_at=excluded.posted_at,"
            " posted_at_status=excluded.posted_at_status, likes=excluded.likes,"
            " likes_status=excluded.likes_status, comments=excluded.comments,"
            " comments_status=excluded.comments_status, source_label=excluded.source_label,"
            " captured_on=excluded.captured_on",
            (owner_type, owner_id, str(item.get("id", "")), (item.get("caption") or "")[:500],
             item.get("media_product_type") or item.get("media_type") or "",
             item.get("permalink", ""), posted_at, likes, comments, stamp, posted_status,
             likes_status, comments_status, source_label),
        )
        self._db.commit()

    def latest(self, owner_type: str, owner_id: int, metric: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT value, source_label, captured_on FROM metric_snapshots"
            " WHERE owner_type=? AND owner_id=? AND metric=? ORDER BY captured_on DESC, id DESC LIMIT 1",
            (owner_type, owner_id, metric),
        ).fetchone()
        return dict(row) if row else None

    def series(self, owner_type: str, owner_id: int, metric: str,
               days: int = 180) -> list[dict[str, Any]]:
        since = int(time.time()) - days * 86400
        rows = self._db.execute(
            "SELECT value, source_label, captured_on FROM metric_snapshots"
            " WHERE owner_type=? AND owner_id=? AND metric=? AND captured_on>=?"
            " ORDER BY captured_on",
            (owner_type, owner_id, metric, since),
        ).fetchall()
        return [dict(r) for r in rows]

    def change(self, owner_type: str, owner_id: int, metric: str,
               days: int = 30) -> dict[str, Any] | None:
        points = self.series(owner_type, owner_id, metric, days)
        if len(points) < 2:
            return None
        first, last = points[0], points[-1]
        delta = last["value"] - first["value"]
        pct = (delta / first["value"] * 100) if first["value"] else None
        return {"metric": metric, "from": first["value"], "to": last["value"],
                "delta": delta, "percent": pct, "samples": len(points),
                "source_label": last["source_label"],
                "from_at": first["captured_on"], "to_at": last["captured_on"]}

    def coverage(self, owner_type: str, owner_id: int) -> dict[str, dict[str, Any]]:
        rows = self._db.execute(
            "SELECT metric, COUNT(*) AS samples, MIN(captured_on) AS first_at,"
            " MAX(captured_on) AS last_at, MAX(source_label) AS source_label"
            " FROM metric_snapshots WHERE owner_type=? AND owner_id=? GROUP BY metric",
            (owner_type, owner_id),
        ).fetchall()
        return {r["metric"]: dict(r) for r in rows}

    def media(self, owner_type: str, owner_id: int, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM media_items WHERE owner_type=? AND owner_id=?"
            " ORDER BY posted_at DESC LIMIT ?", (owner_type, owner_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_owner(self, owner_type: str, owner_id: int) -> None:
        """Delete imported Instagram evidence when a social connection is removed."""
        self._db.execute(
            "DELETE FROM metric_snapshots WHERE owner_type=? AND owner_id=?",
            (owner_type, owner_id),
        )
        self._db.execute(
            "DELETE FROM media_items WHERE owner_type=? AND owner_id=?",
            (owner_type, owner_id),
        )
        self._db.commit()

    def best_media(self, owner_type: str, owner_id: int, limit: int = 5) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM media_items WHERE owner_type=? AND owner_id=?"
            " AND likes_status='observed' AND comments_status='observed'"
            " ORDER BY (likes + comments) DESC LIMIT ?", (owner_type, owner_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def label_for(self, value: Any, source: str) -> str:
        if value is None:
            return "UNKNOWN"
        return source
