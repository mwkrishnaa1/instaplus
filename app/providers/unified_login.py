from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from ..tokens import TokenStore
from .base import Profile
from .errors import (
    AccountNotAssigned,
    AccountNotFound,
    NameSearchUnsupported,
    ProviderNotConfigured,
    UpstreamFailure,
    classify_graph_error,
)
from .normalize import collect_media, is_http_url, safe_int, safe_text

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")

PROFILE_FIELDS = (
    "username,name,biography,website,profile_picture_url,"
    "followers_count,follows_count,media_count"
)
MEDIA_FIELDS = (
    "id,media_type,media_product_type,media_url,thumbnail_url,permalink,"
    "timestamp,caption,like_count,comments_count,"
    "children{id,media_type,media_url,thumbnail_url}"
)


class UnifiedLoginProvider:
    """Instagram API with Unified Login (Facebook Login for Business).

    The login flow returns a code that is exchanged for a Business Integration
    System User Access Token. That token only covers the Instagram accounts the
    client shared with the app, so lookups are limited to
    ``/me/assigned_instagram_accounts``.
    """

    name = "unified_login"
    label = "Instagram API with Unified Login"
    supports_name_search = False

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        config_id: str,
        access_token: str,
        api_base: str,
        version: str,
        redirect_uri: str,
        token_store: TokenStore,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._config_id = config_id
        self._env_token = access_token
        self._api_base = api_base.rstrip("/")
        self._version = version
        self._redirect_uri = redirect_uri
        self._store = token_store
        self._timeout = timeout
        self._transport = transport

    @property
    def can_authorize(self) -> bool:
        return bool(self._app_id and self._app_secret and self._config_id)

    @property
    def connected(self) -> bool:
        return bool(self._token_or_none())

    @property
    def enabled(self) -> bool:
        return self.can_authorize or bool(self._env_token)

    def _token_or_none(self) -> str | None:
        record = self._store.get()
        if record and record["access_token"]:
            return record["access_token"]
        return self._env_token or None

    def _token(self) -> str:
        token = self._token_or_none()
        if not token:
            raise ProviderNotConfigured(
                "no Unified Login token; connect an account via /auth/start"
            )
        return token

    def authorize_url(self, state: str) -> str:
        if not self.can_authorize:
            raise ProviderNotConfigured(
                "missing IG_UNIFIED_APP_ID, IG_UNIFIED_APP_SECRET or IG_UNIFIED_CONFIG_ID"
            )
        query = urlencode(
            {
                "client_id": self._app_id,
                "config_id": self._config_id,
                "redirect_uri": self._redirect_uri,
                "response_type": "code",
                "state": state,
                "prompt": "login",
            }
        )
        return f"https://www.facebook.com/{self._version}/dialog/oauth?{query}"

    async def _get(
        self,
        path: str,
        params: dict[str, Any],
        token: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.get(
                    f"{self._api_base}/{self._version}{path}",
                    params=params,
                    headers=headers,
                )
        except httpx.HTTPError:
            raise UpstreamFailure("transport request failed") from None

        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        if response.status_code != 200:
            raise classify_graph_error(response.status_code, payload)
        if not isinstance(payload, dict):
            raise UpstreamFailure("unexpected Unified Login response")
        return payload

    async def assigned_accounts(self, token: str | None = None) -> list[dict[str, Any]]:
        payload = await self._get(
            "/me/assigned_instagram_accounts",
            {"fields": "id,username"},
            token=token or self._token(),
        )
        return [item for item in payload.get("data") or [] if isinstance(item, dict)]

    async def validate_credentials(self) -> dict[str, Any]:
        accounts = await self.assigned_accounts()
        return {"assigned_accounts": accounts}

    async def connect(self, code: str) -> list[dict[str, Any]]:
        if not self.can_authorize:
            raise ProviderNotConfigured("Unified Login OAuth is not configured")

        payload = await self._get(
            "/oauth/access_token",
            {
                "client_id": self._app_id,
                "client_secret": self._app_secret,
                "redirect_uri": self._redirect_uri,
                "code": code,
            },
        )
        token = safe_text(payload.get("access_token"))
        if not token:
            raise UpstreamFailure("token exchange returned no access_token")

        accounts = await self.assigned_accounts(token)
        first = accounts[0] if accounts else {}
        self._store.save(
            token,
            safe_text(first.get("id")),
            safe_text(first.get("username")),
            None,
        )
        return accounts

    def disconnect(self) -> None:
        self._store.clear()

    async def fetch(self, username: str) -> Profile:
        target = username.strip().lstrip("@").lower()
        if not USERNAME_RE.match(target):
            raise AccountNotFound("invalid username")

        accounts = await self.assigned_accounts()
        match = next(
            (
                item
                for item in accounts
                if str(item.get("username") or "").lower() == target
            ),
            None,
        )
        if not match:
            raise AccountNotAssigned()

        account_id = safe_text(match.get("id"))
        if not account_id:
            raise UpstreamFailure("assigned account missing id")

        token = self._token()
        profile = await self._get(
            f"/{account_id}", {"fields": PROFILE_FIELDS}, token=token
        )
        media = await self._get(
            f"/{account_id}/media",
            {"fields": MEDIA_FIELDS, "limit": 25},
            token=token,
        )

        returned = safe_text(profile.get("username")) or target
        avatar = profile.get("profile_picture_url")
        website = profile.get("website")
        return Profile(
            requested_username=target,
            username=returned,
            full_name=safe_text(profile.get("name")),
            avatar=avatar if is_http_url(avatar) else None,
            biography=safe_text(profile.get("biography")),
            website=website if is_http_url(website) else None,
            followers=safe_int(profile.get("followers_count")),
            following=safe_int(profile.get("follows_count")),
            posts_count=safe_int(profile.get("media_count")),
            stories=[],
            highlights=[],
            posts=collect_media(media.get("data")),
            source=self.name,
            source_label=self.label,
            retrieved_at=int(time.time()),
            verification_status=(
                "verified" if returned.lower() == target else "mismatch"
            ),
            profile_url=f"https://www.instagram.com/{returned}/",
            stories_supported=False,
        )

    async def search(self, query: str) -> list[Profile]:
        raise NameSearchUnsupported("Unified Login has no username search")
