from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .db import Migrations, connect, integrity_error_types

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_at INTEGER NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, run_at);
"""


class JobsStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._db = connect(self.path)
        Migrations(self._db, "jobs").run({1: SCHEMA})

    def enqueue(self, kind: str, dedupe_key: str, payload: dict[str, Any] | None = None,
                run_at: int | None = None) -> bool:
        now = int(time.time())
        try:
            self._db.execute(
                "INSERT INTO jobs(kind, dedupe_key, payload, status, run_at, created_at, updated_at)"
                " VALUES(?,?,?, 'PENDING', ?, ?, ?)",
                (kind, dedupe_key, json.dumps(payload or {}), run_at or now, now, now))
        except integrity_error_types():
            self._db.rollback()
            return False
        self._db.commit()
        return True

    def claim(self, now: int | None = None) -> dict[str, Any] | None:
        now = now or int(time.time())
        row = self._db.execute(
            "SELECT id FROM jobs WHERE status='PENDING' AND run_at<=?"
            " ORDER BY run_at, id LIMIT 1", (now,)).fetchone()
        if row is None:
            return None
        cursor = self._db.execute(
            "UPDATE jobs SET status='RUNNING', attempts=attempts+1, updated_at=?"
            " WHERE id=? AND status='PENDING'", (now, row["id"]))
        self._db.commit()
        if getattr(cursor, "rowcount", 0) != 1:
            return None
        job = self._db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        return dict(job) if job else None

    def finish(self, job_id: int, ok: bool, error: str = "") -> None:
        now = int(time.time())
        row = self._db.execute("SELECT attempts, max_attempts FROM jobs WHERE id=?",
                               (job_id,)).fetchone()
        if row is None:
            return
        if ok:
            self._db.execute(
                "UPDATE jobs SET status='DONE', updated_at=?, last_error='' WHERE id=?",
                (now, job_id))
        elif int(row["attempts"]) >= int(row["max_attempts"]):
            self._db.execute(
                "UPDATE jobs SET status='FAILED', updated_at=?, last_error=? WHERE id=?",
                (now, error[:500], job_id))
        else:
            delay = min(60 * 2 ** int(row["attempts"]), 3600)
            self._db.execute(
                "UPDATE jobs SET status='PENDING', run_at=?, updated_at=?, last_error=?"
                " WHERE id=?", (now + delay, now, error[:500], job_id))
        self._db.commit()

    def requeue_stale(self, seconds: int = 900) -> int:
        cutoff = int(time.time()) - seconds
        cursor = self._db.execute(
            "UPDATE jobs SET status='PENDING', updated_at=? WHERE status='RUNNING' AND updated_at<?",
            (int(time.time()), cutoff))
        self._db.commit()
        return getattr(cursor, "rowcount", 0) or 0

    def stats(self) -> dict[str, int]:
        rows = self._db.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def run_pending(self, handler: Callable[[dict[str, Any]], None], limit: int = 20) -> int:
        self.requeue_stale()
        processed = 0
        for _ in range(limit):
            job = self.claim()
            if job is None:
                break
            try:
                handler(job)
            except Exception as exc:  # noqa: BLE001 - job failures are persisted for retry
                self.finish(job["id"], False, f"{type(exc).__name__}: {exc}")
            else:
                self.finish(job["id"], True)
            processed += 1
        return processed


class Scheduler:
    """Single background loop; safe with several instances because claims are atomic."""

    def __init__(self, jobs: JobsStore, handler: Callable[[dict[str, Any]], None],
                 interval: int = 300) -> None:
        self.jobs = jobs
        self.handler = handler
        self.interval = interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def wake(self) -> None:
        """Wake the worker after a newly queued job instead of waiting a full interval."""
        self._wake.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="isg-jobs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.jobs.run_pending(self.handler)
            except Exception as exc:  # noqa: BLE001 - keep the background loop alive
                log.error("background job scheduler iteration failed (%s)", type(exc).__name__)
            self._wake.wait(self.interval)
            self._wake.clear()
