from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from ..tokens import TokenStore
from .base import Profile
from .errors import (
    AccountNotFound,
    LoginScopeLimited,
    NameSearchUnsupported,
    ProviderNotConfigured,
    UpstreamFailure,
    classify_graph_error,
)
from .normalize import collect_media, is_http_url, safe_int, safe_text

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")

ME_FIELDS = (
    "id,user_id,username,name,account_type,profile_picture_url,"
    "followers_count,follows_count,media_count,biography,website"
)
MEDIA_FIELDS = (
    "id,media_type,media_product_type,media_url,thumbnail_url,permalink,"
    "timestamp,caption,like_count,comments_count,"
    "children{id,media_type,media_url,thumbnail_url}"
)
SCOPE = "instagram_business_basic"


class InstagramLoginProvider:
    """Instagram API with Instagram Login (no Facebook Page required).

    Business Login for Instagram grants access to the authorising professional
    account only. Meta exposes Business Discovery for the Facebook Login setup
    exclusively, so looking up other accounts is rejected with a specific
    message instead of returning partial or invented data.
    """

    name = "instagram_login"
    label = "Instagram API with Instagram Login"
    supports_name_search = False

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        access_token: str,
        api_base: str,
        auth_base: str,
        version: str,
        redirect_uri: str,
        token_store: TokenStore,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._env_token = access_token
        self._api_base = api_base.rstrip("/")
        self._auth_base = auth_base.rstrip("/")
        self._version = version
        self._redirect_uri = redirect_uri
        self._store = token_store
        self._timeout = timeout
        self._transport = transport

    @property
    def can_authorize(self) -> bool:
        return bool(self._app_id and self._app_secret)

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
                "no Instagram Login token; connect an account via /oauth/instagram/start"
            )
        return token

    def authorize_url(self, state: str) -> str:
        if not self.can_authorize:
            raise ProviderNotConfigured("missing IG_LOGIN_APP_ID or IG_LOGIN_APP_SECRET")
        query = urlencode(
            {
                "client_id": self._app_id,
                "redirect_uri": self._redirect_uri,
                "response_type": "code",
                "scope": SCOPE,
                "state": state,
            }
        )
        return f"{self._auth_base}/oauth/authorize?{query}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.request(
                    method, url, params=params, data=data, headers=headers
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
            raise UpstreamFailure("unexpected Instagram Login response")
        return payload

    async def _fetch_me_with(self, token: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"{self._api_base}/{self._version}/me",
            params={"fields": ME_FIELDS},
            token=token,
        )

    async def fetch_me(self) -> dict[str, Any]:
        return await self._fetch_me_with(self._token())

    async def fetch_media(self) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"{self._api_base}/{self._version}/me/media",
            params={"fields": MEDIA_FIELDS, "limit": 25},
            token=self._token(),
        )

    async def validate_credentials(self) -> dict[str, Any]:
        return await self.fetch_me()

    async def _exchange_long_lived(self, short_token: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"{self._api_base}/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self._app_secret,
                "access_token": short_token,
            },
        )

    async def connect(self, code: str) -> dict[str, Any]:
        """Exchange an authorization code, store the long-lived token, return /me."""
        if not self.can_authorize:
            raise ProviderNotConfigured("missing IG_LOGIN_APP_ID or IG_LOGIN_APP_SECRET")

        short = await self._request(
            "POST",
            f"{self._auth_base}/oauth/access_token",
            data={
                "client_id": self._app_id,
                "client_secret": self._app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": self._redirect_uri,
                "code": code,
            },
        )
        short_token = safe_text(short.get("access_token"))
        if not short_token:
            raise UpstreamFailure("token exchange returned no access_token")

        long_lived = await self._exchange_long_lived(short_token)
        token = safe_text(long_lived.get("access_token")) or short_token
        expires_in = safe_int(long_lived.get("expires_in"))

        me = await self._fetch_me_with(token)
        self._store.save(
            token,
            safe_text(me.get("user_id")) or safe_text(me.get("id")),
            safe_text(me.get("username")),
            expires_in,
        )
        return me

    async def refresh(self) -> dict[str, Any]:
        payload = await self._request(
            "GET",
            f"{self._api_base}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": self._token()},
        )
        token = safe_text(payload.get("access_token"))
        if not token:
            raise UpstreamFailure("refresh returned no access_token")
        record = self._store.get() or {}
        self._store.save(
            token,
            record.get("user_id"),
            record.get("username"),
            safe_int(payload.get("expires_in")),
        )
        return payload

    def disconnect(self) -> None:
        self._store.clear()

    def _profile(
        self, me: dict[str, Any], media: dict[str, Any], requested: str
    ) -> Profile:
        returned = safe_text(me.get("username"))
        if not returned:
            raise UpstreamFailure("Instagram Login response missing username")
        avatar = me.get("profile_picture_url")
        website = me.get("website")
        return Profile(
            requested_username=requested,
            username=returned,
            full_name=safe_text(me.get("name")),
            avatar=avatar if is_http_url(avatar) else None,
            biography=safe_text(me.get("biography")),
            website=website if is_http_url(website) else None,
            followers=safe_int(me.get("followers_count")),
            following=safe_int(me.get("follows_count")),
            posts_count=safe_int(me.get("media_count")),
            stories=[],
            highlights=[],
            posts=collect_media(media.get("data")),
            source=self.name,
            source_label=self.label,
            retrieved_at=int(time.time()),
            verification_status="verified",
            profile_url=f"https://www.instagram.com/{returned}/",
            stories_supported=False,
        )

    async def fetch(self, username: str) -> Profile:
        target = username.strip().lstrip("@").lower()
        if not USERNAME_RE.match(target):
            raise AccountNotFound("invalid username")

        me = await self.fetch_me()
        returned = safe_text(me.get("username"))
        if not returned:
            raise UpstreamFailure("Instagram Login response missing username")
        if returned.lower() != target:
            raise LoginScopeLimited()
        media = await self.fetch_media()
        return self._profile(me, media, target)

    async def search(self, query: str) -> list[Profile]:
        raise NameSearchUnsupported("Instagram Login has no account search")
