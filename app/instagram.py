from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlencode

import httpx

GRAPH = "https://graph.instagram.com"
AUTHORIZE = "https://www.instagram.com/oauth/authorize"
TOKEN_URL = "https://api.instagram.com/oauth/access_token"
SCOPES = ("instagram_business_basic", "instagram_business_manage_insights")
RATE_LIMIT_CODES = {4, 17, 32, 613, 80004}
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_PAGES = 10


class InstagramError(RuntimeError):
    def __init__(self, message: str, status: int = 0, payload: Any = None,
                 code: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload
        self.code = code

    @property
    def rate_limited(self) -> bool:
        return self.status == 429 or (self.code in RATE_LIMIT_CODES)

    @property
    def auth_failed(self) -> bool:
        """Meta codes for an expired, revoked or invalid token."""
        return self.status in (401, 403) or self.code in (102, 190, 463, 467)

    @property
    def reconnect_hint(self) -> str:
        if self.auth_failed:
            return "The Instagram token was rejected. Reconnect the account to continue."
        if self.status == 429 or self.rate_limited:
            return "Instagram is temporarily rate-limited. Try again later."
        if self.status or self.code is not None:
            return "Instagram could not complete the upstream request."
        return "Instagram is temporarily unavailable. Try again later."


def authorize_url(app_id: str, redirect_uri: str, state: str,
                  scopes: tuple[str, ...] = SCOPES) -> str:
    query = urlencode({
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": ",".join(scopes),
        "state": state,
    })
    return f"{AUTHORIZE}?{query}"


def _json(response: Any) -> Any:
    try:
        return response.json()
    except (AttributeError, TypeError, ValueError):  # pragma: no cover - defensive
        return {}


def _error_code(body: Any) -> int | None:
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        for key in ("code", "error_subcode"):
            if isinstance(error.get(key), int):
                return error[key]
    return None


def _request(client: Any, method: str, url: str, *, params: dict | None = None,
             data: dict | None = None, headers: dict | None = None,
             attempts: int = 3) -> Any:
    last_error: InstagramError | None = None
    for attempt in range(attempts):
        try:
            if method == "GET":
                try:
                    response = client.get(url, params=params, headers=headers)
                except TypeError:
                    response = client.get(url, params=params)
            else:
                try:
                    response = client.post(url, data=data, headers=headers)
                except TypeError:
                    response = client.post(url, data=data)
        except (httpx.HTTPError, TimeoutError, OSError):
            last_error = InstagramError("Instagram upstream transport failed")
            time.sleep(min(2 ** attempt, 4))
            continue
        body = _json(response)
        if response.status_code < 400:
            return body
        error = InstagramError("Instagram upstream request failed", response.status_code, body,
                               _error_code(body))
        if response.status_code in RETRY_STATUSES and attempt < attempts - 1:
            last_error = error
            time.sleep(min(2 ** attempt, 4))
            continue
        raise error
    raise last_error or InstagramError("request failed")


def exchange_code(client: Any, app_id: str, app_secret: str,
                  redirect_uri: str, code: str) -> dict[str, Any]:
    body = _request(client, "POST", TOKEN_URL, data={
        "client_id": app_id,
        "client_secret": app_secret,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": code,
    })
    if "access_token" not in body:
        raise InstagramError("code exchange failed", 200, body)
    return body


def long_lived_token(client: Any, app_secret: str, token: str) -> dict[str, Any]:
    body = _request(client, "GET", f"{GRAPH}/access_token", params={
        "grant_type": "ig_exchange_token",
        "client_secret": app_secret,
    }, headers={"Authorization": f"Bearer {token}"})
    if "access_token" not in body:
        raise InstagramError("long-lived exchange failed", 200, body)
    return body


def refresh_token(client: Any, token: str) -> dict[str, Any]:
    """Refresh a long-lived token (valid for tokens older than 24 hours)."""
    body = _request(client, "GET", f"{GRAPH}/refresh_access_token", params={
        "grant_type": "ig_refresh_token",
    }, headers={"Authorization": f"Bearer {token}"})
    if "access_token" not in body:
        raise InstagramError("refresh failed", 200, body)
    return body


def api_get(client: Any, path: str, token: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return _request(
        client,
        "GET",
        f"{GRAPH}/{path.lstrip('/')}",
        params=params,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )


def fetch_profile(client: Any, token: str) -> dict[str, Any]:
    return api_get(client, "me", token,
                   {"fields": "user_id,username,name,account_type,followers_count,"
                              "follows_count,media_count,profile_picture_url,biography,website"})


def fetch_media(client: Any, token: str, limit: int = 25,
                max_pages: int = MAX_PAGES) -> list[dict[str, Any]]:
    body = api_get(client, "me/media", token, {
        "fields": "id,caption,media_type,media_product_type,media_url,thumbnail_url,"
                  "permalink,timestamp,like_count,comments_count,"
                  "children{id,media_type,media_url,thumbnail_url}",
        "limit": limit,
    })
    items = list(body.get("data", []))
    pages = 1
    next_url = (body.get("paging") or {}).get("next")
    while next_url and pages < max_pages:
        page = _request(
            client,
            "GET",
            next_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        items.extend(page.get("data", []))
        next_url = (page.get("paging") or {}).get("next")
        pages += 1
    return items


def fetch_insights(client: Any, token: str, metrics: tuple[str, ...] = (
        "reach", "impressions", "profile_views")) -> dict[str, Any]:
    body = api_get(client, "me/insights", token, {"metric": ",".join(metrics), "period": "day"})
    values: dict[str, Any] = {}
    for item in body.get("data", []):
        points = item.get("values") or []
        if points:
            values[item["name"]] = points[-1].get("value")
    return values


def fetch_media_insights(client: Any, token: str, media_id: str,
                         metrics: tuple[str, ...] = ("reach", "impressions", "saved",
                                                     "shares")) -> dict[str, Any]:
    """Per-post insights. Meta returns only metrics this media type supports."""
    body = api_get(client, f"{media_id}/insights", token, {"metric": ",".join(metrics)})
    values: dict[str, Any] = {}
    for item in body.get("data", []):
        points = item.get("values") or []
        if points and isinstance(points[-1].get("value"), (int, float)):
            values[item["name"]] = points[-1]["value"]
    return values


def fetch_audience(client: Any, token: str) -> dict[str, Any]:
    """Audience demographics, only where Meta returns them for this account."""
    available: dict[str, Any] = {}
    for metric, key in (("audience_city", "cities"), ("audience_country", "countries"),
                        ("audience_gender_age", "gender_age")):
        try:
            body = api_get(client, "me/insights", token, {"metric": metric, "period": "lifetime"})
        except InstagramError as exc:
            if exc.rate_limited:
                raise
            continue
        for item in body.get("data", []):
            points = item.get("values") or []
            if points and isinstance(points[-1].get("value"), dict):
                available[key] = points[-1]["value"]
    return available


def sync_account(client: Any, token: str, evidence: Any, owner_type: str, owner_id: int,
                 captured_at: int | None = None) -> dict[str, Any]:
    """Pull authorised data and store it with an API_VERIFIED label."""
    stamp = captured_at or int(time.time())
    profile = fetch_profile(client, token)
    media = fetch_media(client, token)
    try:
        insights = fetch_insights(client, token)
    except InstagramError as exc:
        if exc.rate_limited:
            raise
        insights = {}
    try:
        audience = fetch_audience(client, token)
    except InstagramError as exc:
        if exc.rate_limited:
            raise
        audience = {}
    metrics = {"followers": profile.get("followers_count"),
               "following": profile.get("follows_count"),
               "media_count": profile.get("media_count"), **insights}
    for metric, value in metrics.items():
        if isinstance(value, (int, float)):
            evidence.record(owner_type, owner_id, metric, float(value), "API_VERIFIED", stamp,
                            ref=str(profile.get("user_id") or ""))
    for group, values in audience.items():
        for bucket, count in (values or {}).items():
            if isinstance(count, (int, float)):
                evidence.record(owner_type, owner_id, f"audience_{group}:{bucket}", float(count),
                                "API_VERIFIED", stamp)
    for item in media:
        evidence.record_media(owner_type, owner_id, item, stamp)
    per_post = 0
    for item in media[:12]:
        try:
            insights_for_media = fetch_media_insights(client, token, str(item["id"]))
        except InstagramError as exc:
            if exc.rate_limited:
                raise
            continue
        for metric, value in insights_for_media.items():
            evidence.record(owner_type, owner_id, f"media_{metric}:{item['id']}",
                            float(value), "API_VERIFIED", stamp, ref=str(item["id"]))
            per_post += 1
    return {
        "profile": profile,
        "media_count": len(media),
        "metrics": {k: v for k, v in metrics.items() if isinstance(v, (int, float))},
        "audience_groups": list(audience),
        "per_post_metrics": per_post,
        "captured_at": stamp,
    }
