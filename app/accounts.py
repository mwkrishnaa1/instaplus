from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .db import Migrations, connect, integrity_error_types

ROLES = ("creator", "brand", "admin")
PBKDF2_ROUNDS = 240_000
SESSION_TTL = 14 * 24 * 60 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    role TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
"""


def _session_key(token: str) -> str:
    """Sessions are stored as digests so a database read cannot resume a session."""
    return hashlib.sha256(token.encode()).hexdigest()


def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS).hex()


class AccountStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(self.path)
        Migrations(self._db, "accounts").run({1: SCHEMA})

    def create_user(self, email: str, password: str, role: str, name: str) -> Any:
        email = email.strip().lower()
        name = name.strip()
        if role not in ROLES:
            raise ValueError("Unknown role.")
        if "@" not in email or len(email) > 254:
            raise ValueError("Enter a valid email address.")
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        if not name:
            raise ValueError("Name is required.")
        salt = os.urandom(16)
        with self._lock:
            try:
                cur = self._db.execute(
                    "INSERT INTO users(email, password_hash, salt, role, name, created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (email, _hash(password, salt), salt.hex(), role, name, int(time.time())),
                )
                self._db.commit()
            except integrity_error_types() as exc:
                self._db.rollback()
                raise ValueError("That email is already registered.") from exc
        return self.user(cur.lastrowid)  # type: ignore[return-value]

    def user(self, user_id: int) -> Any | None:
        return self._db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

    def by_email(self, email: str) -> Any | None:
        return self._db.execute(
            "SELECT * FROM users WHERE email=?", (email.strip().lower(),)
        ).fetchone()

    def authenticate(self, email: str, password: str) -> Any | None:
        row = self.by_email(email)
        if row is None:
            return None
        expected = row["password_hash"]
        actual = _hash(password, bytes.fromhex(row["salt"]))
        return row if secrets.compare_digest(expected, actual) else None

    def create_session(self, user_id: int, ttl: int = SESSION_TTL) -> str:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?,?,?,?)",
                (_session_key(token), user_id, now, now + ttl),
            )
            self._db.commit()
        return token

    def session_user(self, token: str | None) -> Any | None:
        if not token:
            return None
        row = self._db.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token=? AND s.expires_at > ?",
            (_session_key(token), int(time.time())),
        ).fetchone()
        return row

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE token=?", (_session_key(token),))
            self._db.commit()

    def purge_sessions(self) -> int:
        with self._lock:
            cur = self._db.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))
            self._db.commit()
        return cur.rowcount

    def count_users(self) -> dict[str, int]:
        rows = self._db.execute("SELECT role, COUNT(*) AS n FROM users GROUP BY role").fetchall()
        return {row["role"]: row["n"] for row in rows}

    def list_users(self, limit: int = 100) -> list[Any]:
        return self._db.execute(
            "SELECT id, email, role, name, created_at FROM users ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    def close(self) -> None:
        self._db.close()
