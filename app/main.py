from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from . import i18n
from .cache import TTLCache
from .config import get_settings
from .db import close_pool
from .providers.errors import (
    AccountNotFound,
    NameSearchUnsupported,
    OAuthFailed,
    ProfileError,
    ProviderNotConfigured,
    SetupLocked,
)
from .providers.instagram_login import InstagramLoginProvider
from .providers.registry import build_provider
from .providers.unified_login import UnifiedLoginProvider
from .security import RateLimiter
from .social import MissingEncryptionKey
from .store import LookupStore
from .tokens import TokenStore

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("insta-stories-viewer")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

settings = get_settings()
DATA_DIR = Path(settings.data_dir)
cache = TTLCache(DATA_DIR / "cache.db")
store = LookupStore(DATA_DIR / "lookups.db")
token_store = TokenStore(DATA_DIR / "instagram_login.db")
unified_token_store = TokenStore(DATA_DIR / "unified_login.db")
def _close_global_database_connections() -> None:
    for database in (cache, store, token_store, unified_token_store):
        with suppress(Exception):
            database.close()


atexit.register(_close_global_database_connections)

provider = build_provider(settings, token_store, unified_token_store)
provider_status: dict[str, Any] = {"token_status": "unchecked"}
limiter = RateLimiter(settings.rate_limit)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

from datetime import UTC
from datetime import datetime as _dt

from . import webapp

webapp.init_once(DATA_DIR)
templates.env.filters["datetimeformat"] = (
    lambda ts: _dt.fromtimestamp(int(ts), UTC).strftime("%d %b %Y") if ts else "—"
)

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
MEDIA_HOST_SUFFIXES = (".cdninstagram.com", ".fbcdn.net")
RESERVED = {
    "api",
    "static",
    "data",
    "health",
    "stories",
    "favicon.ico",
    "robots.txt",
    "sitemap.xml",
    "terms",
    "privacy",
    "data-deletion",
    "contact",
    "about",
    "admin",
}
USER_AGENT = "Mozilla/5.0 (compatible; InstaStoryGo/2.0)"

ERROR_TITLES = {
    "not_found": "Account not found",
    "rate_limited": "Instagram API rate limit reached",
    "unavailable": "Profile data unavailable",
    "unsupported": "Account type not supported",
    "upstream": "Unable to retrieve profile",
    "auth": "Unable to retrieve profile",
    "not_configured": "Instagram API not configured",
    "name_search_unsupported": "Search by username",
    "login_scope": "Instagram Login access is limited",
    "oauth": "Instagram authorization failed",
    "oauth_locked": "Instagram connection setup is locked",
    "not_assigned": "This profile can't be viewed right now",
}


def _error_hint(exc: ProfileError) -> str:
    if isinstance(exc, ProviderNotConfigured):
        return _config_hint()
    hints = {
        "not_assigned": (
            "InstaStoryGo can only show public Business or Creator accounts that Instagram "
            "makes available to this server. Private accounts and accounts outside this "
            "app's access are never shown, and nothing is scraped or estimated."
        ),
        "permission": (
            "Instagram did not grant access to this profile. It may be private, or the "
            "connected app may not cover this account type."
        ),
        "login_scope": (
            "Instagram Login can only read the connected account. Use Facebook Login "
            "credentials to look up other public accounts."
        ),
        "rate_limited": "Instagram's rate limit was reached. Wait a minute and try again.",
    }
    return hints.get(exc.code, "")


def _config_hint() -> str:
    if isinstance(provider, UnifiedLoginProvider):
        return (
            "Set IG_UNIFIED_APP_ID, IG_UNIFIED_APP_SECRET and IG_UNIFIED_CONFIG_ID "
            "to enable Unified Login."
        )
    if isinstance(provider, InstagramLoginProvider):
        return (
            "Set IG_LOGIN_APP_ID and IG_LOGIN_APP_SECRET, or IG_LOGIN_ACCESS_TOKEN, "
            "to enable Instagram Login."
        )
    return (
        "Set IG_UNIFIED_APP_ID, IG_UNIFIED_APP_SECRET and IG_UNIFIED_CONFIG_ID for "
        "Unified Login, IG_LOGIN_APP_ID and IG_LOGIN_APP_SECRET for Instagram "
        "Login, or IG_ACCESS_TOKEN and IG_BUSINESS_ACCOUNT_ID for Facebook Login."
    )


def _active_store() -> TokenStore:
    if isinstance(provider, UnifiedLoginProvider):
        return unified_token_store
    return token_store


def _setup_allowed(key: str) -> bool:
    if settings.oauth_setup_key:
        return secrets.compare_digest(key, settings.oauth_setup_key)
    return _active_store().get() is None


def _oauth_provider() -> InstagramLoginProvider | UnifiedLoginProvider:
    if isinstance(provider, (InstagramLoginProvider, UnifiedLoginProvider)):
        return provider
    raise ProviderNotConfigured("Instagram OAuth is not configured")


def _compact(value: Any) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return ""
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return str(number)


def _time_ago(value: Any) -> str:
    if value is None:
        return ""
    try:
        delta = max(0, int(time.time()) - int(value))
    except (TypeError, ValueError):
        return ""
    if delta < 60:
        return "now"
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86_400:
        return f"{delta // 3600}h"
    return f"{delta // 86_400}d"


def _utc(value: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(value)))
    except (TypeError, ValueError):
        return ""


templates.env.filters["compact"] = _compact
templates.env.filters["timeago"] = _time_ago
templates.env.filters["utc"] = _utc


async def _purge_loop() -> None:
    while True:
        await asyncio.sleep(600)
        with suppress(Exception):
            removed = cache.purge()
            if removed:
                log.info("cache purge removed %s expired entries", removed)


@asynccontextmanager
async def lifespan(_: FastAPI):
    webapp.init_once(DATA_DIR)
    cache.purge()
    task = asyncio.create_task(_purge_loop())
    if os.environ.get("ISG_SCHEDULER", "1") == "1":
        webapp.start_scheduler(int(os.environ.get("ISG_JOB_INTERVAL", "300")))
        try:
            webapp.enqueue_daily_syncs()
        except Exception:  # scheduling must never block startup
            log.warning("could not enqueue daily syncs", exc_info=True)
    log.info(
        "starting provider=%s configured=%s",
        provider.name,
        provider.enabled,
    )
    if not provider.enabled:
        log.warning(
            "no data provider configured; set IG_ACCESS_TOKEN and "
            "IG_BUSINESS_ACCOUNT_ID (or THIRD_PARTY_API_URL/THIRD_PARTY_API_KEY)"
        )
    else:
        validate = getattr(provider, "validate_credentials", None)
        if validate is not None:
            try:
                await validate()
                provider_status["token_status"] = "valid"
                log.info("Instagram credentials validated")
            except ProviderNotConfigured:
                provider_status["token_status"] = "unconnected"
                log.info("Instagram app configured; no account connected yet")
            except ProfileError as exc:
                provider_status["token_status"] = "invalid"
                log.warning("Instagram credential validation failed: %s", exc.code)
    try:
        yield
    finally:
        webapp.stop_scheduler()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        cache.close()
        store.close()
        token_store.close()
        unified_token_store.close()
        webapp.close_stores()
        cleanup_status = close_pool()
        if any(cleanup_status.values()):
            log.error(
                "database pool shutdown left unresolved cleanup resources",
                extra={
                    "pending_pools": cleanup_status["pending_pools"],
                    "pending_connections": cleanup_status["pending_connections"],
                },
            )


app = FastAPI(title="InstaStoryGo", docs_url=None, redoc_url=None, lifespan=lifespan)
app.include_router(webapp.router)
app.add_middleware(GZipMiddleware, minimum_size=500)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.middleware("http")
async def _response_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    return response


def normalize_username(raw: str | None) -> str | None:
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    if value.lower().startswith(("http://", "https://")):
        parsed = urlparse(value)
        if (parsed.hostname or "").lower() not in INSTAGRAM_HOSTS:
            return None
        parts = [part for part in parsed.path.split("/") if part]
        if not parts:
            return None
        if parts[0].lower() == "stories" and len(parts) > 1:
            value = parts[1]
        else:
            value = parts[0]
    value = value.strip().lstrip("@").strip().strip("/")
    if not USERNAME_RE.match(value) or not value.strip("."):
        return None
    value = value.lower()
    if value in RESERVED or value in i18n.LANG_CODES:
        return None
    return value


def looks_like_name(raw: str) -> bool:
    return bool(re.search(r"\s", raw)) and "://" not in raw


def client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _search_item(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "username": profile["username"],
        "url": f"/{profile['username']}/",
        "source": profile["source"],
        "retrieved_at": profile["retrieved_at"],
        "verification_status": profile["verification_status"],
    }


async def search_by_name(query: str) -> list[dict[str, Any]]:
    profiles = await provider.search(query)
    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    for profile in profiles:
        data = profile.to_dict()
        key = data["username"].lower()
        if key in seen:
            continue
        seen.add(key)
        store.record(
            requested=query,
            returned=data["username"],
            source=data["source"],
            retrieved_at=data["retrieved_at"],
            verification_status=data["verification_status"],
            profile_url=data["profile_url"],
            status="ok",
        )
        results.append(_search_item(data))
    return results


async def get_profile(username: str) -> dict[str, Any]:
    cache_key = f"profile:{provider.name}:{username}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        profile = await provider.fetch(username)
    except ProfileError as exc:
        store.record(
            requested=username,
            source=provider.name,
            status=exc.code,
            error=exc.detail or exc.message,
        )
        raise

    data = profile.to_dict()
    cache.set(cache_key, data, settings.cache_ttl)
    store.record(
        requested=username,
        returned=data["username"],
        source=data["source"],
        retrieved_at=data["retrieved_at"],
        verification_status=data["verification_status"],
        profile_url=data["profile_url"],
        status="ok",
    )
    return data


OG_LOCALES = {
    "en": "en_US",
    "es": "es_ES",
    "de": "de_DE",
    "fr": "fr_FR",
    "it": "it_IT",
}


def _jsonld(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace(
        "</", "<\\/"
    )


def base_context(request: Request, lang: str, **extra: Any) -> dict[str, Any]:
    tr = i18n.make_translator(lang)
    context: dict[str, Any] = {
        "request": request,
        "lang": lang,
        "langs": i18n.LANGS,
        "lang_label": next(
            (item["label"] for item in i18n.LANGS if item["code"] == lang), "English"
        ),
        "t": tr,
        "year": time.gmtime().tm_year,
        "site_url": settings.base_url,
        "canonical": f"{settings.base_url}/{lang}/",
        "robots": "index, follow",
        "api_configured": provider.enabled,
        "plans": webapp.PLANS,
        "viewer": webapp.current_user(request),
        "csrf_token": webapp._csrf(request),
        "page_title": (
            "Instagram Story Viewer · InstaStoryGo"
            if lang == "en"
            else f"InstaStoryGo — {tr('hero_title')} {tr('hero_accent')}"
        ),
        "page_description": (
            "Look up public Instagram profiles and media returned by the connected API. "
            "Story and Highlights access depends on provider capabilities."
            if lang == "en"
            else tr("hero_sub")
        ),
        "alternates": [
            {"code": code, "href": f"{settings.base_url}/{code}/"}
            for code in i18n.LANG_CODES
        ],
        "og_type": "website",
        "og_locale": OG_LOCALES.get(lang, "en_US"),
        "site_jsonld": _jsonld(
            {
                "@context": "https://schema.org",
                "@graph": [
                    {
                        "@type": "WebSite",
                        "@id": f"{settings.base_url}/#website",
                        "url": f"{settings.base_url}/",
                        "name": "InstaStoryGo",
                        "inLanguage": lang,
                    },
                    {
                        "@type": "Organization",
                        "@id": f"{settings.base_url}/#organization",
                        "name": "InstaStoryGo",
                        "url": f"{settings.base_url}/",
                        "logo": f"{settings.base_url}/static/img/favicon.svg",
                    },
                ],
            }
        ),
    }
    context.update(extra)
    return context


def render_landing(request: Request, lang: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context=base_context(request, lang),
    )


@app.post("/api/admin/token-exchange")
async def exchange_short_lived_token(
    request: Request,
    x_setup_key: str = Header(default="", alias="X-Setup-Key"),
) -> Response:
    """Exchange a short-lived Meta user token without exposing app credentials."""
    if not settings.oauth_setup_key or not secrets.compare_digest(
        x_setup_key, settings.oauth_setup_key
    ):
        raise HTTPException(status_code=403, detail="Admin authorization failed.")
    if not settings.meta_app_id or not settings.meta_app_secret:
        raise HTTPException(
            status_code=503,
            detail="META_APP_ID and META_APP_SECRET are not configured.",
        )

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Send a JSON body with access_token.")

    short_token = body.get("access_token") if isinstance(body, dict) else None
    if (
        not isinstance(short_token, str)
        or not short_token.strip()
        or len(short_token) > 4096
        or any(char.isspace() for char in short_token)
    ):
        raise HTTPException(status_code=400, detail="A valid access_token is required.")

    params = {
        "grant_type": "fb_exchange_token",
        "client_id": settings.meta_app_id,
        "client_secret": settings.meta_app_secret,
        "fb_exchange_token": short_token,
    }
    try:
        async with httpx.AsyncClient(timeout=settings.request_timeout) as client:
            upstream = await client.get(
                f"https://graph.facebook.com/{settings.meta_graph_version}/oauth/access_token",
                params=params,
            )
        payload = upstream.json()
    except (httpx.RequestError, ValueError):
        raise HTTPException(status_code=502, detail="Could not contact Meta token service.")

    if not upstream.is_success or not isinstance(payload, dict) or not payload.get("access_token"):
        detail = {
            "error": "meta_exchange_failed",
            "message": "Meta rejected the token exchange.",
        }
        raise HTTPException(status_code=400, detail=detail)

    exchanged_token = payload["access_token"]
    try:
        unified_token_store.save(
            exchanged_token,
            payload.get("user_id") if isinstance(payload.get("user_id"), str) else None,
            None,
            payload.get("expires_in") if isinstance(payload.get("expires_in"), int) else None,
        )
    except MissingEncryptionKey:
        raise HTTPException(
            status_code=503,
            detail="Token encryption key is not configured.",
        ) from None
    except Exception:  # noqa: BLE001 - never return token or backend details
        raise HTTPException(
            status_code=502,
            detail="Could not securely store the exchanged token.",
        ) from None

    return JSONResponse(
        {
            "ok": True,
            "stored": True,
            "token_type": payload.get("token_type", "bearer"),
            "expires_in": payload.get("expires_in"),
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@app.get("/api/health")
async def health() -> dict[str, Any]:
    # Backward-compatible informational health payload. Use /api/ready for
    # database, migration and required-configuration readiness.
    payload: dict[str, Any] = {
        "ok": True,
        "provider": provider.name,
        "source": provider.label,
        "configured": provider.enabled,
        "connected": bool(getattr(provider, "connected", provider.enabled)),
        "token_status": provider_status["token_status"],
    }
    status = getattr(provider, "status", None)
    if status:
        payload["providers"] = dict(status)
    return payload


@app.get("/api/live")
async def liveness() -> dict[str, bool]:
    return {"ok": True}


@app.get("/api/ready")
async def readiness() -> JSONResponse:
    if not webapp.database_ready(store, token_store, unified_token_store):
        return JSONResponse({"ok": False, "database": "unavailable"}, status_code=503)
    return JSONResponse({"ok": True, "database": "available"})


@app.get("/oauth/instagram/start")
async def instagram_login_start(key: str = "") -> Response:
    if not isinstance(provider, InstagramLoginProvider) or not provider.can_authorize:
        raise ProviderNotConfigured("Instagram Login OAuth is not configured")
    if not _setup_allowed(key):
        raise SetupLocked()
    state = secrets.token_urlsafe(24)
    response = RedirectResponse(provider.authorize_url(state), status_code=302)
    response.set_cookie(
        "ig_oauth_state",
        state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=settings.base_url.startswith("https"),
    )
    return response


@app.get("/oauth/instagram/callback")
async def instagram_login_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
) -> Response:
    if not isinstance(provider, InstagramLoginProvider):
        raise ProviderNotConfigured("Instagram Login OAuth is not configured")
    expected = request.cookies.get("ig_oauth_state")
    if not expected or not state or not secrets.compare_digest(expected, state):
        log.warning("instagram oauth rejected: state mismatch")
        raise OAuthFailed("state mismatch")
    if error:
        log.warning("instagram oauth rejected: %s", error)
        raise OAuthFailed(error_description or error)
    if not code:
        raise OAuthFailed("missing authorization code")
    me = await provider.connect(code)
    username = re.sub(r"[^A-Za-z0-9._]", "", str(me.get("username") or ""))[:30]
    response = RedirectResponse(f"/{username}/" if username else "/", status_code=303)
    response.delete_cookie("ig_oauth_state")
    return response


@app.post("/oauth/instagram/disconnect")
async def instagram_login_disconnect(key: str = "") -> Response:
    if not isinstance(provider, InstagramLoginProvider):
        raise ProviderNotConfigured("Instagram Login OAuth is not configured")
    if settings.oauth_setup_key and not secrets.compare_digest(
        key, settings.oauth_setup_key
    ):
        raise SetupLocked()
    provider.disconnect()
    return RedirectResponse("/", status_code=303)


@app.get("/auth/start")
async def auth_start(key: str = "") -> Response:
    oauth = _oauth_provider()
    if not oauth.can_authorize:
        raise ProviderNotConfigured("Instagram OAuth is not configured")
    if not _setup_allowed(key):
        raise SetupLocked()
    state = secrets.token_urlsafe(32)
    response = RedirectResponse(oauth.authorize_url(state), status_code=302)
    response.set_cookie(
        "oauth_state",
        state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=settings.base_url.startswith("https"),
    )
    return response


@app.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
) -> Response:
    oauth = _oauth_provider()
    expected = request.cookies.get("oauth_state")
    if not expected or not state or not secrets.compare_digest(expected, state):
        log.warning("oauth rejected: state mismatch")
        raise OAuthFailed("state mismatch")
    if error:
        log.warning("oauth rejected: %s", error)
        raise OAuthFailed(error_description or error)
    if not code:
        raise OAuthFailed("missing authorization code")

    result = await oauth.connect(code)
    if isinstance(result, list):
        username = str(result[0].get("username") or "") if result else ""
    else:
        username = str(result.get("username") or "")
    username = re.sub(r"[^A-Za-z0-9._]", "", username)[:30]
    response = RedirectResponse(f"/{username}/" if username else "/", status_code=303)
    response.delete_cookie("oauth_state")
    return response


@app.post("/auth/disconnect")
async def auth_disconnect(key: str = "") -> Response:
    oauth = _oauth_provider()
    if settings.oauth_setup_key and not secrets.compare_digest(
        key, settings.oauth_setup_key
    ):
        raise SetupLocked()
    oauth.disconnect()
    return RedirectResponse("/", status_code=303)


@app.get("/api/search")
async def api_search(request: Request, q: str = Query("", max_length=200)) -> JSONResponse:
    if not limiter.allow(client_key(request)):
        return JSONResponse(
            {"ok": False, "error": "rate_limited", "message": "Too many requests."},
            status_code=429,
        )
    raw = q.strip()
    if not raw:
        return JSONResponse(
            {"ok": False, "error": "invalid", "message": "Enter an Instagram username."},
            status_code=400,
        )
    username = normalize_username(raw)
    if username:
        profile = await get_profile(username)
        results = [_search_item(profile)]
    elif looks_like_name(raw):
        if not getattr(provider, "supports_name_search", False):
            raise NameSearchUnsupported()
        results = await search_by_name(raw)
        if not results:
            raise AccountNotFound("no name matches")
    else:
        return JSONResponse(
            {"ok": False, "error": "invalid", "message": "Enter an Instagram username."},
            status_code=400,
        )

    return JSONResponse(
        {
            "ok": True,
            "results": results,
            "username": results[0]["username"],
            "url": results[0]["url"],
            "source": results[0]["source"],
            "retrieved_at": results[0]["retrieved_at"],
            "verification_status": results[0]["verification_status"],
        }
    )


@app.get("/api/profile/{username}")
async def api_profile(request: Request, username: str) -> JSONResponse:
    if not limiter.allow(client_key(request)):
        return JSONResponse(
            {"ok": False, "error": "rate_limited", "message": "Too many requests."},
            status_code=429,
        )
    name = normalize_username(username)
    if not name:
        return JSONResponse(
            {"ok": False, "error": "invalid", "message": "Enter an Instagram username."},
            status_code=400,
        )
    profile = await get_profile(name)
    return JSONResponse({"ok": True, "profile": profile})


def _host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == suffix[1:] or host.endswith(suffix) for suffix in MEDIA_HOST_SUFFIXES)


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name or "").strip(".-")
    return (cleaned or fallback)[:120]


@app.get("/api/download")
async def download(
    u: str = Query(..., max_length=2000),
    name: str = Query("", max_length=160),
) -> Response:
    parsed = urlparse(u)
    if parsed.scheme != "https" or not parsed.hostname or not _host_allowed(parsed.hostname):
        raise HTTPException(status_code=403, detail="unsupported_media_host")

    filename = _safe_filename(name or Path(parsed.path).name, "instagram-media")
    if "." not in filename:
        filename += ".jpg"

    client = httpx.AsyncClient(timeout=30.0, follow_redirects=False)
    try:
        upstream = await client.send(
            client.build_request("GET", u, headers={"User-Agent": USER_AGENT}),
            stream=True,
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        log.warning("download failed for %s: %s", parsed.hostname, exc)
        raise HTTPException(status_code=502, detail="upstream_error") from exc

    if upstream.status_code != 200:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail="upstream_error")

    media_type = upstream.headers.get("content-type", "application/octet-stream")

    async def body():
        try:
            async for chunk in upstream.aiter_bytes(65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(body(), media_type=media_type, headers=headers)


@app.get("/sitemap.xml", response_class=PlainTextResponse)
async def sitemap() -> PlainTextResponse:
    base = settings.base_url
    today = time.strftime("%Y-%m-%d", time.gmtime())
    links = "".join(
        f'<xhtml:link rel="alternate" hreflang="{code}" href="{base}/{code}/"/>'
        for code in i18n.LANG_CODES
    )
    links += (
        f'<xhtml:link rel="alternate" hreflang="x-default" '
        f'href="{base}/{i18n.LANG_CODES[0]}/"/>'
    )
    entries = [
        f"<url><loc>{base}/{code}/</loc><lastmod>{today}</lastmod>"
        f"<changefreq>weekly</changefreq><priority>1.0</priority>{links}</url>"
        for code in i18n.LANG_CODES
    ]
    faq_links = "".join(
        f'<xhtml:link rel="alternate" hreflang="{code}" href="{base}/{code}/faq/"/>'
        for code in i18n.LANG_CODES
    ) + f'<xhtml:link rel="alternate" hreflang="x-default" href="{base}/en/faq/"/>'
    for code in i18n.LANG_CODES:
        entries.append(
            f"<url><loc>{base}/{code}/faq/</loc><lastmod>{today}</lastmod>"
            f"<changefreq>monthly</changefreq><priority>0.7</priority>{faq_links}</url>"
        )
    for slug in (*INFO_PAGES, "contact", "data-deletion"):
        entries.append(
            f"<url><loc>{base}/{slug}/</loc><lastmod>{today}</lastmod>"
            "<changefreq>monthly</changefreq><priority>0.6</priority></url>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        + "".join(entries)
        + "</urlset>"
    )
    return PlainTextResponse(xml, media_type="application/xml")


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots() -> PlainTextResponse:
    return PlainTextResponse(
        "User-agent: *\nDisallow: /api/\n"
        f"Sitemap: {settings.base_url}/sitemap.xml\n"
    )


@app.get("/", response_class=HTMLResponse)
async def root(request: Request) -> HTMLResponse:
    return render_landing(request, "en")



INFO_UPDATED = "2026-12-24"
PRIVACY_CONTACT_EMAIL = "dvskwork@gmail.com"

INFO_PAGES: dict[str, dict[str, Any]] = {
    "about": {
        "title": "About InstaStoryGo",
        "description": "What InstaStoryGo does, where its data comes from, and which Instagram accounts it cannot show.",
        "schema": "AboutPage",
        "sections": [
            {
                "heading": "What this site does",
                "paragraphs": [
                    "InstaStoryGo is a public-content viewer for Instagram. You type a username or paste a profile link, and our server asks Instagram's official API for the public profile and recent media of Business and Creator accounts. You do not need an Instagram account to use it.",
                ],
            },
            {
                "heading": "What it cannot do",
                "paragraphs": [
                    "We do not show private accounts. We do not show Stories or Highlights for other accounts, because Instagram's API does not expose them. We do not bypass logins, rate limits or access controls, and we never ask for your password.",
                ],
            },
            {
                "heading": "Where the data comes from",
                "paragraphs": [
                    "Results come from Meta's Instagram Graph API. Each result carries its source, retrieval time and verification status, so you can judge it yourself. Nothing is invented, and cached results expire quickly.",
                ],
            },
            {
                "heading": "Who it is for",
                "paragraphs": [
                    "Curious readers, people without Instagram accounts, privacy-conscious visitors, marketers and creators researching public content.",
                ],
            },
        ],
    },
    "trust": {
        "title": "Trust Centre",
        "description": "How InstaStoryGo works, what it stores, which data it can access, and where its limits are.",
        "schema": "WebPage",
        "sections": [
            {
                "heading": "How InstaStoryGo works",
                "paragraphs": [
                    "You enter a username. Our server validates it, checks a short-lived cache, and calls Meta's Instagram Graph API through the provider configured for this deployment. The result is rendered on the server and returned as HTML.",
                ],
            },
            {
                "heading": "What information is collected",
                "paragraphs": [
                    "The username you search, the provider that answered, the result status, and a timestamp. We do not collect names, emails, passwords or Instagram accounts from visitors.",
                ],
            },
            {
                "heading": "How search requests are handled",
                "paragraphs": [
                    "Each request is validated against Instagram username rules, rate limited per client, served from cache when possible, and otherwise sent to the upstream API. Failures return a typed error instead of placeholder data.",
                ],
            },
            {
                "heading": "Whether searches are stored",
                "paragraphs": [
                    "Yes. Successful and failed lookups are written to a local SQLite audit table with the requested username, returned username, source, status, verification result and timestamp. Your IP address is not stored with the result.",
                ],
            },
            {
                "heading": "Cookies and analytics",
                "paragraphs": [
                    "Public pages set no tracking cookies and load no third-party analytics scripts. A short-lived state cookie exists only during the operator's optional Instagram connection flow.",
                ],
            },
            {
                "heading": "Data retention",
                "paragraphs": [
                    "Cached API responses expire automatically. Audit rows are kept for operational debugging and can be deleted on request. On Railway the database lives on the attached volume.",
                ],
            },
            {
                "heading": "Third-party services",
                "paragraphs": [
                    "Meta's Instagram Graph API supplies profile data. The hosting provider runs the server. There are no advertising networks, data brokers or session-replay tools.",
                ],
            },
            {
                "heading": "Public-content restrictions",
                "paragraphs": [
                    "Only public Business and Creator accounts can be read. Private and personal accounts are unavailable. Instagram does not expose other accounts' Stories through this API, so InstaStoryGo does not show them and does not imitate them.",
                ],
            },
            {
                "heading": "Service availability",
                "paragraphs": [
                    "Availability depends on Meta's API, the token's permissions and assigned accounts. A 403 usually means the token lacks a required permission or the account is not assigned to the app. There is no uptime guarantee.",
                ],
            },
            {
                "heading": "Security practices",
                "paragraphs": [
                    "App secrets stay in server-side environment variables and never reach the browser. Traffic is served over HTTPS, inputs are validated, and requests are rate limited. We do not claim certifications or audits we have not completed.",
                ],
            },
        ],
    },
    "privacy": {
        "title": "Privacy Policy",
        "description": "Information InstaStoryGo collects, how it is processed, retention, cookies, and how to request deletion.",
        "schema": "PrivacyPolicy",
        "sections": [
            {
                "heading": "Information collected",
                "paragraphs": [
                    "When you use public lookup, the app receives the username or Instagram profile URL you submit and records lookup details such as requested and returned usernames, provider/source, retrieval time, verification status, profile URL and result status. Separately, creator and brand workspace users can register with a name, email address and password; the app stores account and role information, creator or brand profile details, campaigns, applications, collaborations, deliverables, notifications, subscription and payment records, and workspace activity needed to provide the service. If you connect Instagram, the app processes the Instagram account identifier, username, authorised account data and access token needed for connection and insights features. Instagram access tokens are encrypted before storage and are not sent to other workspace users.",
                    "The app uses the request's client IP address (or forwarded client address supplied by the hosting proxy) in memory for rate limiting. The rate limiter keeps recent request timestamps for about one minute; the app does not add that address to the lookup database.",
                    "The browser may save up to eight recently viewed usernames in localStorage so the site's recent-lookups feature can display them. This is stored in your browser, is not a cookie, and remains until you clear it or clear the site's browser storage.",
                ],
            },
            {
                "heading": "How information is used",
                "paragraphs": [
                    "Submitted usernames are used to request profile information, render lookup results, enforce rate limits and diagnose failures. Workspace account and profile data is used to operate creator and brand dashboards, campaign discovery and management, collaboration workflows, notifications, subscriptions, payments and account support. Connected Instagram data is used for the authorised account connection, synchronisation and insights features made available in the workspace. Public profile responses are cached for a short period (15 minutes by default); expired cache entries are removed automatically.",
                ],
            },
            {
                "heading": "Instagram and Meta API processing",
                "paragraphs": [
                    "The server sends the requested username to the provider configured for the service. When a Meta/Instagram provider is configured, the request is made to Meta's Instagram or Graph API using server-side credentials. Returned public profile fields and media may be rendered or cached by the app. The app does not receive a visitor's Instagram password or OAuth token. OAuth codes and tokens are processed only when the service operator connects an account; any stored connection token is held server-side and is not included in pages or API responses.",
                    "Meta processes API requests under its own terms and privacy policy. InstaStoryGo can access only the accounts and data permitted by the configured API product, permissions, and account authorization.",
                ],
            },
            {
                "heading": "Sharing and service providers",
                "paragraphs": [
                    "Information is processed by service providers needed to operate the app. Meta/Instagram receives API requests and OAuth actions when an account is connected or Instagram data is requested. Render provides application hosting and database infrastructure for this deployment. Payment processing, where enabled for a subscription or transaction, is handled by the configured payment provider; payment credentials are not intended to be stored by InstaStoryGo. A third-party profile-data provider may receive public lookup requests only if enabled in the deployment configuration. The app does not sell personal information. Provider configuration may change, and this notice must be kept accurate when providers change.",
                    "The app does not sell lookup records. Provider configuration can change; the service operator should keep this notice accurate if enabled providers change.",
                ],
            },
            {
                "heading": "Cookies and browser storage",
                "paragraphs": [
                    "Ordinary public browsing does not set an app tracking cookie. During the operator's optional Instagram authorization flow, the app sets a short-lived OAuth state cookie (up to 10 minutes) to validate the callback and removes it after a successful callback. It is HttpOnly, SameSite=Lax, and Secure when the configured base URL uses HTTPS. Recent usernames are stored separately in browser localStorage as described above.",
                ],
            },
            {
                "heading": "Retention",
                "paragraphs": [
                    "Public profile cache entries expire after 15 minutes by default, subject to the operator's cache setting. Lookup audit records and workspace records are retained in the app's databases while needed to operate the service, maintain account and collaboration history, provide support, and meet applicable legal or accounting obligations. The app does not currently publish a fixed automatic deletion period for all workspace records. A connected Instagram token remains stored until the connection is disconnected, revoked, or deleted through a verified request. Browser recent-lookups remain until cleared. Hosting and upstream providers may retain operational logs under their own policies.",
                ],
            },
            {
                "heading": "Data deletion instructions",
                "paragraphs": [
                    "To request deletion of an InstaStoryGo login and associated creator or brand workspace data, collaboration records, connected Instagram data, or lookup history, email " + PRIVACY_CONTACT_EMAIL + " and include the account email and enough information to identify the workspace. The operator will verify that the request is authorised, identify the relevant records, and respond about the deletion process. Some records may need to be retained for security, fraud prevention, legal compliance, or financial recordkeeping. Sending an email does not automatically delete data. The Meta data-deletion callback removes matching connected Instagram account records, stored tokens and related evidence handled by that callback; it does not automatically delete a separate InstaStoryGo login or every workspace, collaboration, billing or audit record.",
                    "You can clear recent usernames stored in your browser by using the site's recent-lookups clear control when available, or by clearing local site data in your browser. You can disconnect Instagram from the workspace or revoke access in Meta/Instagram settings. These actions are separate from deleting your InstaStoryGo account and workspace records.",
                ],
                "link_href": "/data-deletion/",
                "link_text": "Read the data deletion instructions.",
            },
            {
                "heading": "Security",
                "paragraphs": [
                    "The app keeps API credentials server-side, uses HTTPS when deployed with HTTPS, validates usernames, applies in-memory rate limiting, and sets OAuth token database files to restrictive 0600 permissions where supported. No method of internet transmission or storage is guaranteed to be completely secure.",
                ],
            },
            {
                "heading": "Contact",
                "paragraphs": [
                    "For privacy questions or data-deletion requests, contact " + PRIVACY_CONTACT_EMAIL + ". Include the username and page URL relevant to your request; do not email passwords, access tokens, or other credentials.",
                ],
            },
        ],
    },
    "terms": {
        "title": "Terms of Use",
        "description": "Acceptable use, warranty and intellectual property terms for InstaStoryGo.",
        "schema": "TermsOfService",
        "sections": [
            {
                "heading": "Acceptable use",
                "paragraphs": [
                    "Use InstaStoryGo only for lawful creator and brand workspace activities, campaign and collaboration management, authorised Instagram account connections, and permitted public-content research. You must provide accurate account information, protect your login credentials, and use only Instagram accounts and data that you are authorised to connect or access. Do not scrape at scale, automate abusive requests, bypass platform limits, misuse another user's workspace data, impersonate others, or use the service to harass anyone.",
                ],
            },
            {
                "heading": "No warranty",
                "paragraphs": [
                    "The service and third-party platform data are provided on an as-available basis. Instagram permissions, API availability, account status and provider limits can affect features and results. We do not guarantee uninterrupted availability, error-free operation, or the accuracy or completeness of third-party data. Nothing in these terms removes rights that cannot legally be excluded.",
                ],
            },
            {
                "heading": "Intellectual property",
                "paragraphs": [
                    "Photos, videos and text belong to their owners. We do not host media; downloads go directly to Instagram's CDN.",
                ],
            },
            {
                "heading": "Not affiliated",
                "paragraphs": [
                    "InstaStoryGo is independent and is not endorsed by Instagram or Meta.",
                ],
            },
            {
                "heading": "Changes",
                "paragraphs": [
                    "These terms may change. The date above shows the last update.",
                ],
            },
        ],
    },
}


def _contact_page() -> dict[str, Any]:
    reach = [
        f"Email: {PRIVACY_CONTACT_EMAIL}",
        "For content and removal requests, include the username and URL in question.",
    ]
    return {
        "title": "Contact",
        "description": "How to report a problem, request removal of a cached result, or report a security issue.",
        "schema": "ContactPage",
        "sections": [
            {"heading": "How to reach us", "paragraphs": reach},
            {
                "heading": "Content and removal requests",
                "paragraphs": [
                    "If you own an account and want a cached result removed, include the username and the page URL in your message.",
                ],
            },
            {
                "heading": "Security reports",
                "paragraphs": [
                    "Report vulnerabilities privately. Please do not test against accounts you do not own.",
                ],
            },
        ],
    }


def _info_context(request: Request, slug: str) -> dict[str, Any]:
    page = _contact_page() if slug == "contact" else INFO_PAGES[slug]
    canonical = f"{settings.base_url}/{slug}/"
    return base_context(
        request,
        "en",
        page_heading=page["title"],
        page_title=f"{page['title']} · InstaStoryGo",
        page_description=page["description"],
        canonical=canonical,
        alternates=[],
        page_updated=f"Last updated {INFO_UPDATED}",
        page_sections=page["sections"],
        page_jsonld=_jsonld(
            {
                "@context": "https://schema.org",
                "@type": page["schema"],
                "name": page["title"],
                "url": canonical,
                "description": page["description"],
                "isPartOf": {"@id": f"{settings.base_url}/#website"},
            }
        ),
    )


@app.get("/trust/", response_class=HTMLResponse)
async def trust_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name="info.html", context=_info_context(request, "trust")
    )


@app.get("/faq/", response_class=HTMLResponse)
async def faq_root() -> RedirectResponse:
    return RedirectResponse(url="/en/faq/", status_code=308)


@app.get("/{lang}/faq/", response_class=HTMLResponse)
async def faq_page(request: Request, lang: str) -> HTMLResponse:
    if lang not in i18n.LANG_CODES:
        raise HTTPException(status_code=404)
    keys = ("q1", "q2", "q3", "q4", "q5", "q6")
    items = [
        {"q": i18n.t(lang, key), "a": i18n.t(lang, key.replace("q", "a"))}
        for key in keys
    ]
    canonical = f"{settings.base_url}/{lang}/faq/"
    return templates.TemplateResponse(
        request=request,
        name="faq.html",
        context=base_context(
            request,
            lang,
            page_heading=i18n.t(lang, "faq_title"),
            page_title=f"{i18n.t(lang, 'faq_title')} · InstaStoryGo",
            page_description=i18n.t(lang, "faq_meta"),
            canonical=canonical,
            alternates=[
                {"lang": code, "url": f"{settings.base_url}/{code}/faq/"}
                for code in i18n.LANG_CODES
            ],
            faq_items=items,
            page_jsonld=_jsonld(
                {
                    "@context": "https://schema.org",
                    "@type": "FAQPage",
                    "url": canonical,
                    "mainEntity": [
                        {
                            "@type": "Question",
                            "name": item["q"],
                            "acceptedAnswer": {"@type": "Answer", "text": item["a"]},
                        }
                        for item in items
                    ],
                }
            ),
        ),
    )


@app.get("/about/", response_class=HTMLResponse)
async def about_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name="info.html", context=_info_context(request, "about")
    )


@app.get("/contact/", response_class=HTMLResponse)
async def contact_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name="info.html", context=_info_context(request, "contact")
    )


@app.get("/privacy/", response_class=HTMLResponse)
async def privacy_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name="info.html", context=_info_context(request, "privacy")
    )


@app.get("/data-deletion/", response_class=HTMLResponse)
async def data_deletion_page(request: Request) -> HTMLResponse:
    canonical = f"{settings.base_url}/data-deletion/"
    return templates.TemplateResponse(
        request=request,
        name="data_deletion.html",
        context=base_context(
            request,
            "en",
            page_heading="Data Deletion Instructions",
            page_title="Data Deletion Instructions · InstaStoryGo",
            page_description=(
                "How to request deletion of an InstaStoryGo login, creator or brand workspace "
                "data, connected Instagram data, and lookup history."
            ),
            canonical=canonical,
            alternates=[],
            page_updated=f"Last updated {INFO_UPDATED}",
            contact_email=PRIVACY_CONTACT_EMAIL,
            page_jsonld=_jsonld(
                {
                    "@context": "https://schema.org",
                    "@type": "WebPage",
                    "name": "Data Deletion Instructions",
                    "url": canonical,
                    "isPartOf": {"@id": f"{settings.base_url}/#website"},
                }
            ),
        ),
    )


@app.get("/privacy/data-deletion/{confirmation_code}")
async def meta_data_deletion_confirmation(
    confirmation_code: str,
    request: Request,
) -> HTMLResponse:
    canonical = f"{settings.base_url}/privacy/data-deletion/{confirmation_code}"
    return templates.TemplateResponse(
        request=request,
        name="data_deletion.html",
        context=base_context(
            request,
            "en",
            page_heading="Deletion Request Confirmed",
            page_title="Deletion Request Confirmed · InstaStoryGo",
            page_description="Confirmation for a Meta data-deletion request.",
            canonical=canonical,
            alternates=[],
            page_updated=f"Last updated {INFO_UPDATED}",
            contact_email=PRIVACY_CONTACT_EMAIL,
        ),
    )


@app.get("/terms/", response_class=HTMLResponse)
async def terms_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name="info.html", context=_info_context(request, "terms")
    )


@app.get("/{slug}/", response_class=HTMLResponse)
async def slug_page(request: Request, slug: str) -> HTMLResponse:
    lang = slug.lower()
    if lang in i18n.LANG_CODES:
        return render_landing(request, lang)

    username = normalize_username(slug)
    if not username:
        raise HTTPException(status_code=404, detail="not_found")

    profile = await get_profile(username)
    description = profile["biography"] or (
        f"Public Instagram profile @{profile['username']}."
    )
    entity: dict[str, Any] = {
        "@type": "Person",
        "name": profile.get("full_name") or profile["username"],
        "alternateName": f"@{profile['username']}",
        "url": f"https://www.instagram.com/{profile['username']}/",
    }
    if profile.get("avatar"):
        entity["image"] = profile["avatar"]
    if profile.get("biography"):
        entity["description"] = profile["biography"]
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context=base_context(
            request,
            "en",
            page_title=f"@{profile['username']} · InstaStoryGo",
            page_description=description,
            canonical=f"{settings.base_url}/{profile['username']}/",
            robots="noindex, nofollow" if profile["verification_status"] != "verified" else "index, follow",
            profile=profile,
            alternates=[],
            og_type="profile",
            profile_jsonld=_jsonld(
                {
                    "@context": "https://schema.org",
                    "@type": "ProfilePage",
                    "url": f"{settings.base_url}/{profile['username']}/",
                    "mainEntity": entity,
                }
            ),
        ),
    )


@app.exception_handler(ProfileError)
async def profile_error(request: Request, exc: ProfileError) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"ok": False, "error": exc.code, "message": exc.message},
            status_code=exc.http_status,
        )
    lang = "en"
    first = request.url.path.strip("/").split("/")[0].lower()
    if first in i18n.LANG_CODES:
        lang = first
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        context=base_context(
            request,
            lang,
            page_title=f"{ERROR_TITLES.get(exc.code, 'Error')} · InstaStoryGo",
            robots="noindex, nofollow",
            status_code=exc.http_status,
            error_title=ERROR_TITLES.get(exc.code, "Error"),
            error_message=exc.message,
            error_hint=_error_hint(exc),
        ),
        status_code=exc.http_status,
    )


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"ok": False, "error": f"http_{exc.status_code}", "message": "Request failed."},
            status_code=exc.status_code,
        )
    lang = "en"
    first = request.url.path.strip("/").split("/")[0].lower()
    if first in i18n.LANG_CODES:
        lang = first
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        context=base_context(
            request,
            lang,
            page_title="Page not found · InstaStoryGo",
            robots="noindex, nofollow",
            status_code=exc.status_code,
            error_title="Page not found",
            error_message="The page you requested does not exist.",
            error_hint="",
        ),
        status_code=exc.status_code,
    )
