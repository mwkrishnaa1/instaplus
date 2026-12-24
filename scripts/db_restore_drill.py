from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _target() -> tuple[str, str, str, str]:
    host = os.environ.get("PGHOST", "").strip().lower()
    database = os.environ.get("PGDATABASE", "").strip().lower()
    user = os.environ.get("PGUSER", "").strip()
    port = os.environ.get("PGPORT", "5432").strip()
    if not host or not user or not re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", database):
        raise ValueError("restore target host, database, and user must be configured")
    if re.search(r"prod|production|live|instastorygo|render", host + " " + database):
        raise ValueError("production-like restore targets are not allowed")
    if not re.search(r"test|restore|disposable|scratch", database):
        raise ValueError("restore target database name must identify a disposable database")
    if os.environ.get("ISG_CONFIRM_DISPOSABLE_RESTORE") != "1":
        raise ValueError("explicit disposable restore confirmation is required")
    if host not in {"localhost", "127.0.0.1", "::1"} and \
            os.environ.get("ISG_DISPOSABLE_RESTORE_HOST", "").strip().lower() != host:
        raise ValueError("remote restore host is not explicitly approved")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("invalid restore target port")
    return host, database, user, port


def _verify_tokens(connection) -> int:
    from app.social import decrypt

    checked = 0
    for table, column in (
        ("oauth_tokens", "ciphertext"),
        ("instagram_login", "access_token"),
        ("unified_login", "access_token"),
    ):
        exists = connection.execute(
            "SELECT to_regclass(%s) AS name", (table,)
        ).fetchone()["name"]
        if not exists:
            continue
        rows = connection.execute(f'SELECT "{column}" FROM "{table}"').fetchall()
        for row in rows:
            value = row[column]
            if not isinstance(value, str) or not value.startswith("gAAAAA"):
                raise ValueError("restored token table contains legacy plaintext")
            decrypt(value)
            checked += 1
    return checked


def _verify_foreign_keys(connection) -> list[str]:
    rows = connection.execute(
        "SELECT tc.table_name AS table_name, kcu.column_name AS column_name,"
        " ccu.table_name AS referenced_table, ccu.column_name AS referenced_column"
        " FROM information_schema.table_constraints tc"
        " JOIN information_schema.key_column_usage kcu"
        " ON tc.constraint_name=kcu.constraint_name AND tc.table_schema=kcu.table_schema"
        " JOIN information_schema.constraint_column_usage ccu"
        " ON tc.constraint_name=ccu.constraint_name AND tc.table_schema=ccu.table_schema"
        " WHERE tc.constraint_type='FOREIGN KEY'"
        " AND tc.table_schema=current_schema()"
    ).fetchall()
    failures = []
    for row in rows:
        identifiers = (
            row["table_name"], row["column_name"],
            row["referenced_table"], row["referenced_column"],
        )
        if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)
                   for value in identifiers):
            failures.append("invalid foreign-key identifier")
            continue
        table, column, referenced_table, referenced_column = identifiers
        orphan = connection.execute(
            f'SELECT COUNT(*) AS count FROM "{table}" child'
            f' WHERE child."{column}" IS NOT NULL'
            f' AND NOT EXISTS (SELECT 1 FROM "{referenced_table}" parent'
            f' WHERE parent."{referenced_column}"=child."{column}")'
        ).fetchone()["count"]
        if int(orphan):
            failures.append(f"{table}.{column}")
    return failures


def _verify_sequences(connection) -> list[str]:
    rows = connection.execute(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema=current_schema() AND table_type='BASE TABLE'"
    ).fetchall()
    failures = []
    for row in rows:
        table = row["table_name"]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            continue
        sequence = connection.execute(
            "SELECT pg_get_serial_sequence(%s, 'id') AS name", (table,)
        ).fetchone()["name"]
        if not sequence:
            continue
        column = connection.execute(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_schema=current_schema() AND table_name=%s AND column_name='id'",
            (table,),
        ).fetchone()
        if not column:
            continue
        maximum = connection.execute(
            f'SELECT MAX(id) AS value FROM "{table}"'
        ).fetchone()["value"]
        if maximum is not None:
            state = connection.execute(
                "SELECT last_value, is_called FROM " + sequence
            ).fetchone()
            if state is None or int(state["last_value"]) < int(maximum):
                failures.append(table)
    return failures


def restore_drill(backup: Path, identity: Path) -> dict[str, object]:
    if not backup.is_file() or not identity.is_file():
        raise FileNotFoundError("backup artifact or age identity file is unavailable")
    manifest_path = backup.with_suffix(backup.suffix + ".json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("encrypted_sha256") != _digest(backup):
        raise ValueError("encrypted backup checksum does not match its manifest")
    if shutil.which("age") is None or shutil.which("pg_restore") is None:
        raise RuntimeError("age and pg_restore are required")
    host, database, user, port = _target()

    import psycopg
    from psycopg import sql

    with psycopg.connect(
        host=host, dbname=database, user=user, port=int(port), connect_timeout=5
    ) as connection:
        existing_tables = connection.execute(
            "SELECT tablename FROM pg_tables"
            " WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
        ).fetchall()
        if existing_tables:
            raise ValueError("restore target must be a newly created empty database")
        connection.commit()
        with tempfile.TemporaryDirectory(prefix=".isg-restore-") as temporary:
            os.chmod(temporary, 0o700)
            dump = Path(temporary) / "restore.dump"
            subprocess.run(
                [
                    "age", "--decrypt", "--identity", str(identity),
                    "--output", str(dump), str(backup),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            os.chmod(dump, 0o600)
            subprocess.run(
                ["pg_restore", "--list", str(dump)],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            command = [
                "pg_restore", "--single-transaction", "--exit-on-error", "--no-owner",
                "--no-acl", f"--host={host}", f"--port={port}", f"--username={user}",
                f"--dbname={database}", str(dump),
            ]
            subprocess.run(
                command,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
        restored_counts: dict[str, int] = {}
        for table, expected in manifest.get("row_counts", {}).items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
                raise ValueError("backup manifest contains an invalid table name")
            actual = connection.execute(
                sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(table))
            ).fetchone()[0]
            if int(actual) != int(expected):
                raise ValueError(f"restored row-count mismatch for table {table}")
            restored_counts[table] = int(actual)
        token_rows_checked = _verify_tokens(connection)
        foreign_key_failures = _verify_foreign_keys(connection)
        if foreign_key_failures:
            raise ValueError("restored database contains orphaned foreign-key references")
        sequence_failures = _verify_sequences(connection)
        if sequence_failures:
            raise ValueError("restored database has sequence mismatches")
        unvalidated = connection.execute(
            "SELECT conname FROM pg_constraint"
            " WHERE convalidated=false"
        ).fetchall()
        if unvalidated:
            raise ValueError("restored database contains unvalidated constraints")
    return {
        "target": f"{host}/{database}",
        "row_counts": restored_counts,
        "token_rows_decryptable": True,
        "token_rows_checked": token_rows_checked,
        "foreign_key_orphans": 0,
        "sequence_mismatches": 0,
        "constraints_validated": True,
        "source_unchanged": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Restore an encrypted backup to a disposable DB.")
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--age-identity", type=Path, required=True)
    parser.add_argument("--confirm-empty-disposable-target", action="store_true")
    args = parser.parse_args()
    if not args.confirm_empty_disposable_target:
        parser.error("confirm the target is a new disposable database before restore")
    try:
        print(json.dumps(restore_drill(args.backup, args.age_identity), sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - never expose database or token details
        print(f"restore drill failed ({type(exc).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
