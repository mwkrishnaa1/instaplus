from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .db import Migrations, connect, ensure_column, integrity_error_types
from .instagram import InstagramError

SCHEMA = """
CREATE TABLE IF NOT EXISTS competitor_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id INTEGER NOT NULL,
    ig_username TEXT NOT NULL,
    added_at INTEGER NOT NULL,
    UNIQUE(brand_id, ig_username)
);
CREATE TABLE IF NOT EXISTS competitor_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    competitor_id INTEGER NOT NULL,
    captured_on INTEGER NOT NULL,
    followers INTEGER,
    media_count INTEGER,
    avg_likes REAL,
    avg_comments REAL,
    source_label TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);
"""

LABEL = "META_API"


def _upgrade_sync_state(conn: Any) -> None:
    for column, ddl in (("last_error", "TEXT NOT NULL DEFAULT ''"),
                        ("last_attempt_at", "INTEGER"),
                        ("last_success_at", "INTEGER")):
        ensure_column(conn, "competitor_accounts", column, ddl, commit=False)


class CompetitorStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._db = connect(self.path)
        Migrations(self._db, "competitors").run({
            1: SCHEMA,
            2: ("competitor_sync_state_v2", _upgrade_sync_state),
        })
        self._db.execute(
            "UPDATE competitor_snapshots SET source_label=? WHERE source_label='RESEARCHER_VERIFIED'",
            (LABEL,))
        self._db.commit()

    def add(self, brand_id: int, username: str) -> bool:
        username = username.strip().lstrip("@").lower()
        if not username:
            return False
        try:
            self._db.execute(
                "INSERT INTO competitor_accounts(brand_id, ig_username, added_at) VALUES(?,?,?)",
                (brand_id, username, int(time.time())))
        except integrity_error_types():
            self._db.commit()
            return False
        self._db.commit()
        return True

    def remove(self, brand_id: int, competitor_id: int) -> None:
        with self._db:
            self._db.execute(
                "DELETE FROM competitor_snapshots WHERE competitor_id IN "
                "(SELECT id FROM competitor_accounts WHERE id=? AND brand_id=?)",
                (competitor_id, brand_id))
            self._db.execute("DELETE FROM competitor_accounts WHERE id=? AND brand_id=?",
                             (competitor_id, brand_id))

    def list(self, brand_id: int) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM competitor_accounts WHERE brand_id=? ORDER BY ig_username",
            (brand_id,)).fetchall()
        return [dict(r) for r in rows]

    def record_attempt(self, competitor_id: int, error: str = "") -> None:
        now = int(time.time())
        if error:
            self._db.execute(
                "UPDATE competitor_accounts SET last_error=?, last_attempt_at=? WHERE id=?",
                (error[:400], now, competitor_id))
        else:
            self._db.execute(
                "UPDATE competitor_accounts SET last_error='', last_attempt_at=?,"
                " last_success_at=? WHERE id=?", (now, now, competitor_id))
        self._db.commit()

    def latest(self, competitor_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM competitor_snapshots WHERE competitor_id=? ORDER BY captured_on DESC, id DESC"
            " LIMIT 1", (competitor_id,)).fetchone()
        return dict(row) if row else None

    def history(self, competitor_id: int, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM competitor_snapshots WHERE competitor_id=?"
            " ORDER BY captured_on DESC, id DESC LIMIT ?", (competitor_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def record(self, competitor_id: int, data: dict[str, Any],
               captured_on: int | None = None) -> None:
        media = data.get("media", {}).get("data", []) if isinstance(data.get("media"), dict) else []
        likes = [
            m.get("like_count") for m in media
            if isinstance(m.get("like_count"), int)
            and not isinstance(m.get("like_count"), bool)
            and m.get("like_count") >= 0
        ]
        comments = [
            m.get("comments_count") for m in media
            if isinstance(m.get("comments_count"), int)
            and not isinstance(m.get("comments_count"), bool)
            and m.get("comments_count") >= 0
        ]
        self._db.execute(
            "INSERT INTO competitor_snapshots(competitor_id, captured_on, followers, media_count,"
            " avg_likes, avg_comments, source_label, payload) VALUES(?,?,?,?,?,?,?,?)",
            (competitor_id, captured_on or int(time.time()), data.get("followers_count"),
             data.get("media_count"), sum(likes) / len(likes) if likes else None,
             sum(comments) / len(comments) if comments else None, LABEL,
             json.dumps(data)[:20000]))
        self._db.commit()

    def brands_with_accounts(self) -> list[int]:
        rows = self._db.execute(
            "SELECT DISTINCT brand_id FROM competitor_accounts ORDER BY brand_id").fetchall()
        return [int(r["brand_id"]) for r in rows]

    def compare(self, brand_id: int) -> list[dict[str, Any]]:
        out = []
        for account in self.list(brand_id):
            latest = self.latest(account["id"])
            history = self.history(account["id"], 30)
            delta = None
            growth_pct = None
            if (len(history) >= 2 and history[0]["followers"] is not None
                    and history[1]["followers"] is not None):
                delta = history[0]["followers"] - history[1]["followers"]
                if history[1]["followers"] > 0:
                    growth_pct = delta / history[1]["followers"] * 100
            snapshot_count = self._db.execute(
                "SELECT COUNT(*) AS count FROM competitor_snapshots WHERE competitor_id=?",
                (account["id"],)).fetchone()["count"]
            follower_history = [
                {"captured_on": snapshot["captured_on"], "followers": snapshot["followers"]}
                for snapshot in reversed(history) if snapshot["followers"] is not None
            ]
            engagement_history = []
            for snapshot in reversed(history):
                likes = snapshot["avg_likes"]
                comments = snapshot["avg_comments"]
                followers = snapshot["followers"]
                engagement_rate = None
                if likes is not None and comments is not None and followers:
                    engagement_rate = (
                        (float(likes) + float(comments)) / float(followers) * 100
                    )
                engagement_history.append({
                    "captured_on": snapshot["captured_on"],
                    "avg_likes": likes,
                    "avg_comments": comments,
                    "engagement_rate": engagement_rate,
                })
            out.append({"account": account, "latest": latest, "follower_delta": delta,
                        "follower_growth_pct": growth_pct, "snapshots": snapshot_count,
                        "follower_history": follower_history,
                        "engagement_history": engagement_history})
        return out


def fetch_public(client: Any, token: str, ig_user_id: str, username: str) -> dict[str, Any]:
    """Business Discovery returns public data for accounts that allow it."""
    params = {"fields": f"business_discovery.username({username})"
                        "{followers_count,media_count,media.limit(12)"
                        "{like_count,comments_count,caption,timestamp}}"}
    try:
        response = client.get(
            f"https://graph.facebook.com/v23.0/{ig_user_id}",
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
    except TypeError:
        response = client.get(
            f"https://graph.facebook.com/v23.0/{ig_user_id}",
            params=params,
        )
    body = response.json()
    if response.status_code >= 400:
        error = body.get("error", {})
        raise InstagramError(error.get("message", "business discovery failed"),
                             status=response.status_code, payload=body, code=error.get("code"))
    return body.get("business_discovery", {})
