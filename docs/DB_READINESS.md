# Database Production Readiness

This document records source-level facts and the safe operational design for
DB-00 through DB-10. It does not establish which database contains production
records. No production database, Render setting, secret, or data file was
inspected to prepare it.

## Source inventory

| Source | Current storage | Business data / tables | Target |
| --- | --- | --- | --- |
| `accounts.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `users`, `sessions` | PostgreSQL |
| `marketplace.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `creator_profiles`, `brand_profiles`, snapshots, `campaigns`, `applications`, `collaborations`, `deliverables`, `payments`, `shortlists`, `audit` | PostgreSQL |
| `evidence.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `metric_snapshots`, `media_items` | PostgreSQL |
| `billing.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `subscriptions`, `subscription_orders`, `mandates`, `webhook_events`, `usage_counters` | PostgreSQL |
| `social.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `social_accounts`, `oauth_tokens`, `oauth_states`, `instagram_sync_logs` | PostgreSQL |
| `jobs.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `jobs` | PostgreSQL |
| `competitors.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `competitor_accounts`, `competitor_snapshots` | PostgreSQL |
| `conversations.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `conversations`, `conversation_messages` | PostgreSQL |
| `notifications.db` | SQLite unless `DATABASE_URL` selects PostgreSQL | `notifications` | PostgreSQL |
| `lookups.db` | SQLite in development; uses `DATABASE_URL` in production | `lookups` audit rows | PostgreSQL |
| `instagram_login.db` | SQLite in development; uses `DATABASE_URL` in production | `instagram_login` token row | PostgreSQL table `instagram_login` |
| `unified_login.db` | SQLite in development; uses `DATABASE_URL` in production | `instagram_login` token row | PostgreSQL table `unified_login` |
| `cache.db` | SQLite, disposable | TTL cache entries only | Remains local/disposable; never import |
| `db_migrations` | Shared PostgreSQL ledger; one ledger per local SQLite file | Component versions, checksums, applied timestamps | Included with the configured database backup |

The paths above are derived from constructors in `app/main.py` and
`app/webapp.py`. SQLite files may have `-wal` and `-shm` sidecars while open.
Other derived business data includes the session digests, OAuth state, encrypted
OAuth token ciphertext, job payloads, payment and webhook state, AI conversation
history, lookup audit errors, imported media metrics, and evidence provenance.
Media files are not uploaded to local storage by the inspected application;
media URLs and metadata are stored in `media_items`.

`render.yaml` currently specifies `/tmp/data`, an optional `DATABASE_URL`, and
no PostgreSQL resource or persistent disk. This is committed configuration
evidence only, not proof of live Render configuration. On an ephemeral instance,
SQLite business stores in that directory can be lost at restart, replacement,
or deploy. Do not assume production data is present in any particular SQLite
file or PostgreSQL database. The shared `connect()` layer now rejects missing
production `DATABASE_URL` and non-PostgreSQL database URLs; SQLite remains
available for isolated development and tests. The TTL cache intentionally
remains a disposable local SQLite store.

## Source-of-truth inventory

Before any import, complete one row per source file in
[`templates/database-source-inventory.csv`](templates/database-source-inventory.csv).
Record presence and metadata only until the production data owner authorizes a
backup. Never put database URLs, passwords, encryption keys, tokens, or record
contents in the inventory. Hashes should be of encrypted backup artifacts, not
plaintext database exports.

## Backup and restore design

### SQLite

1. Obtain production approval and a write-freeze/cutover window.
2. Use `python -m scripts.db_backup --source sqlite --sqlite-file <source> --destination <new-file>.age --age-recipient <recipient> --confirm-source-backup`.
   The script uses `sqlite3.Connection.backup()` on a read-only source, runs
   `PRAGMA integrity_check`, encrypts with `age`, and writes counts/checksum
   metadata. It refuses to overwrite an artifact.
3. Confirm the encrypted artifact checksum and row-count manifest through a
   separate operator review. The script does not delete source files or WAL
   sidecars.
4. Keep the backup encryption key separate from `TOKEN_ENCRYPTION_KEY`; never
   rotate either key as part of a backup.

### PostgreSQL

1. Verify the exact target and its owner before connecting. Configure a
   protected libpq service file and run the same backup command with
   `--source postgres --pg-service <service-name>`. It uses custom-format
   `pg_dump`, validates the archive with `pg_restore --list`, and encrypts it
   before retention. Connection URLs are not command-line arguments.
2. Record server version, schema/migration state, row counts, and encrypted
   backup checksum without logging connection arguments.
3. Restore only to a newly provisioned isolated database, never over production.
   The restore drill must refuse nonempty targets and never use `pg_restore
   --clean`.
4. Validate constraints, primary-key digests, relationships, sequence positions,
   row counts, and token decryptability, and retain a redacted drill report.
5. Use provider-managed automated backups/PITR only after verifying that the
   selected plan actually supports them. The application cannot establish that
   capability from source code.

Proposed operational targets, pending owner and provider approval: encrypted
daily logical backups, 30-day daily retention plus 12 weekly restore points,
RPO at most 24 hours without PITR or 5 minutes with verified PITR, and RTO at
most 4 hours. These are proposals, not live backup settings.

## Migration and reconciliation gates

1. Verify production source files/databases and ownership from the Render
   dashboard; presence checks must not reveal values.
2. Preserve the existing encryption key and document which legacy token format
   each source uses. Token ciphertext is validated/decrypted only in memory.
   Missing or invalid keys stop the import; token values are never displayed.
3. Create and integrity-check immutable SQLite backups and a PostgreSQL backup
   before migration approval.
4. Run `python -m scripts.db_import --source-dir <backup-copy>` for dry-run
   inventory. Only after an independently provisioned disposable target has
   been migrated, use `--apply --confirm-disposable-database` with
   `MIGRATION_TARGET_DATABASE_URL`, `ISG_CONFIRM_DISPOSABLE_MIGRATION=1`, and
   exact-host approval for remote targets. The importer never falls back to
   `DATABASE_URL`, preserves IDs, reports counts/key digests, checks conflicts
   and constraints, and does not modify source files.
5. Freeze writes, take final backups, import in dependency order, reconcile,
   and only then request explicit cutover approval.
6. Keep the old sources read-only and retained through the agreed rollback
   window. Once PostgreSQL accepts new writes, switching back to old SQLite
   would lose those writes. Rollback therefore requires either a verified
   reverse-replay path or a forward repair; never discard post-cutover writes.

Schema changes use the `db_migrations` ledger, checksums, per-component version
numbers, per-version transactions, and a PostgreSQL advisory lock. Application
startup verifies migration status but does not apply pending production
migrations. `python -m scripts.db_migrate --apply --confirm-apply` is an
explicit operation; production additionally requires a production confirmation
and approval reference. The command has not been run against any database.

Token storage now shares the configured database layer. New writes require
`META_TOKEN_ENCRYPTION_KEY` or `TOKEN_ENCRYPTION_KEY` and use the same Fernet
implementation as connected social accounts. The former app-secret and
hardcoded development-key fallbacks are removed. Legacy plaintext token rows
are re-encrypted in memory by the importer; ciphertext must decrypt using the
preserved key. No key rotation is automatic.

Suggested import order: users and sessions; creator/brand profiles; campaigns
and related applications/collaborations/deliverables/payments; evidence and
competitors; subscriptions/orders/mandates/webhook events/usage; social
accounts/tokens/OAuth states/sync logs; jobs, notifications, conversations,
lookup audit, and separately namespaced legacy token rows. Dependencies must
be validated against the actual foreign keys before executing an import.

## Remediation status

The implementation now includes the following audit remediations:

- Migration catalogs reject non-contiguous versions and PostgreSQL application/status
  code reports missing ledger entries. PostgreSQL advisory locking and per-migration
  transactions remain in place; failures are recorded by exception and not by a
  migration ledger row.
- PostgreSQL test authorization now validates `TEST_DATABASE_URL` against the
  dedicated safety module and rejects mismatched private authorization calls.
- Pool construction and connection acquisition are sanitized into
  `DatabaseUnavailable`; pool and connection URLs are not included in messages.
- `/api/live` remains a process liveness response. `/api/ready` verifies
  encryption-key configuration, store connectivity, and migration-ledger state.
  `/api/health` remains backward-compatible and is informational, not a readiness gate.
- Competitor engagement calculations require both observed likes and comments and
  a positive observed follower count. Missing, invalid and legacy-unknown values do
  not become observed zeroes.
- Legacy plaintext single-account tokens are rejected instead of returned. New token
  writes remain Fernet-encrypted. Legacy plaintext rows require the approved importer
  migration with the stable preserved key.
- The importer performs primary-key reconciliation, foreign-key orphan checks,
  constraint checks and sequence checks before reporting success. Dry-run remains
  read-only with respect to destination data.
- Restore drills verify archive checksums, table counts, foreign-key orphans,
  unvalidated constraints, sequence positions and Fernet token decryptability before
  reporting success.

The following items remain implementation or operational gaps:

- No real PostgreSQL database was contacted. PostgreSQL migration, pool, importer,
  backup, restore and sequence behavior is BLOCKED until a separately approved
  disposable PostgreSQL test target is available.
- The host and database-name safeguards are heuristic. Exact host approval and the
  explicit disposable confirmation remain mandatory for remote targets.
- Production backup/PITR configuration, encryption-key custody, actual row counts,
  sequence state and cutover ownership are unknown and require manual approval.

### Token key operations

- Preserve the exact stable `META_TOKEN_ENCRYPTION_KEY` or
  `TOKEN_ENCRYPTION_KEY` value outside application data.
- Back up the key separately from database backups and encrypted backup artifacts.
- Do not rotate the key as part of database migration or restore.
- Key rotation requires a separately reviewed decrypt-old/encrypt-new migration,
  a verified backup, a maintenance window and a rollback copy of the old key.
- Recovered legacy plaintext tokens must be encrypted before import and never written
  to logs, reports or source/destination files as plaintext.

### Safe staging validation procedure

1. Provision a new disposable PostgreSQL database whose name and host meet the
   dedicated test/import/restore policies.
2. Set only the dedicated test or migration environment variables and explicitly
   approve the disposable target.
3. Run SQLite unit tests and the PostgreSQL test suite only against that target.
4. Use a copy of legacy SQLite files for dry-run/import testing. Never point the
   importer at production files or `DATABASE_URL`.
5. Run migration status, migration apply, import, encrypted backup and restore drill
   in separate disposable databases.
6. Review redacted reconciliation and restore reports; require zero orphan records,
   valid constraints, reconciled sequences and successful token decryptability.
7. Obtain explicit production approval before any production backup, migration,
   import, cutover or restart.

### Rollback and recovery

- Keep legacy SQLite sources read-only and retained through the rollback window.
- Keep new PostgreSQL writes and their final backup available before cutover.
- Restore should target only a new empty isolated database; it must not use
  `pg_restore --clean`.
- If cutover is interrupted, do not switch back and replay against stale SQLite
  sources while PostgreSQL has accepted writes. Prefer forward repair or a
  verified bidirectional replay approved outside this application.

## Test commands and validation

Safe local commands:

```text
python -m unittest <focused classes>
python -m unittest discover -s tests -q
python -m compileall -q app tests scripts
python -m ruff check app tests scripts
git diff --check
```

PostgreSQL integration command remains gated and is not run without a separately
approved disposable target:

```text
TEST_DATABASE_URL=<approved-disposable-url> \
ISG_CONFIRM_DISPOSABLE_TEST_DATABASE=1 \
python -m unittest tests.test_postgres -v
```

No PostgreSQL or production database was contacted during this remediation.

### Legacy plaintext token migration

Use [`scripts/migrate_legacy_tokens.py`](../scripts/migrate_legacy_tokens.py)
only on an explicitly approved local copy of `instagram_login.db` or
`unified_login.db`. The utility first requires a stable encryption key, creates
an online SQLite backup, starts an immediate transaction, encrypts plaintext
rows, validates existing ciphertext, and commits only after all rows succeed.
It never falls back to plaintext token use and never runs automatically.

Production execution requires an independently verified backup, stable key
custody, an approved maintenance window and a separate operator review. The
application cannot establish these facts from source code.

## Unknown production facts and approvals

Not verified: whether `DATABASE_URL` exists; which PostgreSQL service/database
is attached; which SQLite files contain records; disk mount and persistence;
token encryption-key presence/stability; backup/PITR plan; active deployment
commit; maintenance window; and production row counts. These facts require
manual dashboard verification and explicit approval before any production
connection, backup, import, migration, restore, or cutover. SQLite backup
functionality is locally testable; PostgreSQL backup, import, migration, pool,
and restore operations remain unverified until exercised against an approved,
independently verified disposable database.
