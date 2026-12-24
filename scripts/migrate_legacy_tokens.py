from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.tokens import migrate_plaintext_token_store


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate a legacy local SQLite token store to encrypted storage."
    )
    parser.add_argument("--sqlite-file", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--confirm-backup", action="store_true")
    parser.add_argument("--confirm-local-migration", action="store_true")
    args = parser.parse_args()
    if not args.confirm_backup:
        parser.error("confirm that the backup has separate operator approval")
    if not args.confirm_local_migration:
        parser.error("confirm that this source is an approved local SQLite copy")
    if args.sqlite_file.stem not in {"instagram_login", "unified_login"}:
        parser.error("only instagram_login.db and unified_login.db are supported")
    try:
        report = migrate_plaintext_token_store(args.sqlite_file, args.backup)
        print(json.dumps({"mode": "migrated", **report}, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001 - never print token or database details
        print(f"legacy token migration failed ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
