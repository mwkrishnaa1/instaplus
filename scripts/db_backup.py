from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path


def _digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def sqlite_snapshot(source: Path, destination: Path) -> dict[str, int]:
    """Create a consistent SQLite backup through the online backup API."""
    if not source.is_file():
        raise FileNotFoundError("source database does not exist")
    if destination.exists():
        raise FileExistsError("backup destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_uri = f"{source.resolve().as_uri()}?mode=ro"
    file_descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(file_descriptor)
    with sqlite3.connect(source_uri, uri=True) as source_db, \
            sqlite3.connect(destination) as backup_db:
        source_db.backup(backup_db)
        result = backup_db.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("SQLite backup integrity check failed")
        names = backup_db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        counts = {
            name: int(backup_db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            for (name,) in names
        }
    return counts


def _encrypt_age(source: Path, destination: Path, recipient: str) -> None:
    if shutil.which("age") is None:
        raise RuntimeError("age is required to create encrypted backups")
    if destination.exists():
        raise FileExistsError("backup destination already exists")
    subprocess.run(
        ["age", "--recipient", recipient, "--output", str(destination), str(source)],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.chmod(destination, 0o600)


def _write_manifest(backup: Path, source: str, counts: dict[str, int]) -> None:
    manifest = {
        "source": source,
        "encrypted_sha256": _digest(backup),
        "row_counts": counts,
    }
    path = backup.with_suffix(backup.suffix + ".json")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(manifest, indent=2) + "\n")


def _publish(encrypted: Path, destination: Path) -> None:
    os.chmod(encrypted, 0o600)
    os.link(encrypted, destination)
    encrypted.unlink()


def create_sqlite_backup(
    source: Path, destination: Path, recipient: str
) -> dict[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".isg-backup-", dir=destination.parent) as temp:
        os.chmod(temp, 0o700)
        plaintext = Path(temp) / "snapshot.sqlite"
        encrypted = Path(temp) / "snapshot.age"
        counts = sqlite_snapshot(source, plaintext)
        _encrypt_age(plaintext, encrypted, recipient)
        _publish(encrypted, destination)
    _write_manifest(destination, source.name, counts)
    return counts


def create_postgres_backup(
    service: str, destination: Path, recipient: str
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", service):
        raise ValueError("invalid PostgreSQL service name")
    if not os.environ.get("PGSERVICEFILE") or not os.environ.get("PGSERVICE"):
        raise RuntimeError("configure a protected libpq service file before backup")
    if shutil.which("pg_dump") is None or shutil.which("pg_restore") is None:
        raise RuntimeError("pg_dump and pg_restore are required")
    import psycopg
    from psycopg import sql

    with psycopg.connect(f"service={service}", connect_timeout=5) as connection:
        tables = connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname=current_schema()"
        ).fetchall()
        counts = {
            name: int(connection.execute(
                sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(name))
            ).fetchone()[0])
            for (name,) in tables
        }
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".isg-backup-", dir=destination.parent) as temp:
        os.chmod(temp, 0o700)
        plaintext = Path(temp) / "snapshot.dump"
        encrypted = Path(temp) / "snapshot.age"
        subprocess.run(
            [
                "pg_dump", "--no-password", "--format=custom", "--no-owner", "--no-acl",
                f"--dbname=service={service}", f"--file={plaintext}",
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        os.chmod(plaintext, 0o600)
        subprocess.run(
            ["pg_restore", "--list", str(plaintext)],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        _encrypt_age(plaintext, encrypted, recipient)
        _publish(encrypted, destination)
    _write_manifest(destination, f"postgres-service:{service}", counts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create an encrypted InstaStoryGo database backup.")
    parser.add_argument("--source", choices=("sqlite", "postgres"), required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--age-recipient", required=True)
    parser.add_argument("--confirm-source-backup", action="store_true")
    parser.add_argument("--sqlite-file", type=Path)
    parser.add_argument("--pg-service")
    args = parser.parse_args()
    if not args.confirm_source_backup:
        parser.error("pass --confirm-source-backup only after approval for this source")
    try:
        if args.source == "sqlite":
            if args.sqlite_file is None:
                parser.error("--sqlite-file is required for SQLite backups")
            counts = create_sqlite_backup(
                args.sqlite_file, args.destination, args.age_recipient
            )
            print(json.dumps({"backup": args.destination.name, "row_counts": counts}))
        else:
            if args.pg_service is None:
                parser.error("--pg-service is required for PostgreSQL backups")
            create_postgres_backup(args.pg_service, args.destination, args.age_recipient)
            print(json.dumps({"backup": args.destination.name, "validated": True}))
    except Exception as exc:  # noqa: BLE001 - keep potentially sensitive details out of output
        print(f"backup failed ({type(exc).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
