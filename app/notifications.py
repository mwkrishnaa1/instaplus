from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .db import Migrations, connect, integrity_error_types

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT,
    created_at INTEGER NOT NULL,
    read_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_notifications_owner
    ON notifications(owner_type, owner_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe
    ON notifications(owner_type, owner_id, dedupe_key);
"""


class NotificationStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._db = connect(self.path)
        Migrations(self._db, "notifications").run({1: SCHEMA})

    def add(self, owner_type: str, owner_id: int, kind: str, title: str, body: str = "",
            link: str = "", dedupe_key: str | None = None) -> bool:
        try:
            self._db.execute(
                "INSERT INTO notifications(owner_type, owner_id, kind, title, body, link,"
                " dedupe_key, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (owner_type, owner_id, kind, title[:200], body[:1000], link[:300],
                 dedupe_key, int(time.time())))
        except integrity_error_types():
            self._db.commit()
            return False
        self._db.commit()
        return True

    def list(self, owner_type: str, owner_id: int, limit: int = 20,
             unread_only: bool = False) -> list[dict[str, Any]]:
        clause = " AND read_at IS NULL" if unread_only else ""
        rows = self._db.execute(
            "SELECT * FROM notifications WHERE owner_type=? AND owner_id=?" + clause +
            " ORDER BY id DESC LIMIT ?", (owner_type, owner_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def unread_count(self, owner_type: str, owner_id: int) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE owner_type=? AND owner_id=?"
            " AND read_at IS NULL", (owner_type, owner_id)).fetchone()
        return int(row["n"]) if row else 0

    def mark_read(self, notification_id: int, owner_type: str, owner_id: int) -> bool:
        cursor = self._db.execute(
            "UPDATE notifications SET read_at=? WHERE id=? AND owner_type=? AND owner_id=?"
            " AND read_at IS NULL", (int(time.time()), notification_id, owner_type, owner_id))
        self._db.commit()
        return (getattr(cursor, "rowcount", 0) or 0) > 0

    def mark_all_read(self, owner_type: str, owner_id: int) -> int:
        cursor = self._db.execute(
            "UPDATE notifications SET read_at=? WHERE owner_type=? AND owner_id=?"
            " AND read_at IS NULL", (int(time.time()), owner_type, owner_id))
        self._db.commit()
        return getattr(cursor, "rowcount", 0) or 0

    def close(self) -> None:
        self._db.close()
