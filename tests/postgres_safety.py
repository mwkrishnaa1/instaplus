from __future__ import annotations

import os
import re
from collections.abc import Mapping
from urllib.parse import parse_qsl, unquote, urlsplit

CONFIRMATION_ENV = "ISG_CONFIRM_DISPOSABLE_TEST_DATABASE"
REMOTE_HOST_ENV = "ISG_DISPOSABLE_TEST_DATABASE_HOST"
_PRODUCTION_MARKER = re.compile(
    r"(?:^|[._-])(?:prod(?:uction)?|preprod(?:uction)?|live|primary|render|stage|staging)"
    r"(?:$|[._-]|\d)",
    re.IGNORECASE,
)
_TEST_MARKER = re.compile(
    r"(?:^|[._-])(?:test|testing|disposable|ci|tmp|temp)(?:$|[._-])",
    re.IGNORECASE,
)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_TARGET_OVERRIDE_QUERY_KEYS = {"host", "hostaddr", "dbname", "database", "port", "service",
                               "servicefile"}


class PostgresTestSafetyError(ValueError):
    """Raised when PostgreSQL test configuration is missing or unsafe."""


def validate_postgres_test_target(
    environ: Mapping[str, str] | None = None,
) -> str:
    values = os.environ if environ is None else environ
    url = values.get("TEST_DATABASE_URL", "").strip()
    if not url:
        raise PostgresTestSafetyError(
            "TEST_DATABASE_URL is required; PostgreSQL tests were not started."
        )
    if values.get(CONFIRMATION_ENV) != "1":
        raise PostgresTestSafetyError(
            f"Set {CONFIRMATION_ENV}=1 only after verifying the target is disposable."
        )

    try:
        parsed = urlsplit(url)
        port = parsed.port
        host = (parsed.hostname or "").lower()
        database = unquote(parsed.path.lstrip("/"))
        query_keys = {key.lower() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
    except ValueError:
        raise PostgresTestSafetyError(
            "TEST_DATABASE_URL must be a valid PostgreSQL URL with a host and database name."
        ) from None

    if query_keys & _TARGET_OVERRIDE_QUERY_KEYS:
        raise PostgresTestSafetyError(
            "TEST_DATABASE_URL may not override its host, port, database, or service in query parameters."
        )

    if (
        parsed.scheme.lower() not in {"postgres", "postgresql"}
        or not host
        or not database
        or port == 0
        or "/" in database
        or parsed.fragment
    ):
        raise PostgresTestSafetyError(
            "TEST_DATABASE_URL must be a valid PostgreSQL URL with a host and database name."
        )

    if _PRODUCTION_MARKER.search(host) or _PRODUCTION_MARKER.search(database):
        raise PostgresTestSafetyError(
            "Refusing a PostgreSQL test target with a production-like host or database name."
        )

    if not _TEST_MARKER.search(database):
        raise PostgresTestSafetyError(
            "Refusing a PostgreSQL test target without a test/disposable database name."
        )

    if host not in _LOOPBACK_HOSTS:
        verified_host = values.get(REMOTE_HOST_ENV, "").strip().lower().rstrip(".")
        if not verified_host or verified_host != host:
            raise PostgresTestSafetyError(
                f"Remote PostgreSQL tests require {REMOTE_HOST_ENV} to match the verified disposable host."
            )

    return url
