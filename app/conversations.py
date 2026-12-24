from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .db import Migrations, connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    agent TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_owner
    ON conversations(owner_type, owner_id, agent, updated_at);
CREATE TABLE IF NOT EXISTS conversation_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON conversation_messages(conversation_id, id);
"""

AGENTS = ("creator", "brand")


class ConversationStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._db = connect(self.path)
        Migrations(self._db, "conversations").run({1: SCHEMA})

    def create(self, owner_type: str, owner_id: int, agent: str, title: str = "") -> dict[str, Any]:
        if agent not in AGENTS:
            raise ValueError("unknown agent")
        now = int(time.time())
        cursor = self._db.execute(
            "INSERT INTO conversations(owner_type, owner_id, agent, title, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (owner_type, owner_id, agent, title.strip()[:120], now, now))
        self._db.commit()
        return self.get(int(cursor.lastrowid), owner_type, owner_id) or {}

    def get(self, conversation_id: int, owner_type: str, owner_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM conversations WHERE id=? AND owner_type=? AND owner_id=?",
            (conversation_id, owner_type, owner_id)).fetchone()
        return dict(row) if row else None

    def list(self, owner_type: str, owner_id: int, agent: str | None = None,
             limit: int = 20) -> list[dict[str, Any]]:
        if agent:
            rows = self._db.execute(
                "SELECT * FROM conversations WHERE owner_type=? AND owner_id=? AND agent=?"
                " ORDER BY updated_at DESC, id DESC LIMIT ?",
                (owner_type, owner_id, agent, limit)).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM conversations WHERE owner_type=? AND owner_id=?"
                " ORDER BY updated_at DESC, id DESC LIMIT ?",
                (owner_type, owner_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def add_message(self, conversation_id: int, role: str, content: str,
                    mode: str = "", evidence: str = "") -> None:
        now = int(time.time())
        self._db.execute(
            "INSERT INTO conversation_messages(conversation_id, role, content, mode, evidence,"
            " created_at) VALUES(?,?,?,?,?,?)",
            (conversation_id, role, content[:8000], mode, evidence[:8000], now))
        self._db.execute("UPDATE conversations SET updated_at=? WHERE id=?",
                         (now, conversation_id))
        self._db.commit()

    def messages(self, conversation_id: int, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT * FROM conversation_messages WHERE conversation_id=?"
            " ORDER BY id DESC LIMIT ?", (conversation_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def history(self, conversation_id: int, limit: int = 10) -> list[dict[str, str]]:
        return [{"role": row["role"], "content": row["content"]}
                for row in self.messages(conversation_id, limit)
                if row["role"] in ("user", "assistant")]

    def delete(self, conversation_id: int, owner_type: str, owner_id: int) -> bool:
        if self.get(conversation_id, owner_type, owner_id) is None:
            return False
        self._db.execute("DELETE FROM conversation_messages WHERE conversation_id=?",
                         (conversation_id,))
        self._db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
        self._db.commit()
        return True
