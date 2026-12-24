from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from .db import Migrations, connect, is_postgres

log = logging.getLogger("insta-stories-viewer.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS lookups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_username TEXT NOT NULL,
    returned_username TEXT,
    source TEXT NOT NULL,
    retrieved_at INTEGER NOT NULL,
    verification_status TEXT,
    profile_url TEXT,
    status TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_lookups_requested ON lookups(requested_username);
"""


class LookupStore:
    """Append-only audit log of profile lookups and their provenance."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._db = connect(self.path)
        if not is_postgres():
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=5000")
        Migrations(self._db, "lookups").run({1: SCHEMA})

    def record(
        self,
        *,
        requested: str,
        source: str,
        status: str,
        returned: str | None = None,
        retrieved_at: int | None = None,
        verification_status: str | None = None,
        profile_url: str | None = None,
        error: str | None = None,
    ) -> None:
        try:
            with self._lock:
                self._db.execute(
                    "INSERT INTO lookups("
                    " requested_username, returned_username, source, retrieved_at,"
                    " verification_status, profile_url, status, error)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (
                        requested,
                        returned,
                        source,
                        retrieved_at or int(time.time()),
                        verification_status,
                        profile_url,
                        status,
                        error,
                    ),
                )
                self._db.commit()
        except Exception as exc:  # noqa: BLE001 - lookup audit is best-effort
            log.warning("failed to record lookup for %s (%s)", requested, type(exc).__name__)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT requested_username, returned_username, source, retrieved_at,"
            " verification_status, profile_url, status, error"
            " FROM lookups ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
        keys = (
            "requested_username",
            "returned_username",
            "source",
            "retrieved_at",
            "verification_status",
            "profile_url",
            "status",
            "error",
        )
        return [
            dict(row) if hasattr(row, "keys") else dict(zip(keys, row))
            for row in rows
        ]

    def delete_for_username(self, username: str) -> int:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM lookups WHERE LOWER(requested_username)=LOWER(?) "
                "OR LOWER(returned_username)=LOWER(?)",
                (username, username),
            )
            self._db.commit()
            return cursor.rowcount

    def close(self) -> None:
        self._db.close()
