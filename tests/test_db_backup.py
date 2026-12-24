from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.db_backup import create_sqlite_backup, sqlite_snapshot


class SQLiteBackupTests(unittest.TestCase):
    def test_online_backup_includes_committed_wal_data_without_changing_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.db"
            destination = Path(tmp) / "backup.db"
            with sqlite3.connect(source) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, value TEXT)")
                connection.execute("INSERT INTO records(value) VALUES('preserved')")
            source_before = source.stat().st_size

            counts = sqlite_snapshot(source, destination)

            self.assertEqual(counts, {"records": 1})
            self.assertEqual(source.stat().st_size, source_before)
            with sqlite3.connect(destination) as backup:
                self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(backup.execute("SELECT value FROM records").fetchone()[0],
                                 "preserved")
            self.assertEqual(os.stat(destination).st_mode & 0o777, 0o600)

    def test_encrypted_backup_is_created_with_integrity_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.db"
            destination = Path(tmp) / "source.db.age"
            with sqlite3.connect(source) as connection:
                connection.execute(
                    "CREATE TABLE records (id INTEGER PRIMARY KEY, value TEXT)"
                )
                connection.execute(
                    "INSERT INTO records(value) VALUES('preserved')"
                )

            def fake_age(args, **kwargs):
                output = Path(args[args.index("--output") + 1])
                output.write_bytes(b"encrypted-age-artifact")

            with (
                patch("scripts.db_backup.shutil.which", return_value="/usr/bin/age"),
                patch("scripts.db_backup.subprocess.run", side_effect=fake_age),
            ):
                counts = create_sqlite_backup(
                    source, destination, "age-test-recipient"
                )

            self.assertEqual(counts, {"records": 1})
            self.assertTrue(destination.is_file())
            self.assertTrue(destination.with_suffix(destination.suffix + ".json").is_file())
            self.assertNotEqual(destination.read_bytes(), b"preserved")

    def test_existing_backup_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.db"
            destination = Path(tmp) / "backup.db"
            with sqlite3.connect(source) as connection:
                connection.execute("CREATE TABLE records (id INTEGER)")
            destination.write_bytes(b"existing")

            with self.assertRaises(FileExistsError):
                sqlite_snapshot(source, destination)

            self.assertEqual(destination.read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
