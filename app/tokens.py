from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from .db import Migrations, connect, is_postgres
from .social import decrypt, encrypt


def schema_for(table: str) -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {table} ("
        "id INTEGER PRIMARY KEY CHECK (id = 1),"
        "access_token TEXT NOT NULL,"
        "user_id TEXT,"
        "username TEXT,"
        "obtained_at INTEGER NOT NULL,"
        "expires_at INTEGER)"
    )


def _sqlite_content_digest(connection: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    tables = connection.execute(
        "SELECT name FROM sqlite_master"
        " WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    for row in tables:
        name = str(row["name"] if hasattr(row, "keys") else row[0])
        digest.update(name.encode("utf-8"))
        count = connection.execute(
            f'SELECT COUNT(*) FROM "{name}"'
        ).fetchone()[0]
        digest.update(str(count).encode("ascii"))
        columns = connection.execute(
            f'PRAGMA table_info("{name}")'
        ).fetchall()
        column_names = [
            str(column["name"] if hasattr(column, "keys") else column[1])
            for column in columns
        ]
        quoted = ", ".join(f'"{column}"' for column in column_names)
        rows = connection.execute(
            f'SELECT {quoted} FROM "{name}" ORDER BY 1'
        ).fetchall()
        for record in rows:
            digest.update(repr(tuple(record)).encode("utf-8"))
    return digest.hexdigest()


def migrate_plaintext_token_store(
    path: Path,
    backup_path: Path,
) -> dict[str, int]:
    """Create a backup and migrate one local SQLite token table transactionally."""
    if backup_path.exists():
        raise FileExistsError("backup destination already exists")
    if backup_path.suffix == ".sqlite":
        encrypted_backup = backup_path.with_suffix(backup_path.suffix + ".age")
    else:
        encrypted_backup = backup_path.with_name(backup_path.name + ".age")
    if encrypted_backup.exists():
        raise FileExistsError("encrypted backup destination already exists")
    # Fail before touching the source if the encryption key is unavailable.
    encrypt("legacy-token-migration-key-validation")
    if shutil.which("age") is None:
        raise RuntimeError("age is required for legacy token migration backup")

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    recipient = os.environ.get("LEGACY_TOKEN_BACKUP_AGE_RECIPIENT", "").strip()
    if not recipient:
        raise RuntimeError("LEGACY_TOKEN_BACKUP_AGE_RECIPIENT is required")

    with tempfile.TemporaryDirectory(prefix=".isg-token-migration-", dir=backup_path.parent) as tmp:
        tmp_path = Path(tmp)
        os.chmod(tmp_path, 0o700)
        encrypted_started = not encrypted_backup.exists()
        manifest_created = False
        plaintext_backup = tmp_path / "backup.sqlite"
        source_uri = f"{path.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(source_uri, uri=True) as source_db, \
                sqlite3.connect(plaintext_backup) as backup_db:
            source_db.backup(backup_db)
            integrity = backup_db.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise RuntimeError("backup integrity check failed")
        os.chmod(plaintext_backup, 0o600)
        try:
            subprocess.run(
                [
                    "age", "--recipient", recipient,
                    "--output", str(encrypted_backup),
                    str(plaintext_backup),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            os.chmod(encrypted_backup, 0o600)

            digest = hashlib.sha256(encrypted_backup.read_bytes()).hexdigest()
            manifest = encrypted_backup.with_name(encrypted_backup.name + ".json")
            fd = os.open(manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            manifest_created = True
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(
                    '{"encrypted_sha256":"'
                    + digest
                    + '","source":"'
                    + path.name
                    + '"}\n'
                )

            identity = os.environ.get("LEGACY_TOKEN_BACKUP_AGE_IDENTITY", "").strip()
            if identity:
                recovered = tmp_path / "recovered.sqlite"
                subprocess.run(
                    [
                        "age", "--decrypt", "--identity", identity,
                        "--output", str(recovered), str(encrypted_backup),
                    ],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    with sqlite3.connect(recovered) as recovered_db:
                        integrity = recovered_db.execute("PRAGMA integrity_check").fetchone()
                        if not integrity or integrity[0] != "ok":
                            raise RuntimeError("encrypted backup recovery verification failed")
                        recovered_digest = _sqlite_content_digest(recovered_db)
                except sqlite3.DatabaseError:
                    raise RuntimeError("encrypted backup recovery verification failed") from None
                with sqlite3.connect(plaintext_backup) as original_db:
                    original_digest = _sqlite_content_digest(original_db)
                if recovered_digest != original_digest:
                    raise RuntimeError("encrypted backup recovery content mismatch")
        except BaseException:
            manifest = locals().get("manifest")
            if manifest_created and manifest:
                manifest.unlink(missing_ok=True)
            if encrypted_started and encrypted_backup.exists():
                encrypted_backup.unlink()
            raise

    table = path.stem
    if table not in {"instagram_login", "unified_login"}:
        raise ValueError("unsupported token store")

    with sqlite3.connect(path, timeout=5) as source_db:
        source_db.row_factory = sqlite3.Row
        source_db.execute("PRAGMA foreign_keys=ON")
        source_db.execute("BEGIN IMMEDIATE")
        try:
            exists = source_db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                raise RuntimeError("legacy token table does not exist")
            rows = source_db.execute(
                f'SELECT id, access_token FROM "{table}"'
            ).fetchall()
            migrated = 0
            verified_encrypted = 0
            for row in rows:
                value = row["access_token"]
                if not isinstance(value, str) or not value:
                    raise RuntimeError("legacy token row is invalid")
                if value.startswith("gAAAAA"):
                    decrypt(value)
                    verified_encrypted += 1
                    continue
                encrypted = encrypt(value)
                source_db.execute(
                    f'UPDATE "{table}" SET access_token=? WHERE id=?',
                    (encrypted, row["id"]),
                )
                verified = decrypt(encrypted)
                if verified != value:
                    raise RuntimeError("encrypted token verification failed")
                migrated += 1
            source_db.commit()
        except BaseException:
            source_db.rollback()
            raise
    return {
        "migrated_plaintext": migrated,
        "verified_encrypted": verified_encrypted,
    }


class TokenStore:
    """Single-account Instagram Login token store.

    Tokens are secrets: the database file is created with 0600 permissions and
    values are never rendered to templates or API responses.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._db = connect(path)
        self._table = (
            path.stem
            if not is_postgres() and path.stem in {"instagram_login", "unified_login"}
            else ("instagram_login" if not is_postgres() else path.stem)
        )
        if self._table not in {"instagram_login", "unified_login"}:
            raise ValueError("unsupported token store")
        if not is_postgres():
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=5000")
        Migrations(self._db, self._table).run({1: schema_for(self._table)})
        if not is_postgres():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    def _encrypt(self, value: str) -> str:
        return encrypt(value)

    def _decrypt(self, value: str) -> str:
        if not value.startswith("gAAAAA"):
            raise ValueError(
                "legacy plaintext token requires the approved encrypted-token migration"
            )
        return decrypt(value)

    def save(
        self,
        access_token: str,
        user_id: str | None,
        username: str | None,
        expires_in: int | None,
    ) -> None:
        now = int(time.time())
        expires_at = now + expires_in if expires_in else None
        self._db.execute(
            f"""
            INSERT INTO {self._table}
                (id, access_token, user_id, username, obtained_at, expires_at)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                access_token = excluded.access_token,
                user_id = excluded.user_id,
                username = excluded.username,
                obtained_at = excluded.obtained_at,
                expires_at = excluded.expires_at
            """,
            (self._encrypt(access_token), user_id, username, now, expires_at),
        )
        self._db.commit()

    def get(self) -> dict | None:
        row = self._db.execute(
            "SELECT access_token, user_id, username, obtained_at, expires_at "
            f"FROM {self._table} WHERE id = 1"
        ).fetchone()
        if not row:
            return None
        return {
            "access_token": self._decrypt(row["access_token"]),
            "user_id": row["user_id"],
            "username": row["username"],
            "obtained_at": row["obtained_at"],
            "expires_at": row["expires_at"],
        }

    def clear(self) -> None:
        self._db.execute(f"DELETE FROM {self._table}")
        self._db.commit()

    def close(self) -> None:
        self._db.close()
