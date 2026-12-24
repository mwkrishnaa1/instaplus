from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from app.db import Migrations, _is_production_environment, connect, is_postgres


def migration_catalog():
    from app.accounts import SCHEMA as accounts
    from app.billing import SCHEMA as billing
    from app.billing import _upgrade_subscription_expiry
    from app.competitors import SCHEMA as competitors
    from app.competitors import _upgrade_sync_state
    from app.conversations import SCHEMA as conversations
    from app.evidence import SCHEMA as evidence
    from app.evidence import (
        _upgrade_media_metric_availability,
        _upgrade_metric_provenance,
    )
    from app.jobs import SCHEMA as jobs
    from app.market import SCHEMA as market
    from app.notifications import SCHEMA as notifications
    from app.social import SCHEMA as social
    from app.social import _upgrade_social_constraints
    from app.store import SCHEMA as lookups
    from app.tokens import schema_for

    return {
        "accounts": {1: accounts},
        "market": {1: market},
        "evidence": {
            1: evidence,
            2: ("media_metric_availability_v2", _upgrade_media_metric_availability),
            3: ("metric_source_provenance_v3", _upgrade_metric_provenance),
        },
        "billing": {
            1: billing,
            2: ("subscription_expiry_and_cancellation_columns_v2",
                _upgrade_subscription_expiry),
        },
        "social": {
            1: social,
            2: ("social_account_state_and_token_foreign_key_v2",
                _upgrade_social_constraints),
        },
        "jobs": {1: jobs},
        "competitors": {1: competitors, 2: ("competitor_sync_state_v2", _upgrade_sync_state)},
        "conversations": {1: conversations},
        "notifications": {1: notifications},
        "lookups": {1: lookups},
        "instagram_login": {1: schema_for("instagram_login")},
        "unified_login": {1: schema_for("unified_login")},
    }


def _status(conn, catalog: dict) -> dict[str, object]:
    if is_postgres():
        exists = bool(conn.execute(
            "SELECT to_regclass('db_migrations') AS name"
        ).fetchone()["name"])
    else:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='db_migrations'"
        ).fetchone() is not None
    if not exists:
        return {"ledger": "missing", "components": {}}
    components = {}
    for component, migrations in catalog.items():
        rows = conn.execute(
            "SELECT version, checksum FROM db_migrations WHERE component=? ORDER BY version",
            (component,),
        ).fetchall()
        applied = {int(row["version"]): row["checksum"] for row in rows}
        expected = {}
        for version, migration in migrations.items():
            signature = migration if isinstance(migration, str) else migration[0]
            expected[version] = hashlib.sha256(signature.encode("utf-8")).hexdigest()
        components[component] = {
            "applied_versions": sorted(applied),
            "pending_versions": sorted(set(expected) - set(applied)),
            "missing_applied_versions": sorted(
                set(range(1, max(applied or {0}) + 1)) - set(applied)
            ),
            "checksum_mismatches": sorted(
                version for version in applied.keys() & expected.keys()
                if applied[version] != expected[version]
            ),
        }
    return {"ledger": "present", "components": components}


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect or apply versioned database migrations.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--status", action="store_true")
    action.add_argument("--apply", action="store_true")
    action.add_argument("--render-test-apply", action="store_true",
                        help="apply only to the allowlisted instaplus-import test database")
    action.add_argument("--render-test-status", action="store_true",
                        help="show status only for the allowlisted instaplus-import test database")
    parser.add_argument("--confirm-apply", action="store_true")
    parser.add_argument("--confirm-production-migrations", action="store_true")
    parser.add_argument("--confirm-production-read-only", action="store_true")
    parser.add_argument("--approval-reference", default="")
    args = parser.parse_args()

    render_test_apply = args.render_test_apply
    render_test_status = args.render_test_status
    render_test_mode = render_test_apply or render_test_status
    production = _is_production_environment()

    if render_test_mode:
        # This one-off exception is intentionally bound to one Render test
        # service and one disposable database. Never broaden this allowlist.
        if os.environ.get("RENDER_SERVICE_ID", "").strip() != "srv-dcme86f40ujc73am3300":
            print("render test migration rejected (service allowlist)")
            return 2
        if os.environ.get("ISG_RENDER_TEST_MIGRATIONS") != "1":
            print("render test migration rejected (explicit opt-in missing)")
            return 2
        url = os.environ.get("DATABASE_URL", "").strip()
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower()
            database = parsed.path.lstrip("/").lower()
        except ValueError:
            print("render test migration rejected (database URL malformed)")
            return 2
        allowed_hosts = {
            "dpg-dcmeb3142hec73eb3k10-a",
            "dpg-dcmeb3142hec73eb3k10-a.singapore-postgres.render.com",
        }
        if (parsed.scheme not in {"postgres", "postgresql"}
                or host not in allowed_hosts
                or database != "instaplus_test_db"
                or parsed.fragment):
            print("render test migration rejected (database allowlist)")
            return 2
        args.apply = render_test_apply
        args.status = render_test_status
        args.confirm_apply = render_test_apply
        args.confirm_production_migrations = render_test_apply
        args.confirm_production_read_only = render_test_status
        args.approval_reference = "render-test-allowlist:srv-dcme86f40ujc73am3300"
    else:
        url = os.environ.get("MIGRATION_TARGET_DATABASE_URL", "").strip()
        if not url:
            print("MIGRATION_TARGET_DATABASE_URL is required; no fallback is used.")
            return 2
    if args.apply and not args.confirm_apply:
        print("migration application requires --confirm-apply.")
        return 2
    if production and (
        not args.approval_reference.strip()
    ):
        print("production database access requires an approval reference.")
        return 2
    if production and args.apply and not args.confirm_production_migrations:
        print("production migrations require explicit approval.")
        return 2
    if production and args.status and not args.confirm_production_read_only:
        print("production status checks require explicit read-only approval.")
        return 2
    if not production:
        try:
            from scripts.db_import import validate_target

            validate_target(url, dict(os.environ))
        except Exception as exc:  # noqa: BLE001 - do not disclose target details
            print(f"migration target rejected ({type(exc).__name__})")
            return 2

    os.environ["DATABASE_URL"] = url
    try:
        conn = connect(Path("data") / "migration-status-unused.db")
        try:
            catalog = migration_catalog()
            if args.status:
                print(json.dumps(_status(conn, catalog), sort_keys=True))
                return 0
            applied = {}
            for component, migrations in catalog.items():
                applied[component] = Migrations(
                    conn, component, allow_production=production
                ).run(migrations)
            print(json.dumps({"applied_versions": applied}, sort_keys=True))
            return 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - do not disclose database errors
        print(f"migration command failed ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
