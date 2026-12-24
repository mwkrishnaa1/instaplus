from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

SOURCE_TABLES: dict[str, tuple[str, ...]] = {
    "accounts.db": ("users", "sessions"),
    "marketplace.db": (
        "creator_profiles", "brand_profiles", "creator_snapshots", "brand_snapshots",
        "campaigns", "applications", "collaborations", "deliverables", "payments",
        "shortlists", "audit",
    ),
    "evidence.db": ("metric_snapshots", "media_items"),
    "billing.db": (
        "subscriptions", "subscription_orders", "mandates", "webhook_events",
        "usage_counters",
    ),
    "social.db": (
        "social_accounts", "oauth_tokens", "oauth_states", "instagram_sync_logs",
    ),
    "competitors.db": ("competitor_accounts", "competitor_snapshots"),
    "jobs.db": ("jobs",),
    "conversations.db": ("conversations", "conversation_messages"),
    "notifications.db": ("notifications",),
    "lookups.db": ("lookups",),
    "instagram_login.db": ("instagram_login",),
    "unified_login.db": ("instagram_login",),
}

TABLE_ORDER = (
    "users", "sessions", "creator_profiles", "brand_profiles", "creator_snapshots",
    "brand_snapshots", "campaigns", "applications", "collaborations", "deliverables",
    "payments", "shortlists", "audit", "metric_snapshots", "media_items",
    "subscriptions", "subscription_orders", "mandates", "webhook_events", "usage_counters",
    "social_accounts", "oauth_tokens", "oauth_states", "instagram_sync_logs",
    "competitor_accounts", "competitor_snapshots", "jobs", "conversations",
    "conversation_messages", "notifications", "lookups", "instagram_login", "unified_login",
)


class ImportSafetyError(RuntimeError):
    pass


def validate_target(url: str, environ: dict[str, str]) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        database = parsed.path.lstrip("/").lower()
        _ = parsed.port
    except ValueError:
        raise ImportSafetyError("migration target URL is malformed") from None
    if parsed.scheme not in {"postgres", "postgresql"} or not host or not database:
        raise ImportSafetyError("migration target must be a PostgreSQL URL with host and database")
    if parsed.query or parsed.fragment:
        raise ImportSafetyError("migration target URL may not contain overrides")
    if re.search(r"prod|production|live|instastorygo|render", host + " " + database):
        raise ImportSafetyError("production-like migration targets are not allowed")
    if not re.search(r"test|migration|disposable|scratch", database):
        raise ImportSafetyError("migration target database name must identify a disposable database")
    if environ.get("ISG_CONFIRM_DISPOSABLE_MIGRATION") != "1":
        raise ImportSafetyError("explicit disposable migration confirmation is required")
    if host not in {"localhost", "127.0.0.1", "::1"} and \
            environ.get("ISG_DISPOSABLE_MIGRATION_HOST") != host:
        raise ImportSafetyError("remote migration host is not explicitly approved")
    return host, database


def _source_rows(source_dir: Path) -> dict[str, list[dict[str, object]]]:
    rows_by_table: dict[str, list[dict[str, object]]] = {}
    for filename, tables in SOURCE_TABLES.items():
        path = source_dir / filename
        if not path.is_file():
            continue
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as source:
            source.row_factory = sqlite3.Row
            for table in tables:
                exists = source.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                rows = [dict(row) for row in source.execute(f'SELECT * FROM "{table}"')]
                target_table = (
                    "unified_login" if filename == "unified_login.db" else table
                )
                if target_table in rows_by_table:
                    raise ImportSafetyError("multiple source files map to one target table")
                rows_by_table[target_table] = rows
    return rows_by_table


def _validate_tokens(
    rows_by_table: dict[str, list[dict[str, object]]]
) -> dict[tuple[str, object], str]:
    from app.social import decrypt, encrypt

    legacy_plaintext: dict[tuple[str, object], str] = {}
    for table in ("oauth_tokens", "instagram_login", "unified_login"):
        for row in rows_by_table.get(table, []):
            column = "ciphertext" if table == "oauth_tokens" else "access_token"
            value = row.get(column)
            if not isinstance(value, str):
                raise ImportSafetyError("token source contains an invalid value")
            if value.startswith("gAAAAA"):
                decrypt(value)
            else:
                if row.get("id") is None:
                    raise ImportSafetyError("legacy token row has no stable identifier")
                legacy_plaintext[(table, row.get("id"))] = value
                row[column] = encrypt(value)
    return legacy_plaintext


def _primary_key_columns(target: object, table: str) -> list[str]:
    rows = target.execute(
        "SELECT kcu.column_name FROM information_schema.key_column_usage kcu"
        " JOIN information_schema.table_constraints tc"
        " ON tc.constraint_name=kcu.constraint_name AND tc.table_schema=kcu.table_schema"
        " WHERE tc.constraint_type='PRIMARY KEY' AND tc.table_schema=current_schema()"
        " AND tc.table_name=%s ORDER BY kcu.ordinal_position",
        (table,),
    ).fetchall()
    return [row["column_name"] for row in rows]


def _key_digest(values: list[tuple[object, ...]]) -> str:
    canonical = sorted(json.dumps(value, separators=(",", ":"), sort_keys=True)
                       for value in values)
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()


def _verify_relationships(target: object) -> list[str]:
    rows = target.execute(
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
        table = row["table_name"]
        column = row["column_name"]
        referenced_table = row["referenced_table"]
        referenced_column = row["referenced_column"]
        if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)
                   for value in (table, column, referenced_table, referenced_column)):
            failures.append("invalid foreign-key identifier")
            continue
        orphan = target.execute(
            f'SELECT COUNT(*) AS count FROM "{table}" child'
            f' WHERE child."{column}" IS NOT NULL'
            f' AND NOT EXISTS (SELECT 1 FROM "{referenced_table}" parent'
            f' WHERE parent."{referenced_column}"=child."{column}")'
        ).fetchone()["count"]
        if int(orphan):
            failures.append(f"{table}.{column}")
    return failures


def _verify_sequences(target: object, table_names: tuple[str, ...] = TABLE_ORDER) -> list[str]:
    failures = []
    for table in table_names:
        exists = target.execute(
            "SELECT to_regclass(%s) AS name", (table,)
        ).fetchone()["name"]
        if not exists:
            continue
        sequence = target.execute(
            "SELECT pg_get_serial_sequence(%s, 'id') AS name", (table,)
        ).fetchone()["name"]
        if not sequence:
            continue
        maximum = target.execute(
            f'SELECT MAX(id) AS value FROM "{table}"'
        ).fetchone()["value"]
        if maximum is None:
            continue
        state = target.execute(
            "SELECT last_value, is_called FROM " + sequence
        ).fetchone()
        if state is None or int(state["last_value"]) < int(maximum):
            failures.append(table)
    return failures


def import_rows(
    rows_by_table: dict[str, list[dict[str, object]]],
    target: object,
    legacy_plaintext: dict[tuple[str, object], str],
) -> dict[str, dict[str, object]]:
    from app.social import decrypt

    report: dict[str, dict[str, object]] = {}
    with target.transaction():
        for table in TABLE_ORDER:
            if table not in rows_by_table:
                continue
            rows = rows_by_table.get(table, [])
            primary_key = _primary_key_columns(target, table)
            if not primary_key:
                raise ImportSafetyError(f"target table has no primary key: {table}")
            if not rows:
                report[table] = {
                    "inserted": 0,
                    "source_count": 0,
                    "source_key_sha256": _key_digest([]),
                    "primary_key": primary_key,
                }
                continue
            columns = list(rows[0])
            if any(list(row) != columns for row in rows):
                raise ImportSafetyError("source rows do not have a consistent schema")
            column_sql = ", ".join(f'"{column}"' for column in columns)
            placeholders = ", ".join(["%s"] * len(columns))
            insert_sql = (
                f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders})'
                " ON CONFLICT DO NOTHING"
            )
            imported = 0
            for row in rows:
                values = tuple(row[column] for column in columns)
                cursor = target.execute(insert_sql, values)
                if cursor.rowcount:
                    imported += 1
                    continue
                where = " AND ".join(f'"{column}"=%s' for column in primary_key)
                existing = target.execute(
                    f'SELECT {column_sql} FROM "{table}" WHERE {where}',
                    tuple(row[column] for column in primary_key),
                ).fetchone()
                token_column = "ciphertext" if table == "oauth_tokens" else "access_token"
                legacy_token = legacy_plaintext.get((table, row.get("id")))
                different = existing is None
                if existing is not None:
                    different = any(
                        existing[column] != row[column]
                        for column in columns
                        if not (legacy_token is not None and column == token_column)
                    )
                    if legacy_token is not None and not different:
                        try:
                            different = decrypt(existing[token_column]) != legacy_token
                        except (TypeError, ValueError):
                            different = True
                if different:
                    raise ImportSafetyError(f"conflicting target row in table {table}")
            report[table] = {
                "inserted": imported,
                "source_count": len(rows),
                "source_key_sha256": _key_digest(
                    [tuple(row[column] for column in primary_key) for row in rows]
                ),
                "primary_key": primary_key,
            }
        target.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for table, table_report in report.items():
            if not rows_by_table[table] or "id" not in rows_by_table[table][0]:
                continue
            sequence = target.execute(
                "SELECT pg_get_serial_sequence(%s, 'id') AS name", (table,)
            ).fetchone()["name"]
            if sequence:
                maximum = target.execute(f'SELECT MAX(id) AS value FROM "{table}"').fetchone()[
                    "value"
                ]
                target.execute(
                    "SELECT setval(%s::regclass, %s, %s)",
                    (sequence, max(int(maximum or 1), 1), maximum is not None),
                )
    for table, table_report in report.items():
        primary_key = table_report["primary_key"]
        columns = ", ".join(f'"{column}"' for column in primary_key)
        order = ", ".join(f'"{column}"' for column in primary_key)
        rows = target.execute(
            f'SELECT {columns} FROM "{table}" ORDER BY {order}'
        ).fetchall()
        destination_digest = _key_digest(
            [tuple(row[column] for column in primary_key) for row in rows]
        )
        if destination_digest != table_report["source_key_sha256"]:
            raise ImportSafetyError(f"primary-key reconciliation failed for {table}")
        table_report["destination_count"] = len(rows)
        table_report["destination_key_sha256"] = destination_digest
        table_report.pop("primary_key")
    relationship_failures = _verify_relationships(target)
    if relationship_failures:
        raise ImportSafetyError(
            "orphaned foreign-key references found after import"
        )
    sequence_failures = _verify_sequences(target)
    if sequence_failures:
        raise ImportSafetyError("destination sequence reconciliation failed")
    report["__integrity__"] = {
        "foreign_key_orphans": 0,
        "sequence_mismatches": 0,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Import legacy SQLite data into isolated PostgreSQL.")
    parser.add_argument("--source-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="perform the import")
    parser.add_argument(
        "--confirm-disposable-database",
        action="store_true",
        help="confirm that the explicit migration target is disposable",
    )
    args = parser.parse_args()
    try:
        rows_by_table = _source_rows(args.source_dir)
        if not rows_by_table:
            raise ImportSafetyError("no recognized SQLite source databases were found")
        legacy_plaintext = _validate_tokens(rows_by_table)
        if not args.apply:
            print(json.dumps({
                "mode": "dry-run",
                "tables": {table: len(rows) for table, rows in rows_by_table.items()},
                "token_values": "validated in memory; never displayed",
            }, sort_keys=True))
            return 0
        if not args.confirm_disposable_database:
            raise ImportSafetyError("explicit disposable-target confirmation is required")
        url = os.environ.get("MIGRATION_TARGET_DATABASE_URL", "").strip()
        if not url:
            raise ImportSafetyError("MIGRATION_TARGET_DATABASE_URL is required; no fallback is used")
        validate_target(url, dict(os.environ))
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(url, row_factory=dict_row, connect_timeout=5) as target:
            report = import_rows(rows_by_table, target, legacy_plaintext)
            print(json.dumps({
                "mode": "apply",
                "reconciliation": report,
                "token_values": "decryptability verified in memory; never displayed",
            }, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001 - never print database or token details
        print(f"import failed ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
