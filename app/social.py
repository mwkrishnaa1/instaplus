from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
from pathlib import Path
from typing import Any

from .db import Migrations, atomic, connect, ensure_column, is_postgres

SCHEMA = """
CREATE TABLE IF NOT EXISTS social_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    ig_user_id TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    account_type TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'CONNECTED',
    connected_at INTEGER NOT NULL,
    last_synced_at INTEGER,
    last_sync_status TEXT,
    last_sync_error TEXT,
    UNIQUE(owner_type, owner_id, ig_user_id)
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    ciphertext TEXT NOT NULL,
    scopes TEXT NOT NULL DEFAULT '',
    expires_at INTEGER,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS instagram_sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    media_count INTEGER NOT NULL DEFAULT 0,
    metric_count INTEGER NOT NULL DEFAULT 0,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    FOREIGN KEY(account_id) REFERENCES social_accounts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_instagram_sync_logs_account
    ON instagram_sync_logs(account_id, started_at);
"""


class MissingEncryptionKey(RuntimeError):
    pass


def _upgrade_social_constraints(conn: Any) -> None:
    for column, ddl in (("last_synced_at", "INTEGER"), ("last_sync_status", "TEXT"),
                        ("last_sync_error", "TEXT")):
        ensure_column(conn, "social_accounts", column, ddl, commit=False)
    if is_postgres():
        row = conn.execute(
            "SELECT 1 FROM pg_constraint WHERE conname=?"
            " AND conrelid='oauth_tokens'::regclass",
            ("fk_oauth_tokens_account",),
        ).fetchone()
        if not row:
            conn.execute(
                "ALTER TABLE oauth_tokens ADD CONSTRAINT fk_oauth_tokens_account"
                " FOREIGN KEY(account_id) REFERENCES social_accounts(id) ON DELETE CASCADE"
            )
        return
    conn.execute(
        "CREATE TABLE oauth_tokens_v2 ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "account_id INTEGER NOT NULL REFERENCES social_accounts(id) ON DELETE CASCADE,"
        "ciphertext TEXT NOT NULL, scopes TEXT NOT NULL DEFAULT '',"
        "expires_at INTEGER, revoked_at INTEGER)"
    )
    conn.execute(
        "INSERT INTO oauth_tokens_v2(id, account_id, ciphertext, scopes, expires_at, revoked_at)"
        " SELECT id, account_id, ciphertext, scopes, expires_at, revoked_at FROM oauth_tokens"
    )
    conn.execute("DROP TABLE oauth_tokens")
    conn.execute("ALTER TABLE oauth_tokens_v2 RENAME TO oauth_tokens")


def key_is_default() -> bool:
    return not (
        os.environ.get("META_TOKEN_ENCRYPTION_KEY", "").strip()
        or os.environ.get("TOKEN_ENCRYPTION_KEY", "").strip()
    )


def _key() -> bytes:
    raw = (
        os.environ.get("META_TOKEN_ENCRYPTION_KEY", "").strip()
        or os.environ.get("TOKEN_ENCRYPTION_KEY", "").strip()
    )
    if not raw:
        raise MissingEncryptionKey("TOKEN_ENCRYPTION_KEY or META_TOKEN_ENCRYPTION_KEY is required")
    return hashlib.sha256(raw.encode()).digest()


def encrypt(value: str) -> str:
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(_key())
    return Fernet(key).encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    from cryptography.fernet import Fernet, InvalidToken
    key = base64.urlsafe_b64encode(_key())
    try:
        return Fernet(key).decrypt(value.encode()).decode()
    except InvalidToken as exc:
        raise ValueError("token could not be decrypted; encryption key changed") from exc


class SocialStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._db = connect(self.path)
        Migrations(self._db, "social").run({
            1: SCHEMA,
            2: ("social_account_state_and_token_foreign_key_v2", _upgrade_social_constraints),
        })

    def start_state(self, owner_type: str, owner_id: int) -> str:
        state = secrets.token_urlsafe(24)
        self._db.execute(
            "INSERT INTO oauth_states(state, owner_type, owner_id, created_at) VALUES(?,?,?,?)",
            (state, owner_type, owner_id, int(time.time())))
        self._db.commit()
        return state

    def consume_state(self, state: str, max_age: int = 900) -> dict[str, Any] | None:
        lock_clause = " FOR UPDATE" if is_postgres() else ""
        with atomic(self._db, immediate=True):
            row = self._db.execute(
                "SELECT * FROM oauth_states WHERE state=?" + lock_clause, (state,)
            ).fetchone()
            if row is None:
                return None
            self._db.execute("DELETE FROM oauth_states WHERE state=?", (state,))
        data = dict(row)
        if int(time.time()) - int(data["created_at"]) > max_age:
            return None
        return data

    def connect(self, owner_type: str, owner_id: int, ig_user_id: str, username: str,
                account_type: str, access_token: str, scopes: str = "",
                expires_at: int | None = None) -> dict[str, Any]:
        with atomic(self._db):
            self._db.execute(
                "INSERT INTO social_accounts(owner_type, owner_id, ig_user_id, username,"
                " account_type, status, connected_at) VALUES(?,?,?,?,?, 'CONNECTED', ?)"
                " ON CONFLICT(owner_type, owner_id, ig_user_id) DO UPDATE SET"
                " username=excluded.username, account_type=excluded.account_type,"
                " status='CONNECTED', connected_at=excluded.connected_at",
                (owner_type, owner_id, ig_user_id, username, account_type, int(time.time())))
            row = self._db.execute(
                "SELECT * FROM social_accounts WHERE owner_type=? AND owner_id=?"
                " AND ig_user_id=?",
                (owner_type, owner_id, ig_user_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("connected Instagram account could not be loaded")
            account = dict(row)
            self._db.execute(
                "INSERT INTO oauth_tokens(account_id, ciphertext, scopes, expires_at)"
                " VALUES(?,?,?,?)",
                (account["id"], encrypt(access_token), scopes, expires_at))
        return account

    def account(self, owner_type: str, owner_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM social_accounts WHERE owner_type=? AND owner_id=?"
            " ORDER BY id DESC LIMIT 1", (owner_type, owner_id)).fetchone()
        return dict(row) if row else None

    def account_by_id(self, account_id: int) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM social_accounts WHERE id=?",
                               (account_id,)).fetchone()
        return dict(row) if row else None

    def accounts_by_ig_user_id(self, ig_user_id: str) -> list[dict[str, Any]]:
        """Return every owner record for an Instagram identity.

        A single Instagram identity can be connected in more than one workspace;
        Meta callbacks must process all matching records, not an arbitrary first row.
        """
        rows = self._db.execute(
            "SELECT * FROM social_accounts WHERE ig_user_id=? ORDER BY id",
            (ig_user_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def revoke_account(self, account_id: int) -> bool:
        """Revoke one account and all active tokens without deleting its history."""
        now = int(time.time())
        with atomic(self._db):
            cursor = self._db.execute(
                "UPDATE social_accounts SET status='REVOKED' WHERE id=?",
                (account_id,),
            )
            self._db.execute(
                "UPDATE oauth_tokens SET revoked_at=? "
                "WHERE account_id=? AND revoked_at IS NULL",
                (now, account_id),
            )
        return getattr(cursor, "rowcount", 0) == 1

    def delete_account(self, account_id: int) -> bool:
        """Permanently remove an account, its encrypted tokens and sync history."""
        with atomic(self._db):
            self._db.execute("DELETE FROM oauth_tokens WHERE account_id=?", (account_id,))
            self._db.execute("DELETE FROM instagram_sync_logs WHERE account_id=?", (account_id,))
            cursor = self._db.execute("DELETE FROM social_accounts WHERE id=?", (account_id,))
        return getattr(cursor, "rowcount", 0) == 1

    def connected_accounts(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM social_accounts WHERE status='CONNECTED' ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def token(self, account_id: int, allow_expired: bool = False) -> str | None:
        row = self._db.execute(
            "SELECT ciphertext, expires_at FROM oauth_tokens"
            " WHERE account_id=? AND revoked_at IS NULL ORDER BY id DESC LIMIT 1",
            (account_id,)).fetchone()
        if row is None:
            return None
        if not allow_expired and row["expires_at"] and int(row["expires_at"]) <= int(time.time()):
            return None
        return decrypt(row["ciphertext"])

    def token_status(self, account_id: int) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT expires_at, revoked_at FROM oauth_tokens"
            " WHERE account_id=? ORDER BY id DESC LIMIT 1", (account_id,)).fetchone()
        if row is None:
            return {"present": False, "expired": True, "expires_at": None}
        expires_at = row["expires_at"]
        return {
            "present": row["revoked_at"] is None,
            "revoked": row["revoked_at"] is not None,
            "expires_at": expires_at,
            "expired": bool(expires_at and int(expires_at) <= int(time.time())),
        }

    def replace_token(self, account_id: int, access_token: str,
                      expires_at: int | None) -> None:
        now = int(time.time())
        with atomic(self._db):
            self._db.execute(
                "UPDATE oauth_tokens SET revoked_at=? WHERE account_id=? AND revoked_at IS NULL",
                (now, account_id))
            self._db.execute(
                "INSERT INTO oauth_tokens(account_id, ciphertext, scopes, expires_at) VALUES(?,?,?,?)",
                (account_id, encrypt(access_token), "", expires_at))

    def mark_status(self, account_id: int, status: str) -> None:
        self._db.execute("UPDATE social_accounts SET status=? WHERE id=?", (status, account_id))
        self._db.commit()

    def mark_queued(self, account_id: int) -> None:
        """Record queue state without pretending a sync has already run."""
        self._db.execute(
            "UPDATE social_accounts SET last_sync_status='QUEUED', last_sync_error=''"
            " WHERE id=?", (account_id,))
        self._db.commit()

    def mark_sync(self, account_id: int, status: str, error: str = "") -> None:
        self._db.execute(
            "UPDATE social_accounts SET last_synced_at=?, last_sync_status=?, last_sync_error=?"
            " WHERE id=?", (int(time.time()), status, error[:500], account_id))
        self._db.commit()

    def start_sync(self, account_id: int) -> int:
        now = int(time.time())
        cursor = self._db.execute(
            "INSERT INTO instagram_sync_logs"
            "(account_id, status, started_at) VALUES(?, 'RUNNING', ?)",
            (account_id, now),
        )
        self._db.commit()
        return int(cursor.lastrowid)

    def finish_sync(
        self,
        log_id: int,
        status: str,
        message: str = "",
        media_count: int = 0,
        metric_count: int = 0,
    ) -> None:
        self._db.execute(
            "UPDATE instagram_sync_logs SET status=?, message=?, media_count=?, "
            "metric_count=?, finished_at=? WHERE id=?",
            (status, message[:500], media_count, metric_count, int(time.time()), log_id),
        )
        self._db.commit()

    def sync_history(self, account_id: int, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM instagram_sync_logs WHERE account_id=? "
            "ORDER BY started_at DESC, id DESC LIMIT ?",
            (account_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def disconnect(self, owner_type: str, owner_id: int) -> bool:
        account = self.account(owner_type, owner_id)
        if account is None:
            return False
        now = int(time.time())
        self._db.execute("UPDATE social_accounts SET status='REVOKED' WHERE id=?", (account["id"],))
        self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE account_id=?",
                         (now, account["id"]))
        self._db.commit()
        return True
