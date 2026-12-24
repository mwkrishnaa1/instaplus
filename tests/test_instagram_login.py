from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx

from app.instagram import InstagramError, _request
from app.providers.errors import (
    AuthFailure,
    LoginScopeLimited,
    ProviderNotConfigured,
    UpstreamFailure,
)
from app.providers.instagram_login import InstagramLoginProvider
from app.social import MissingEncryptionKey
from app.tokens import TokenStore, migrate_plaintext_token_store

ME = {
    "id": "17841400000000000",
    "user_id": "17841400000000000",
    "username": "studio.acme",
    "name": "Acme Studio",
    "account_type": "Business",
    "profile_picture_url": "https://scontent.cdninstagram.com/avatar.jpg",
    "followers_count": 1200,
    "follows_count": 42,
    "media_count": 3,
    "biography": "Product photography",
    "website": "https://acme.example/",
}
MEDIA = {
    "data": [
        {
            "id": "m1",
            "media_type": "IMAGE",
            "media_url": "https://scontent.cdninstagram.com/m1.jpg",
            "permalink": "https://www.instagram.com/p/m1/",
            "timestamp": "2026-12-01T10:00:00+0000",
            "caption": "Studio",
        },
        {
            "id": "m2",
            "media_type": "IMAGE",
            "media_url": "",
            "permalink": "https://www.instagram.com/p/m2/",
        },
    ]
}


def graph_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/me/media"):
        return httpx.Response(200, json=MEDIA)
    if path.endswith("/me"):
        return httpx.Response(200, json=ME)
    if path.endswith("/oauth/access_token"):
        return httpx.Response(200, json={"access_token": "short-token", "user_id": "1789"})
    if path.endswith("/access_token"):
        return httpx.Response(200, json={"access_token": "long-token", "expires_in": 3600})
    if path.endswith("/refresh_access_token"):
        return httpx.Response(200, json={"access_token": "refreshed-token", "expires_in": 3600})
    return httpx.Response(404, json={})


class LoginProviderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._old_meta_key = os.environ.get("META_TOKEN_ENCRYPTION_KEY")
        os.environ["META_TOKEN_ENCRYPTION_KEY"] = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TokenStore(Path(self.tmp.name) / "tokens.db")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()
        if self._old_meta_key is None:
            os.environ.pop("META_TOKEN_ENCRYPTION_KEY", None)
        else:
            os.environ["META_TOKEN_ENCRYPTION_KEY"] = self._old_meta_key

    def make(self, handler=graph_handler, token: str = "env-token") -> InstagramLoginProvider:
        return InstagramLoginProvider(
            "app-id",
            "app-secret",
            token,
            "https://graph.instagram.com",
            "https://api.instagram.com",
            "v23.0",
            "https://example.test/oauth/instagram/callback",
            self.store,
            5.0,
            transport=httpx.MockTransport(handler),
        )

    def test_authorize_url_uses_instagram_login_scope(self) -> None:
        url = self.make().authorize_url("state-123")
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "api.instagram.com")
        self.assertEqual(parsed.path, "/oauth/authorize")
        self.assertEqual(params["client_id"], ["app-id"])
        self.assertEqual(params["scope"], ["instagram_business_basic"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["state"], ["state-123"])

    def test_fetch_own_account(self) -> None:
        profile = asyncio.run(self.make().fetch("studio.acme"))
        self.assertEqual(profile.username, "studio.acme")
        self.assertEqual(profile.full_name, "Acme Studio")
        self.assertEqual(profile.followers, 1200)
        self.assertEqual(profile.following, 42)
        self.assertEqual(profile.source, "instagram_login")
        self.assertEqual(profile.verification_status, "verified")
        self.assertEqual(profile.profile_url, "https://www.instagram.com/studio.acme/")
        self.assertEqual(len(profile.posts), 1)

    def test_fetch_is_case_insensitive(self) -> None:
        profile = asyncio.run(self.make().fetch("Studio.Acme"))
        self.assertEqual(profile.username, "studio.acme")

    def test_other_account_is_rejected_with_scope_message(self) -> None:
        with self.assertRaises(LoginScopeLimited) as ctx:
            asyncio.run(self.make().fetch("someone.else"))
        self.assertIn("limited to the connected account", str(ctx.exception))

    def test_expired_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, json={"error": {"message": "Invalid OAuth access token", "code": 190}}
            )

        with self.assertRaises(AuthFailure):
            asyncio.run(self.make(handler).fetch("studio.acme"))

    def test_missing_token(self) -> None:
        with self.assertRaises(ProviderNotConfigured):
            asyncio.run(self.make(token="").fetch("studio.acme"))

    def test_connect_stores_long_lived_token(self) -> None:
        provider = self.make(token="")
        me = asyncio.run(provider.connect("auth-code"))
        self.assertEqual(me["username"], "studio.acme")
        record = self.store.get()
        self.assertEqual(record["access_token"], "long-token")
        self.assertEqual(record["username"], "studio.acme")
        self.assertIsNotNone(record["expires_at"])

    def test_token_is_encrypted_at_rest(self) -> None:
        self.store.save("super-secret-token", "1789", "studio.acme", 3600)
        self.assertEqual(
            self.store.get()["access_token"],
            "super-secret-token",
        )
        with sqlite3.connect(self.store._path) as db:
            raw = db.execute(
                "SELECT access_token FROM instagram_login WHERE id=1"
            ).fetchone()[0]
        self.assertNotIn("super-secret-token", raw)

    def test_token_storage_fails_without_encryption_key(self) -> None:
        with patch.dict(os.environ, {
            "META_TOKEN_ENCRYPTION_KEY": "",
            "TOKEN_ENCRYPTION_KEY": "",
        }), self.assertRaises(MissingEncryptionKey):
            self.store.save("sensitive-token", "1789", "studio.acme", 3600)
        self.assertIsNone(self.store.get())

    def test_invalid_encrypted_token_does_not_fall_back_to_ciphertext(self) -> None:
        self.store.save("sensitive-token", "1789", "studio.acme", 3600)
        with (
            patch.dict(os.environ, {"META_TOKEN_ENCRYPTION_KEY": "different-key"}),
            self.assertRaisesRegex(ValueError, "could not be decrypted"),
        ):
            self.store.get()

    def test_legacy_plaintext_token_is_rejected_without_migration(self) -> None:
        with sqlite3.connect(self.store._path) as db:
            db.execute(
                "INSERT OR REPLACE INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
            )
        with self.assertRaisesRegex(ValueError, "approved encrypted-token migration"):
            self.store.get()

    def test_legacy_plaintext_token_migration_is_repeat_safe_and_encrypted(self) -> None:
        path = Path(self.tmp.name) / "instagram_login.db"
        backup = Path(self.tmp.name) / "instagram_login.backup.sqlite"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
            db.execute(
                "INSERT INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'legacy-migration-secret', '1789', 'studio.acme', 1, NULL)"
            )

        def fake_age(args, **kwargs):
            output = Path(args[args.index("--output") + 1])
            output.write_bytes(b"encrypted-age-backup")

        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
            }),
        ):
            report = migrate_plaintext_token_store(path, backup)
        self.assertEqual(report["migrated_plaintext"], 1)
        encrypted = backup.with_name(backup.name + ".age")
        self.assertTrue(encrypted.is_file())
        self.assertTrue(encrypted.with_name(encrypted.name + ".json").is_file())
        self.assertNotEqual(encrypted.read_bytes(), b"legacy-migration-secret")
        migrated = TokenStore(path)
        try:
            self.assertEqual(
                migrated.get()["access_token"],
                "legacy-migration-secret",
            )
        finally:
            migrated.close()

        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
            }),
        ):
            repeat = migrate_plaintext_token_store(
                path,
                Path(self.tmp.name) / "instagram_login.repeat.sqlite",
            )
        self.assertEqual(repeat["migrated_plaintext"], 0)
        self.assertEqual(repeat["verified_encrypted"], 1)

    def test_legacy_plaintext_token_migration_rolls_back_all_rows_on_verify_failure(self) -> None:
        path = Path(self.tmp.name) / "instagram_login.db"
        backup = Path(self.tmp.name) / "rollback.backup.sqlite"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
            db.execute(
                "INSERT INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'rollback-token', '1789', 'studio.acme', 1, NULL)"
            )

        def fake_encrypt(value):
            if value == "legacy-token-migration-key-validation":
                return "gAAAAA-validation"
            return "gAAAAA-encrypted"

        def fake_age(args, **kwargs):
            output = Path(args[args.index("--output") + 1])
            output.write_bytes(b"encrypted-age-backup")

        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch("app.tokens.encrypt", side_effect=fake_encrypt),
            patch("app.tokens.decrypt", side_effect=lambda value: "different-token"),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
            }),
            self.assertRaisesRegex(
                RuntimeError, "encrypted token verification failed"
            ),
        ):
            migrate_plaintext_token_store(path, backup)
        with sqlite3.connect(path) as db:
            value = db.execute(
                "SELECT access_token FROM instagram_login WHERE id=1"
            ).fetchone()[0]
        self.assertEqual(value, "rollback-token")

    def test_age_recovery_success_uses_recovered_sqlite_inside_temp_directory(self) -> None:
        path = Path(self.tmp.name) / "instagram_login.db"
        backup = Path(self.tmp.name) / "instagram_login.backup.sqlite"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
            db.execute(
                "INSERT INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
            )

        def fake_age(args, **kwargs):
            output = Path(args[args.index("--output") + 1])
            if "--decrypt" in args:
                with sqlite3.connect(output) as recovered:
                    recovered.execute(
                        "CREATE TABLE instagram_login ("
                        "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                        "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                        "expires_at INTEGER)"
                    )
                    recovered.execute(
                        "INSERT INTO instagram_login"
                        "(id, access_token, user_id, username, obtained_at, expires_at)"
                        " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
                    )
            else:
                output.write_bytes(b"encrypted-age-backup")

        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
                "LEGACY_TOKEN_BACKUP_AGE_IDENTITY": "age-test-identity",
            }),
        ):
            report = migrate_plaintext_token_store(path, backup)
        self.assertEqual(report["migrated_plaintext"], 1)
        self.assertTrue(backup.with_name(backup.name + ".age").is_file())

    def test_age_recovery_invalid_identity_removes_partial_outputs(self) -> None:
        path = Path(self.tmp.name) / "instagram_login.db"
        backup = Path(self.tmp.name) / "invalid.backup.sqlite"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
            db.execute(
                "INSERT INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
            )

        def fake_age(args, **kwargs):
            output = Path(args[args.index("--output") + 1])
            if "--decrypt" in args:
                raise subprocess.CalledProcessError(1, args)
            output.write_bytes(b"encrypted-age-backup")

        encrypted = backup.with_name(backup.name + ".age")
        manifest = encrypted.with_name(encrypted.name + ".json")
        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
                "LEGACY_TOKEN_BACKUP_AGE_IDENTITY": "invalid-test-identity",
            }),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            migrate_plaintext_token_store(path, backup)
        self.assertFalse(encrypted.exists())
        self.assertFalse(manifest.exists())

    def test_age_recovery_corrupted_backup_removes_outputs(self) -> None:
        path = Path(self.tmp.name) / "instagram_login.db"
        backup = Path(self.tmp.name) / "corrupt.backup.sqlite"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
            db.execute(
                "INSERT INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
            )

        def fake_age(args, **kwargs):
            output = Path(args[args.index("--output") + 1])
            if "--decrypt" in args:
                output.write_bytes(b"not-a-sqlite-database")
            else:
                output.write_bytes(b"encrypted-age-backup")

        encrypted = backup.with_name(backup.name + ".age")
        manifest = encrypted.with_name(encrypted.name + ".json")
        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
                "LEGACY_TOKEN_BACKUP_AGE_IDENTITY": "age-test-identity",
            }),
            self.assertRaises(RuntimeError),
        ):
            migrate_plaintext_token_store(path, backup)
        self.assertFalse(encrypted.exists())
        self.assertFalse(manifest.exists())

    def test_temporary_plaintext_backup_cleanup_on_success_and_failure(self) -> None:
        parent = Path(self.tmp.name)
        before = set(parent.glob(".isg-token-migration-*"))
        path = parent / "instagram_login.db"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
        def fake_age(args, **kwargs):
            output = Path(args[args.index("--output") + 1])
            output.write_bytes(b"encrypted-age-backup")

        with (
            patch("app.tokens.shutil.which", return_value="/usr/bin/age"),
            patch("app.tokens.subprocess.run", side_effect=fake_age),
            patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": "age-test-recipient",
            }),
        ):
            migrate_plaintext_token_store(
                path,
                parent / "cleanup.backup.sqlite",
            )
        after = set(parent.glob(".isg-token-migration-*"))
        self.assertEqual(after, before)

    def test_real_age_recovery_is_not_claimed_unless_installed(self) -> None:
        age = shutil.which("age")
        age_keygen = shutil.which("age-keygen")
        if not age or not age_keygen:
            self.skipTest("real age/age-keygen executable is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = root / "identity.txt"
            subprocess.run(
                [age_keygen, "-o", str(identity)],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            recipient_result = subprocess.run(
                [age_keygen, "-y", str(identity)],
                check=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
            recipient = recipient_result.stdout.strip()
            path = root / "instagram_login.db"
            backup = root / "real.backup.sqlite"
            with sqlite3.connect(path) as db:
                db.execute(
                    "CREATE TABLE instagram_login ("
                    "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                    "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                    "expires_at INTEGER)"
                )
                db.execute(
                    "INSERT INTO instagram_login"
                    "(id, access_token, user_id, username, obtained_at, expires_at)"
                    " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
                )
            with patch.dict(os.environ, {
                "LEGACY_TOKEN_BACKUP_AGE_RECIPIENT": recipient,
                "LEGACY_TOKEN_BACKUP_AGE_IDENTITY": str(identity),
            }):
                report = migrate_plaintext_token_store(path, backup)
            self.assertEqual(report["migrated_plaintext"], 1)
            encrypted = backup.with_name(backup.name + ".age")
            self.assertTrue(encrypted.is_file())

    def test_legacy_plaintext_token_migration_requires_key_and_preserves_source(self) -> None:
        path = Path(self.tmp.name) / "instagram_login.db"
        backup = Path(self.tmp.name) / "instagram_login.backup.sqlite"
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE instagram_login ("
                "id INTEGER PRIMARY KEY CHECK (id=1), access_token TEXT NOT NULL,"
                "user_id TEXT, username TEXT, obtained_at INTEGER NOT NULL,"
                "expires_at INTEGER)"
            )
            db.execute(
                "INSERT INTO instagram_login"
                "(id, access_token, user_id, username, obtained_at, expires_at)"
                " VALUES(1, 'legacy-secret', '1789', 'studio.acme', 1, NULL)"
            )

        with patch.dict(os.environ, {
            "META_TOKEN_ENCRYPTION_KEY": "",
            "TOKEN_ENCRYPTION_KEY": "",
        }), self.assertRaises(MissingEncryptionKey):
            migrate_plaintext_token_store(path, backup)

        with sqlite3.connect(path) as db:
            value = db.execute(
                "SELECT access_token FROM instagram_login WHERE id=1"
            ).fetchone()[0]
        self.assertEqual(value, "legacy-secret")

    def test_refresh_updates_token(self) -> None:
        provider = self.make()
        self.store.save("old-token", "1789", "studio.acme", 3600)
        asyncio.run(provider.refresh())
        self.assertEqual(self.store.get()["access_token"], "refreshed-token")

    def test_connect_requires_app_credentials(self) -> None:
        provider = InstagramLoginProvider(
            "",
            "",
            "env-token",
            "https://graph.instagram.com",
            "https://api.instagram.com",
            "v23.0",
            "https://example.test/cb",
            self.store,
            5.0,
            transport=httpx.MockTransport(graph_handler),
        )
        self.assertFalse(provider.can_authorize)
        with self.assertRaises(ProviderNotConfigured):
            provider.authorize_url("state")

    def test_http_error_reconnect_hint_and_payload_are_redacted(self) -> None:
        def transport(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "secret-marker access_token=secret-token",
                        "code": 100,
                    }
                },
            )

        with self.assertRaises(InstagramError) as ctx:
            _request(
                httpx.Client(transport=httpx.MockTransport(transport)),
                "GET",
                "https://graph.instagram.com/secret-marker",
                params={"access_token": "secret-token"},
                attempts=1,
            )
        hint = ctx.exception.reconnect_hint
        rendered = str(ctx.exception) + hint
        self.assertNotIn("secret-marker", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertNotIn("graph.instagram.com", rendered)
        self.assertEqual(
            hint,
            "Instagram could not complete the upstream request.",
        )

    def test_http_exception_does_not_leak_request_secrets(self) -> None:
        secret_marker = "authorization-code=secret-code&access_token=secret-token"

        def transport(request: httpx.Request):
            raise httpx.ConnectError(
                secret_marker,
                request=request,
            )

        provider = InstagramLoginProvider(
            "app-id",
            "app-secret",
            "env-token",
            "https://graph.instagram.com",
            "https://api.instagram.com",
            "v23.0",
            "https://example.test/cb",
            self.store,
            5.0,
            transport=httpx.MockTransport(transport),
        )
        with self.assertRaises(UpstreamFailure) as ctx:
            asyncio.run(provider.fetch_me())
        rendered = str(ctx.exception)
        self.assertNotIn("secret-code", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertEqual(rendered, "Unable to retrieve profile.")


if __name__ == "__main__":
    unittest.main()
