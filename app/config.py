from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


def load_dotenv(path: Path) -> int:
    """Load KEY=VALUE pairs from a .env file.

    Real environment variables always win, so deployment settings are never
    overwritten by a stray file.
    """
    if not path.is_file():
        return 0
    loaded = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value else default
    except ValueError:
        return default


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(value) if value else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    provider: str
    ig_access_token: str
    ig_business_account_id: str
    ig_api_version: str
    ig_graph_base: str
    ig_login_app_id: str
    ig_login_app_secret: str
    ig_login_access_token: str
    ig_login_api_base: str
    ig_login_auth_base: str
    ig_login_version: str
    ig_login_redirect_uri: str
    unified_app_id: str
    unified_app_secret: str
    unified_config_id: str
    unified_access_token: str
    unified_api_base: str
    unified_version: str
    unified_redirect_uri: str
    oauth_setup_key: str
    meta_app_id: str
    meta_app_secret: str
    meta_redirect_uri: str
    meta_login_config_id: str
    meta_token_encryption_key: str
    meta_graph_version: str
    third_party_url: str
    third_party_key: str
    third_party_name_search: bool
    cache_ttl: int
    request_timeout: float
    rate_limit: int
    base_url: str
    data_dir: str
    contact_email: str

    @property
    def graph_configured(self) -> bool:
        return bool(self.ig_access_token and self.ig_business_account_id)

    @property
    def third_party_configured(self) -> bool:
        return bool(self.third_party_url and self.third_party_key)

    @property
    def ig_login_oauth_ready(self) -> bool:
        return bool(self.ig_login_app_id and self.ig_login_app_secret)

    @property
    def ig_login_configured(self) -> bool:
        return self.ig_login_oauth_ready or bool(self.ig_login_access_token)

    @property
    def unified_oauth_ready(self) -> bool:
        return bool(
            self.unified_app_id and self.unified_app_secret and self.unified_config_id
        )

    @property
    def unified_configured(self) -> bool:
        return self.unified_oauth_ready or bool(self.unified_access_token)


load_dotenv(Path(__file__).resolve().parent.parent / ".env")


@lru_cache
def get_settings() -> Settings:
    base_url = os.getenv("BASE_URL", "https://instastorygo.com").rstrip("/")
    return Settings(
        provider=os.getenv("PROVIDER", "auto").strip().lower() or "auto",
        ig_access_token=os.getenv("IG_ACCESS_TOKEN", "").strip(),
        ig_business_account_id=os.getenv("IG_BUSINESS_ACCOUNT_ID", "").strip(),
        ig_api_version=os.getenv("IG_API_VERSION", "v21.0").strip(),
        ig_graph_base=os.getenv("IG_GRAPH_BASE", "https://graph.facebook.com").strip(),
        ig_login_app_id=os.getenv("IG_LOGIN_APP_ID", "").strip(),
        ig_login_app_secret=os.getenv("IG_LOGIN_APP_SECRET", "").strip(),
        ig_login_access_token=os.getenv("IG_LOGIN_ACCESS_TOKEN", "").strip(),
        ig_login_api_base=os.getenv(
            "IG_LOGIN_API_BASE", "https://graph.instagram.com"
        ).strip(),
        ig_login_auth_base=os.getenv(
            "IG_LOGIN_AUTH_BASE", "https://api.instagram.com"
        ).strip(),
        ig_login_version=os.getenv("IG_LOGIN_VERSION", "v23.0").strip(),
        ig_login_redirect_uri=os.getenv(
            "IG_LOGIN_REDIRECT_URI", f"{base_url}/auth/callback"
        ).strip(),
        unified_app_id=os.getenv("IG_UNIFIED_APP_ID", "").strip(),
        unified_app_secret=os.getenv("IG_UNIFIED_APP_SECRET", "").strip(),
        unified_config_id=os.getenv("IG_UNIFIED_CONFIG_ID", "").strip(),
        unified_access_token=os.getenv("IG_UNIFIED_ACCESS_TOKEN", "").strip(),
        unified_api_base=os.getenv(
            "IG_UNIFIED_API_BASE", "https://graph.facebook.com"
        ).strip(),
        unified_version=os.getenv("IG_UNIFIED_VERSION", "v23.0").strip(),
        unified_redirect_uri=os.getenv(
            "IG_UNIFIED_REDIRECT_URI", f"{base_url}/auth/callback"
        ).strip(),
        oauth_setup_key=os.getenv("OAUTH_SETUP_KEY", "").strip(),
        meta_app_id=os.getenv("META_APP_ID", "").strip(),
        meta_app_secret=os.getenv("META_APP_SECRET", "").strip(),
        meta_redirect_uri=os.getenv("META_REDIRECT_URI", "").strip(),
        meta_login_config_id=os.getenv("META_LOGIN_CONFIG_ID", "").strip(),
        meta_token_encryption_key=os.getenv(
            "META_TOKEN_ENCRYPTION_KEY",
            os.getenv("TOKEN_ENCRYPTION_KEY", ""),
        ).strip(),
        meta_graph_version=(
            os.getenv("META_GRAPH_API_VERSION", "")
            or os.getenv("META_GRAPH_VERSION", "v27.0")
        ).strip(),
        third_party_url=os.getenv("THIRD_PARTY_API_URL", "").strip(),
        third_party_key=os.getenv("THIRD_PARTY_API_KEY", "").strip(),
        third_party_name_search=os.getenv("THIRD_PARTY_NAME_SEARCH", "").lower()
        in ("1", "true", "yes"),
        cache_ttl=_as_int(os.getenv("CACHE_TTL_PROFILE"), 900),
        request_timeout=_as_float(os.getenv("REQUEST_TIMEOUT"), 15.0),
        rate_limit=_as_int(os.getenv("RATE_LIMIT_PER_MINUTE"), 60),
        base_url=base_url,
        data_dir=os.getenv("DATA_DIR", "data"),
        contact_email=os.getenv("CONTACT_EMAIL", "").strip(),
    )
