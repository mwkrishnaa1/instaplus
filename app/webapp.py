from __future__ import annotations

import csv
import io
import secrets
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .accounts import AccountStore
from .ai import LLM, Tools, ask
from .billing import PLANS, SubscriptionStore
from .evidence import EvidenceStore
from .instagram import (InstagramError, authorize_url, exchange_code,
                        long_lived_token, refresh_token, sync_account)
from .market import MarketStore
from .matching import match_creators
from . import payments_gateway as gateway
from .competitors import CompetitorStore, fetch_public
from .conversations import ConversationStore
from .insights import audience_report, content_report, recommendations
from .jobs import JobsStore, Scheduler
from .notifications import NotificationStore
from .social import SocialStore, key_is_default

router = APIRouter()
accounts: AccountStore
market: MarketStore
evidence: EvidenceStore
billing: SubscriptionStore
social: SocialStore
jobs: JobsStore
competitors: CompetitorStore
conversations: ConversationStore
notifications: NotificationStore
scheduler: Scheduler | None = None
_initialized = False

SESSION_COOKIE = "isg_session"
CSRF_COOKIE = "isg_csrf"
CATEGORIES = ("Beauty", "Fashion", "Fitness", "Food", "Tech", "Travel", "Gaming", "Parenting", "Finance")


def init(data_dir: Any) -> None:
    global accounts, market, evidence, billing, social, jobs, competitors, conversations, notifications, _initialized
    if _initialized:
        close_stores()
    accounts = AccountStore(data_dir / "accounts.db")
    market = MarketStore(data_dir / "marketplace.db")
    evidence = EvidenceStore(data_dir / "evidence.db")
    billing = SubscriptionStore(data_dir / "billing.db")
    social = SocialStore(data_dir / "social.db")
    jobs = JobsStore(data_dir / "jobs.db")
    competitors = CompetitorStore(data_dir / "competitors.db")
    conversations = ConversationStore(data_dir / "conversations.db")
    notifications = NotificationStore(data_dir / "notifications.db")
    _initialized = True


def close_stores() -> None:
    """Close all database connections opened by init()."""
    global _initialized
    try:
        for store in (
            accounts, market, evidence, billing, social,
            jobs, competitors, conversations, notifications,
        ):
            connection = getattr(store, "_db", None)
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
    finally:
        _initialized = False

def init_once(data_dir: Any) -> None:
    """Initialise only when nothing has been initialised yet (tests set their own dir)."""
    if not _initialized:
        init(data_dir)


def _web() -> Any:
    from . import main as web
    return web


def current_user(request: Request) -> Any:
    return accounts.session_user(request.cookies.get(SESSION_COOKIE))


def _csrf(request: Request) -> str:
    return request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(24)


def _check_csrf(request: Request, form: Any) -> bool:
    sent = str(form.get("csrf", ""))
    stored = request.cookies.get(CSRF_COOKIE, "")
    return bool(sent and stored and secrets.compare_digest(sent, stored))


def render(request: Request, name: str, status: int = 200, **extra: Any) -> HTMLResponse:
    web = _web()
    ctx = web.base_context(request, "en", robots="noindex, nofollow", **extra)
    ctx["current_user"] = current_user(request)
    ctx["csrf_token"] = _csrf(request)
    owner_kind, owner_ref = _owner(ctx["current_user"]) if ctx["current_user"] else ("", 0)
    ctx["unread_count"] = (notifications.unread_count(owner_kind, owner_ref)
                           if owner_ref else 0)
    response = web.templates.TemplateResponse(request=request, name=name, context=ctx,
                                              status_code=status)
    response.set_cookie(CSRF_COOKIE, ctx["csrf_token"], httponly=True, samesite="lax",
                        max_age=3600, secure=request.url.scheme == "https")
    return response


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _login(request: Request, user: Any) -> RedirectResponse:
    token = accounts.create_session(user["id"])
    response = go("/app/")
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                        max_age=14 * 24 * 3600, secure=request.url.scheme == "https")
    return response


@router.get("/signup", response_class=HTMLResponse)
async def signup_page(request: Request, role: str = "creator") -> Response:
    if current_user(request):
        return go("/app/")
    return render(request, "auth.html", mode="signup",
                  role=role if role in ("creator", "brand") else "creator", error="", values={})


@router.post("/signup")
async def signup_submit(request: Request) -> Response:
    form = await request.form()
    values = {k: str(form.get(k, "")) for k in ("name", "email", "role")}
    role = values["role"] if values["role"] in ("creator", "brand") else "creator"
    if not _check_csrf(request, form):
        return render(request, "auth.html", status=400, mode="signup", role=role,
                      error="Your session expired. Please try again.", values=values)
    try:
        user = accounts.create_user(values["email"], str(form.get("password", "")),
                                    role, values["name"])
    except ValueError as exc:
        return render(request, "auth.html", status=400, mode="signup", role=role,
                      error=str(exc), values=values)
    market.audit(user["id"], "signup", "user", user["id"], {"role": user["role"]})
    return _login(request, user)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    if current_user(request):
        return go("/app/")
    return render(request, "auth.html", mode="login", role="creator", error="", values={})


@router.post("/login")
async def login_submit(request: Request) -> Response:
    form = await request.form()
    email = str(form.get("email", ""))
    if not _check_csrf(request, form):
        return render(request, "auth.html", status=400, mode="login", role="creator",
                      error="Your session expired. Please try again.", values={"email": email})
    user = accounts.authenticate(email, str(form.get("password", "")))
    if user is None:
        return render(request, "auth.html", status=401, mode="login", role="creator",
                      error="Email or password is incorrect.", values={"email": email})
    return _login(request, user)


@router.post("/logout")
async def logout(request: Request) -> Response:
    accounts.delete_session(request.cookies.get(SESSION_COOKIE))
    response = go("/")
    response.delete_cookie(SESSION_COOKIE)
    return response


@router.get("/app/", response_class=HTMLResponse)
async def dashboard(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    data: dict[str, Any] = {"user": user}
    if user["role"] == "creator":
        creator = market.creator_by_user(user["id"])
        if creator is None:
            return go("/app/creator/profile")
        data.update(creator=creator, applications=market.applications_for_creator(creator["id"]),
                    collaborations=market.collaborations_for_creator(creator["id"]),
                    payments=market.payments_for_creator(creator["id"]))
    elif user["role"] == "brand":
        brand = market.brand_by_user(user["id"])
        if brand is None:
            return go("/app/brand/profile")
        data.update(brand=brand, campaigns=market.campaigns_for_brand(brand["id"]),
                    collaborations=market.collaborations_for_brand(brand["id"]),
                    shortlist=market.shortlist(brand["id"]),
                    payments=market.payments_for_brand(brand["id"]))
    kind, owner_id = _owner(user)
    data["unread"] = notifications.unread_count(kind, owner_id) if owner_id else 0
    return render(request, "dashboard.html", **data)


@router.get("/app/campaigns", response_class=HTMLResponse)
async def campaigns_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    if user["role"] != "brand":
        return go("/app/opportunities")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    return render(request, "campaigns.html", brand=brand,
                  campaigns=market.campaigns_for_brand(brand["id"]))


@router.get("/app/collaborations", response_class=HTMLResponse)
async def collaborations_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/")
    if user["role"] == "creator":
        rows = market.collaborations_for_creator(owner_id)
    else:
        rows = market.collaborations_for_brand(owner_id)
    return render(request, "collaborations.html", collaborations=rows, user=user)


@router.get("/app/creator/profile", response_class=HTMLResponse)
async def creator_profile_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "creator":
        return go("/login")
    return render(request, "creator_form.html", creator=market.creator_by_user(user["id"]),
                  categories=CATEGORIES, error="")


@router.post("/app/creator/profile")
async def creator_profile_save(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "creator":
        return go("/login")
    form = await request.form()
    if not _check_csrf(request, form):
        return render(request, "creator_form.html", status=400, creator=None,
                      categories=CATEGORIES, error="Session expired, try again.")
    try:
        creator = market.upsert_creator(
            user["id"], ig_username=str(form.get("ig_username", "")),
            display_name=str(form.get("display_name", "")) or user["name"],
            category=str(form.get("category", "")), location=str(form.get("location", "")),
            followers=int(str(form.get("followers", "0")).replace(",", "") or 0),
            engagement_rate=float(str(form.get("engagement_rate", "0")) or 0),
            bio=str(form.get("bio", "")), portfolio_url=str(form.get("portfolio_url", "")),
        )
    except (ValueError, KeyError) as exc:
        return render(request, "creator_form.html", status=400, creator=None,
                      categories=CATEGORIES, error=f"Check the form: {exc}")
    market.add_snapshot("creator_snapshots", creator["id"], creator["followers"], "CREATOR_REPORTED")
    market.audit(user["id"], "creator_profile_saved", "creator", creator["id"])
    return go("/app/")


@router.get("/app/brand/profile", response_class=HTMLResponse)
async def brand_profile_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    return render(request, "brand_form.html", brand=market.brand_by_user(user["id"]),
                  categories=CATEGORIES, error="")


@router.post("/app/brand/profile")
async def brand_profile_save(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    form = await request.form()
    if not _check_csrf(request, form):
        return render(request, "brand_form.html", status=400, brand=None,
                      categories=CATEGORIES, error="Session expired, try again.")
    brand = market.upsert_brand(user["id"],
                                brand_name=str(form.get("brand_name", "")) or user["name"],
                                website=str(form.get("website", "")),
                                category=str(form.get("category", "")),
                                about=str(form.get("about", "")))
    market.audit(user["id"], "brand_profile_saved", "brand", brand["id"])
    return go("/app/")


@router.get("/app/opportunities", response_class=HTMLResponse)
async def opportunities_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    if user["role"] != "creator":
        return go("/app/")
    creator = market.creator_by_user(user["id"])
    if creator is None:
        return go("/app/creator/profile")
    applied = {row["campaign_id"] for row in market.applications_for_creator(creator["id"])}
    return render(request, "opportunities.html", campaigns=market.open_campaigns(),
                  creator=creator, applied=applied)


@router.get("/app/creators", response_class=HTMLResponse)
async def creators_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    q = request.query_params
    rows = market.search_creators(
        category=q.get("category", ""), location=q.get("location", ""), q=q.get("q", ""),
        min_followers=int(q.get("min", "0") or 0), max_followers=int(q.get("max", "0") or 0),
        sort=q.get("sort", "followers"))
    brand = market.brand_by_user(user["id"]) if user["role"] == "brand" else None
    shortlisted = {r["id"] for r in market.shortlist(brand["id"])} if brand else set()
    return render(request, "creators.html", creators=rows, categories=market.categories(),
                  filters=dict(q), shortlisted=shortlisted, brand=brand)


@router.get("/app/creators/{creator_id}", response_class=HTMLResponse)
async def creator_detail(request: Request, creator_id: int) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    creator = market.creator(creator_id)
    if creator is None:
        return go("/app/creators")
    brand = market.brand_by_user(user["id"]) if user["role"] == "brand" else None
    return render(request, "creator_detail.html", creator=creator, brand=brand,
                  shortlisted=bool(brand and market.is_shortlisted(brand["id"], creator_id)),
                  series=market.series("creator_snapshots", creator_id))


@router.post("/app/creators/{creator_id}/shortlist")
async def shortlist_toggle(request: Request, creator_id: int) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    form = await request.form()
    brand = market.brand_by_user(user["id"])
    if brand and _check_csrf(request, form):
        market.toggle_shortlist(brand["id"], creator_id)
    return go(str(form.get("next") or f"/app/creators/{creator_id}"))


@router.get("/app/campaigns/new", response_class=HTMLResponse)
async def campaign_new_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    if market.brand_by_user(user["id"]) is None:
        return go("/app/brand/profile")
    return render(request, "campaign_form.html", categories=CATEGORIES, error="")


@router.post("/app/campaigns/new")
async def campaign_create(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    form = await request.form()
    if not _check_csrf(request, form):
        return render(request, "campaign_form.html", status=400, categories=CATEGORIES,
                      error="Session expired, try again.")
    try:
        budget = int(float(str(form.get("budget", "0")).replace(",", "")) * 100)
        campaign = market.create_campaign(
            brand["id"], title=str(form.get("title", "")),
            description=str(form.get("description", "")), category=str(form.get("category", "")),
            budget_cents=budget, currency=str(form.get("currency", "INR")),
            deliverables=str(form.get("deliverables", "")),
            starts_at=str(form.get("starts_at", "")), ends_at=str(form.get("ends_at", "")))
    except (ValueError, KeyError) as exc:
        return render(request, "campaign_form.html", status=400, categories=CATEGORIES,
                      error=f"Check the form: {exc}")
    market.audit(user["id"], "campaign_created", "campaign", campaign["id"])
    return go(f"/app/campaigns/{campaign['id']}")


@router.get("/app/campaigns/{campaign_id}", response_class=HTMLResponse)
async def campaign_detail(request: Request, campaign_id: int) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    campaign = market.campaign(campaign_id)
    if campaign is None:
        return go("/app/")
    brand = market.brand_by_user(user["id"]) if user["role"] == "brand" else None
    creator = market.creator_by_user(user["id"]) if user["role"] == "creator" else None
    owner = bool(brand and campaign["brand_id"] == brand["id"])
    if user["role"] == "brand" and not owner:
        return go("/app/")
    applied = bool(creator and any(a["campaign_id"] == campaign_id
                                   for a in market.applications_for_creator(creator["id"])))
    return render(request, "campaign_detail.html", campaign=campaign, owner=owner,
                  applications=market.applications_for_campaign(campaign_id) if owner else [],
                  creator=creator, applied=applied)


@router.post("/app/campaigns/{campaign_id}/apply")
async def campaign_apply(request: Request, campaign_id: int) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "creator":
        return go("/login")
    creator = market.creator_by_user(user["id"])
    if creator is None:
        return go("/app/creator/profile")
    form = await request.form()
    if _check_csrf(request, form):
        try:
            market.apply(campaign_id, creator["id"], str(form.get("message", "")))
            market.audit(user["id"], "application_submitted", "campaign", campaign_id)
        except ValueError:
            pass
    return go(f"/app/campaigns/{campaign_id}")


@router.post("/app/applications/{app_id}/decide")
async def application_decide(request: Request, app_id: int) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    form = await request.form()
    app_row = market.application(app_id)
    if app_row is None:
        return go("/app/")
    campaign = market.campaign(app_row["campaign_id"])
    brand = market.brand_by_user(user["id"])
    if campaign is None or brand is None or campaign["brand_id"] != brand["id"]:
        return go("/app/")
    if _check_csrf(request, form):
        decision = str(form.get("decision", ""))
        try:
            agreed = int(float(str(form.get("agreed", "0")).replace(",", "") or 0) * 100)
        except ValueError:
            agreed = campaign["budget_cents"]
        if decision in ("ACCEPTED", "REJECTED"):
            market.decide_application(app_id, decision, agreed or campaign["budget_cents"])
            market.audit(user["id"], f"application_{decision.lower()}", "application", app_id)
    return go(f"/app/campaigns/{campaign['id']}")


@router.get("/app/collaborations/{collab_id}", response_class=HTMLResponse)
async def collaboration_page(request: Request, collab_id: int) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    collab = market.collaboration(collab_id)
    if collab is None:
        return go("/app/")
    creator = market.creator_by_user(user["id"]) if user["role"] == "creator" else None
    brand = market.brand_by_user(user["id"]) if user["role"] == "brand" else None
    allowed = (user["role"] == "admin" or
               bool(creator and creator["id"] == collab["creator_id"]) or
               bool(brand and collab["brand_id"] == brand["id"]))
    if not allowed:
        return go("/app/")
    rows = market.payments(collab_id)
    return render(request, "collaboration.html", collab=collab, creator=creator, brand=brand,
                  deliverables=market.deliverables(collab_id), payments=rows,
                  summary=market.payment_state(collab["agreed_cents"], rows))


@router.post("/app/collaborations/{collab_id}/deliverable")
async def deliverable_add(request: Request, collab_id: int) -> Response:
    user = current_user(request)
    collab = market.collaboration(collab_id)
    creator = market.creator_by_user(user["id"]) if user else None
    if collab is None or creator is None or creator["id"] != collab["creator_id"]:
        return go("/login")
    form = await request.form()
    url = str(form.get("url", ""))
    if _check_csrf(request, form) and url.startswith("https://"):
        market.add_deliverable(collab_id, str(form.get("kind", "post")), url)
        market.audit(user["id"], "deliverable_submitted", "collaboration", collab_id)
    return go(f"/app/collaborations/{collab_id}")


@router.post("/app/deliverables/{deliverable_id}/approve")
async def deliverable_approve(request: Request, deliverable_id: int) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    form = await request.form()
    if _check_csrf(request, form):
        market.approve_deliverable(deliverable_id)
        market.audit(user["id"], "deliverable_approved", "deliverable", deliverable_id)
    return go(str(form.get("next") or "/app/"))


@router.post("/app/collaborations/{collab_id}/payment")
async def payment_add(request: Request, collab_id: int) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    form = await request.form()
    collab = market.collaboration(collab_id)
    brand = market.brand_by_user(user["id"])
    if collab is None or brand is None or collab["brand_id"] != brand["id"]:
        return go("/app/")
    if _check_csrf(request, form):
        try:
            amount = int(float(str(form.get("amount", "0")).replace(",", "") or 0) * 100)
            market.add_payment(collab_id, amount, str(form.get("kind", "advance")),
                               str(form.get("status", "PAID")),
                               proof_url=str(form.get("proof_url", "")),
                               note=str(form.get("note", "")))
            market.audit(user["id"], "payment_recorded", "collaboration", collab_id,
                         {"amount_cents": amount})
        except ValueError:
            return go(f"/app/collaborations/{collab_id}?error=payment")
    return go(f"/app/collaborations/{collab_id}")


@router.post("/app/collaborations/{collab_id}/attribution")
async def attribution_set(request: Request, collab_id: int) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    form = await request.form()
    if _check_csrf(request, form):
        try:
            market.set_attribution(collab_id, int(str(form.get("followers", "0")) or 0))
            market.audit(user["id"], "attribution_set", "collaboration", collab_id)
        except ValueError:
            pass
    return go(f"/app/collaborations/{collab_id}")


@router.get("/app/payments", response_class=HTMLResponse)
async def payments_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    if user["role"] == "creator":
        creator = market.creator_by_user(user["id"])
        if creator is None:
            return go("/app/creator/profile")
        rows = market.payments_for_creator(creator["id"])
        collabs = market.collaborations_for_creator(creator["id"])
    else:
        brand = market.brand_by_user(user["id"])
        if brand is None:
            return go("/app/brand/profile")
        collabs = market.collaborations_for_brand(brand["id"])
        rows = []
        for collab in collabs:
            for row in market.payments(collab["id"]):
                rows.append({**row, "title": collab["title"],
                             "ig_username": collab["ig_username"]})
    summaries = [{"collab": c, **market.payment_state(c["agreed_cents"], market.payments(c["id"]))}
                 for c in collabs]
    return render(request, "payments.html", rows=rows, summaries=summaries, user=user)


@router.get("/app/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    series = market.series("brand_snapshots", brand["id"], days=730)
    collabs = market.collaborations_for_brand(brand["id"])
    return render(request, "analytics.html", brand=brand, series=series, collabs=collabs,
                  graph=build_graph(series, collabs))


@router.post("/app/brand/snapshot")
async def brand_snapshot(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    form = await request.form()
    if brand and _check_csrf(request, form):
        try:
            market.add_snapshot("brand_snapshots", brand["id"],
                                int(str(form.get("followers", "0")).replace(",", "") or 0),
                                "BRAND_REPORTED")
            market.audit(user["id"], "brand_snapshot_added", "brand", brand["id"])
        except ValueError:
            pass
    return go("/app/analytics")


@router.get("/app/analytics.csv")
async def analytics_csv(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["captured_at", "followers", "source_label"])
    for row in market.series("brand_snapshots", brand["id"], days=730):
        writer.writerow([datetime.fromtimestamp(row["captured_at"], timezone.utc).date().isoformat(),
                         row["followers"], row["source_label"]])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="follower-snapshots.csv"'})


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "admin":
        return go("/login")
    return render(request, "admin.html", users=accounts.list_users(), roles=accounts.count_users(),
                  counts=market.counts(), audit=market.audit_log())


W, H, PAD = 760, 300, 44


def build_graph(series: list[dict[str, Any]], collabs: list[dict[str, Any]]) -> dict[str, Any]:
    if len(series) < 2:
        return {"ready": False, "svg": "", "markers": []}
    xs = [row["captured_at"] for row in series]
    ys = [row["followers"] for row in series]
    x0, x1 = min(xs), max(xs)
    lo, hi = min(ys), max(ys)
    span = max(1, x1 - x0)
    pad_y = max(1, int((hi - lo) * 0.1))

    def sx(t: int) -> float:
        return PAD + (t - x0) / span * (W - 2 * PAD)

    def sy(v: float) -> float:
        return H - PAD - (v - lo) / max(1, (hi + pad_y) - (lo - pad_y)) * (H - 2 * PAD)

    total = " ".join(f"{sx(t):.1f},{sy(v):.1f}" for t, v in zip(xs, ys))
    base = ys[0]
    green = " ".join(f"{sx(t):.1f},{sy(v - base + lo):.1f}" for t, v in zip(xs, ys))
    markers = []
    for collab in collabs:
        if not collab.get("attributed_followers"):
            continue
        stamp = collab.get("started_at") or 0
        nearest = min(series, key=lambda r: abs(r["captured_at"] - stamp))
        label = datetime.fromtimestamp(nearest["captured_at"], timezone.utc).strftime("%B")
        markers.append({
            "id": collab["id"],
            "x": round(sx(nearest["captured_at"]), 1),
            "y": round(sy(nearest["followers"] - base + lo), 1),
            "label": f"{collab['ig_username'][:1].upper()} · +{collab['attributed_followers']} · {label}",
            "followers": collab["attributed_followers"],
        })
    return {"ready": True, "total": total, "green": green, "markers": markers,
            "min": lo, "max": hi, "width": W, "height": H, "pad": PAD}


def _owner(user: Any) -> tuple[str, int]:
    if user["role"] == "creator":
        creator = market.creator_by_user(user["id"])
        return "creator", creator["id"] if creator else 0
    if user["role"] == "brand":
        brand = market.brand_by_user(user["id"])
        return "brand", brand["id"] if brand else 0
    return "admin", user["id"]


def _profile_ready(user: Any) -> bool:
    kind, owner_id = _owner(user)
    return bool(owner_id)


def sync_one(account: dict[str, Any], client: Any = None) -> dict[str, Any]:
    """Sync one connected account, refreshing an expired token when possible."""
    import httpx
    web = _web()
    with (httpx.Client(timeout=30) if client is None else _nullcontext(client)) as client:
        token = social.token(account["id"])
        if token is None and web.settings.meta_app_secret:
            stale = social.token(account["id"], allow_expired=True)
            if stale:
                try:
                    body = refresh_token(client, stale)
                    token = body["access_token"]
                    social.replace_token(account["id"], token,
                                         int(time.time()) + int(body.get("expires_in", 0) or 0)
                                         or None)
                except InstagramError:
                    token = None
        if token is None:
            social.mark_sync(account["id"], "FAILED", "token expired or revoked")
            raise InstagramError("token expired or revoked")
        try:
            result = sync_account(client, token, evidence, account["owner_type"], account["owner_id"])
        except InstagramError as exc:
            social.mark_sync(account["id"], "FAILED", exc.reconnect_hint)
            if exc.auth_failed:
                social.mark_status(account["id"], "REVOKED")
            raise
        social.mark_sync(account["id"], "OK")
        return result


def refresh_competitors(brand_id: int, client: Any = None) -> dict[str, Any]:
    """Shared by the manual button and the daily job."""
    account = social.account("brand", brand_id)
    if account is None:
        return {"updated": 0, "errors": ["no connected brand account"]}
    import httpx
    updated, errors = 0, []
    refresh_enabled = bool(_web().settings.meta_app_secret)
    with (httpx.Client(timeout=30) if client is None else _nullcontext(client)) as client:
        token = social.token(account["id"])
        if token is None and refresh_enabled:
            stale = social.token(account["id"], allow_expired=True)
            if stale:
                try:
                    body = refresh_token(client, stale)
                    token = body["access_token"]
                    social.replace_token(
                        account["id"], token,
                        int(time.time()) + int(body.get("expires_in", 0) or 0) or None)
                except InstagramError as exc:
                    social.mark_sync(account["id"], "FAILED", exc.reconnect_hint)
                    if exc.auth_failed:
                        social.mark_status(account["id"], "REVOKED")
                    return {"updated": 0, "errors": [exc.reconnect_hint]}
        if token is None:
            social.mark_sync(account["id"], "FAILED", "token expired or revoked")
            return {"updated": 0, "errors": ["brand token expired or revoked"]}
        for entry in competitors.list(brand_id):
            try:
                data = fetch_public(client, token, account["ig_user_id"], entry["ig_username"])
            except InstagramError as exc:
                detail = f"@{entry['ig_username']}: {exc.reconnect_hint}"
                competitors.record_attempt(entry["id"], detail)
                errors.append(detail)
                if exc.auth_failed:
                    social.mark_sync(account["id"], "FAILED", exc.reconnect_hint)
                    social.mark_status(account["id"], "REVOKED")
                    break
                continue
            except Exception as exc:
                competitors.record_attempt(entry["id"], f"{type(exc).__name__}: {exc}")
                errors.append(f"@{entry['ig_username']}: {exc}")
                continue
            if data:
                competitors.record(entry["id"], data)
                competitors.record_attempt(entry["id"])
                updated += 1
    return {"updated": updated, "errors": errors}


class _nullcontext:
    def __init__(self, value: Any) -> None:
        self.value = value

    def __enter__(self) -> Any:
        return self.value

    def __exit__(self, *exc: Any) -> bool:
        return False


def notify_payment(order_id: str) -> None:
    order = billing.order(order_id)
    if order is None:
        return
    notifications.add(order["owner_type"], order["owner_id"], "payment", "Payment received",
                      f"Your {order['plan']} plan is active. Manage it from the plan page.",
                      "/app/subscription", f"paid:{order_id}")


def dispatch_renewal_reminders(now: int | None = None) -> int:
    created = 0
    for subscription in billing.renewals_due(within_days=3, now=now):
        expires = int(subscription["expires_at"])
        when = datetime.fromtimestamp(expires, timezone.utc).strftime("%d %b %Y")
        if notifications.add(
                subscription["owner_type"], subscription["owner_id"], "renewal",
                "Your plan expires soon",
                f"Your {subscription['plan']} plan ends on {when}. Renew to keep the paid limits.",
                "/app/subscription",
                f"renewal:{subscription['owner_type']}:{subscription['owner_id']}:{expires}"):
            created += 1
    return created


def run_job(job: dict[str, Any]) -> None:
    payload = json.loads(job["payload"] or "{}")
    kind = job["kind"]
    if kind == "sync_account":
        account = social.account_by_id(int(payload["account_id"]))
        if account is None or account["status"] != "CONNECTED":
            return
        sync_one(account)
    elif kind == "refresh_competitors":
        result = refresh_competitors(int(payload["brand_id"]))
        if result["errors"] and not result["updated"]:
            raise RuntimeError("; ".join(result["errors"]))
    elif kind == "subscription_expiry":
        expired_rows = billing.expire_due_rows()
        for subscription in expired_rows:
            notifications.add(
                subscription["owner_type"], subscription["owner_id"], "expired",
                "Your plan expired",
                f"The {subscription['plan']} plan ended and paid limits were removed. "
                "Renew from the plan page to restore them.",
                "/app/subscription",
                f"expired:{subscription['owner_type']}:{subscription['owner_id']}:"
                f"{subscription['expires_at']}")
        market.audit(None, "subscription_expiry_run", "subscription", None,
                     {"expired": len(expired_rows)})
    elif kind == "renewal_reminders":
        created = dispatch_renewal_reminders()
        market.audit(None, "renewal_reminder_run", "subscription", None,
                     {"notifications": created})
    elif kind == "order_expiry":
        market.audit(None, "order_expiry_run", "subscription_order", None,
                     {"expired": billing.expire_orders()})
    else:
        raise ValueError(f"unknown job kind: {kind}")


def enqueue_daily_jobs() -> int:
    day = time.strftime("%Y-%m-%d")
    created = 0
    for account in social.connected_accounts():
        if jobs.enqueue("sync_account", f"sync:{account['id']}:{day}",
                        {"account_id": account["id"]}):
            created += 1
    for brand in competitors.brands_with_accounts():
        if jobs.enqueue("refresh_competitors", f"competitors:{brand}:{day}",
                        {"brand_id": brand}):
            created += 1
    for kind in ("subscription_expiry", "renewal_reminders", "order_expiry"):
        if jobs.enqueue(kind, f"{kind}:{day}", {}):
            created += 1
    return created


def enqueue_daily_syncs() -> int:
    return enqueue_daily_jobs()


def start_scheduler(interval: int = 300) -> Scheduler:
    global scheduler
    if scheduler is None:
        scheduler = Scheduler(jobs, run_job, interval=interval)
        scheduler.start()
    return scheduler


def stop_scheduler() -> None:
    global scheduler
    if scheduler is not None:
        scheduler.stop()
        scheduler = None


@router.get("/app/instagram", response_class=HTMLResponse)
async def instagram_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    web = _web()
    account = social.account(kind, owner_id) if owner_id else None
    return render(request, "instagram.html", account=account,
                  configured=bool(web.settings.meta_app_id and web.settings.meta_app_secret),
                  coverage=evidence.coverage(kind, owner_id) if owner_id else {},
                  profile_ready=bool(owner_id), error="")


@router.get("/app/instagram/connect")
async def instagram_connect(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/instagram")
    web = _web()
    if not (web.settings.meta_app_id and web.settings.meta_app_secret):
        return render(request, "instagram.html", account=None, configured=False,
                      coverage={}, profile_ready=True,
                      error="Instagram is not configured on this deployment. "
                            "META_APP_ID and META_APP_SECRET are missing.")
    if key_is_default():
        return render(request, "instagram.html", account=None, configured=False,
                      coverage={}, profile_ready=True,
                      error="Token encryption key is not configured. Set TOKEN_ENCRYPTION_KEY "
                            "before connecting accounts.")
    state = social.start_state(kind, owner_id)
    redirect_uri = str(request.url_for("instagram_callback"))
    return RedirectResponse(authorize_url(web.settings.meta_app_id, redirect_uri, state),
                            status_code=303)


@router.get("/app/instagram/callback", name="instagram_callback", response_class=HTMLResponse)
async def instagram_callback(request: Request, code: str = "", state: str = "",
                             error: str = "") -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    if error:
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True, error=f"Instagram returned: {error}")
    pending = social.consume_state(state)
    if pending is None or not code:
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True, error="This connection link expired. Please try again.")
    kind, owner_id = _owner(user)
    if (pending["owner_type"], int(pending["owner_id"])) != (kind, int(owner_id)):
        market.audit(user["id"], "oauth_state_mismatch", "social_account", None,
                     {"state_owner_type": pending["owner_type"]})
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True,
                      error="This connection link belongs to a different account.", status=403)
    web = _web()
    import httpx
    try:
        with httpx.Client(timeout=30) as client:
            token_body = exchange_code(client, web.settings.meta_app_id,
                                       web.settings.meta_app_secret,
                                       str(request.url_for("instagram_callback")), code)
            short = token_body["access_token"]
            try:
                long_body = long_lived_token(client, web.settings.meta_app_secret, short)
                token, expires_in = long_body["access_token"], long_body.get("expires_in")
            except InstagramError:
                token, expires_in = short, None
            result = sync_account(client, token, evidence, pending["owner_type"],
                                  pending["owner_id"])
            profile = result.get("profile", {})
            account = social.connect(
                pending["owner_type"], pending["owner_id"],
                str(profile.get("user_id") or token_body.get("user_id", "")),
                str(profile.get("username", "")), str(profile.get("account_type", "PROFESSIONAL")),
                token, "instagram_business_basic,instagram_business_manage_insights",
                int(time.time()) + int(expires_in) if expires_in else None)
            social.mark_sync(account["id"], "OK")
    except (InstagramError, KeyError, httpx.HTTPError) as exc:
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True, error=f"Connection failed: {exc}")
    market.audit(user["id"], "instagram_connected", "social_account", account["id"])
    return go("/app/instagram")


@router.post("/app/instagram/sync")
async def instagram_sync(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    form = await request.form()
    account = social.account(kind, owner_id) if owner_id else None
    if account is None or not _check_csrf(request, form):
        return go("/app/instagram")
    try:
        result = sync_one(account)
        market.audit(user["id"], "instagram_synced", "social_account", account["id"],
                     {"metrics": result["metrics"]})
    except InstagramError as exc:
        hint = "Instagram rate limit reached; try again later." if exc.rate_limited else str(exc)
        return render(request, "instagram.html", account=social.account(kind, owner_id),
                      configured=True, coverage=evidence.coverage(kind, owner_id),
                      profile_ready=True, error=f"Sync failed: {hint}")
    return go("/app/instagram")


@router.post("/app/instagram/disconnect")
async def instagram_disconnect(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    form = await request.form()
    if owner_id and _check_csrf(request, form):
        social.disconnect(kind, owner_id)
        market.audit(user["id"], "instagram_disconnected", "social_account", None)
    return go("/app/instagram")


@router.get("/app/ai", response_class=HTMLResponse)
async def ai_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/creator/profile" if kind == "creator" else "/app/brand/profile")
    plan = billing.entitlement(kind, owner_id)
    conversations_list = conversations.list(kind, owner_id, agent=kind)
    conversation = None
    messages: list[dict[str, Any]] = []
    requested = request.query_params.get("c", "")
    if requested.isdigit():
        conversation = conversations.get(int(requested), kind, owner_id)
        if conversation is None or conversation["agent"] != kind:
            return go("/app/ai")
        messages = conversations.messages(conversation["id"])
    remaining = max(0, plan["limits"]["ai_questions_per_day"]
                    - billing.used(kind, owner_id, "ai_questions_per_day"))
    question = request.query_params.get("q", "")[:500]
    return render(request, "ai.html", answer=None, question=question, role=kind, plan=plan,
                  llm_enabled=LLM().enabled, remaining=remaining,
                  conversations=conversations_list, conversation=conversation,
                  messages=messages, llm_error="")


@router.post("/app/ai")
async def ai_ask(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    question = str(form.get("question", "")).strip()[:500]
    plan = billing.entitlement(kind, owner_id) if owner_id else None
    conversations_list = conversations.list(kind, owner_id, agent=kind) if owner_id else []
    if not _check_csrf(request, form) or not question or not owner_id:
        return go("/app/ai")
    conversation = None
    requested = str(form.get("conversation_id", "")).strip()
    if requested.isdigit():
        conversation = conversations.get(int(requested), kind, owner_id)
        if conversation is None or conversation["agent"] != kind:
            return go("/app/ai")
    if conversation is None:
        conversation = conversations.create(kind, owner_id, kind, question[:80])
    remaining = max(0, plan["limits"]["ai_questions_per_day"]
                    - billing.used(kind, owner_id, "ai_questions_per_day"))
    if not billing.consume(kind, owner_id, "ai_questions_per_day"):
        return render(request, "ai.html", answer={
            "answer": "You have reached today's question limit for your plan. "
                      "Upgrade to continue, or come back tomorrow.",
            "mode": "limit", "evidence": ""}, question=question, role=kind, plan=plan,
            llm_enabled=LLM().enabled, remaining=0,
            conversations=conversations_list, conversation=conversation,
            messages=conversations.messages(conversation["id"]), llm_error="")
    history = conversations.history(conversation["id"])
    conversations.add_message(conversation["id"], "user", question)
    tools = Tools(evidence, market, kind, owner_id)
    result = ask(question, kind, tools, history=history)
    conversations.add_message(conversation["id"], "assistant", result["answer"],
                              mode=result["mode"], evidence=result["evidence"])
    market.audit(user["id"], "ai_question", "ai", conversation["id"],
                 {"mode": result["mode"]})
    return go(f"/app/ai?c={conversation['id']}")


@router.post("/app/ai/{conversation_id}/delete")
async def ai_delete(request: Request, conversation_id: int) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    if owner_id and _check_csrf(request, form):
        conversations.delete(conversation_id, kind, owner_id)
    return go("/app/ai")


@router.get("/app/matches", response_class=HTMLResponse)
async def matches_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    campaign = None
    campaign_id = request.query_params.get("campaign")
    if campaign_id and campaign_id.isdigit():
        campaign = market.campaign(int(campaign_id))
    matches = match_creators(market, evidence, brand, campaign)
    return render(request, "matches.html", matches=matches, brand=brand, campaign=campaign,
                  campaigns=market.campaigns_for_brand(brand["id"]))


@router.get("/app/growth", response_class=HTMLResponse)
async def growth_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/")
    metrics = ("followers", "reach", "impressions", "profile_views")
    series = {m: evidence.series(kind, owner_id, m, 180) for m in metrics}
    changes = {m: evidence.change(kind, owner_id, m, 30) for m in metrics}
    followers = [{"captured_at": p["captured_on"], "followers": p["value"]}
                 for p in series["followers"]]
    return render(request, "growth.html", series=series, changes=changes,
                  coverage=evidence.coverage(kind, owner_id), kind=kind,
                  audience=audience_report(evidence, kind, owner_id),
                  content=content_report(evidence, kind, owner_id),
                  advice=recommendations(evidence, kind, owner_id),
                  graph=build_graph(followers, []))


def subscription_context(kind: str, owner_id: int) -> dict[str, Any]:
    options = {name: cfg for name, cfg in PLANS.items() if cfg["audience"] == kind}
    mandate_plans: dict[str, bool] = {}
    for name, cfg in options.items():
        if cfg["price_inr"] > 0 and gateway.configured():
            try:
                mandate_plans[name] = bool(gateway.plan_id_for(name))
            except gateway.GatewayError:
                mandate_plans[name] = False
    return {
        "plan": billing.current(kind, owner_id) if owner_id else None,
        "options": options,
        "kind": kind,
        "orders": billing.orders_for(kind, owner_id) if owner_id else [],
        "gateway_ready": gateway.configured(),
        "used": billing.used(kind, owner_id, "ai_questions_per_day") if owner_id else 0,
        "mandate": billing.mandate(kind, owner_id) if owner_id else None,
        "mandate_plans": mandate_plans,
    }


@router.get("/app/subscription", response_class=HTMLResponse)
async def subscription_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    plan = billing.current(kind, owner_id) if owner_id else None
    options = {name: cfg for name, cfg in PLANS.items() if cfg["audience"] == kind}
    return render(request, "subscription.html", error="",
                  **subscription_context(kind, owner_id))


@router.post("/app/subscription", response_class=HTMLResponse)
async def subscription_change(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    plan_name = str(form.get("plan", ""))
    plan = PLANS.get(plan_name)
    if not owner_id or not _check_csrf(request, form) or plan is None \
            or plan["audience"] != kind or plan["price_inr"] <= 0:
        return go("/app/subscription")
    if not gateway.configured():
        return render(request, "subscription.html", plan=billing.current(kind, owner_id),
                      options={n: c for n, c in PLANS.items() if c["audience"] == kind},
                      kind=kind, used=billing.used(kind, owner_id, "ai_questions_per_day"),
                      orders=billing.orders_for(kind, owner_id),
                      error="Payments are not configured on this server. "
                            "No plan was changed and nothing was charged.")
    try:
        order = gateway.create_order(plan["price_inr"] * 100,
                                     receipt=f"{kind}-{owner_id}-{int(time.time())}",
                                     notes={"plan": plan_name, "owner": f"{kind}:{owner_id}"})
    except gateway.GatewayError as exc:
        return render(request, "subscription.html", plan=billing.current(kind, owner_id),
                      options={n: c for n, c in PLANS.items() if c["audience"] == kind},
                      kind=kind, used=billing.used(kind, owner_id, "ai_questions_per_day"),
                      orders=billing.orders_for(kind, owner_id),
                      error=f"Could not start payment: {exc}")
    billing.record_order(order["id"], kind, owner_id, plan_name, plan["price_inr"] * 100)
    market.audit(user["id"], "order_created", "subscription_order", None,
                 {"plan": plan_name})
    return render(request, "checkout.html", order=order, plan_name=plan_name,
                  key_id=gateway.credentials()[0], amount=plan["price_inr"])


@router.post("/app/subscription/verify", response_class=HTMLResponse)
async def subscription_verify(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    order_id = str(form.get("razorpay_order_id", ""))
    payment_id = str(form.get("razorpay_payment_id", ""))
    signature = str(form.get("razorpay_signature", ""))
    order = billing.order(order_id)
    if order is None or (order["owner_type"], int(order["owner_id"])) != (kind, int(owner_id)):
        return go("/app/subscription")
    if not _check_csrf(request, form) or not gateway.verify_checkout(order_id, payment_id,
                                                                    signature):
        billing.mark_failed(order_id, "signature verification failed")
        market.audit(user["id"], "payment_verification_failed", "subscription_order", None)
        return render(request, "subscription.html", plan=billing.current(kind, owner_id),
                      options={n: c for n, c in PLANS.items() if c["audience"] == kind},
                      kind=kind, used=billing.used(kind, owner_id, "ai_questions_per_day"),
                      orders=billing.orders_for(kind, owner_id),
                      error="Payment could not be verified. No plan was changed.")
    try:
        payment = gateway.fetch_payment(payment_id)
    except gateway.GatewayError as exc:
        market.audit(user["id"], "payment_unconfirmed", "subscription_order", None,
                     {"reason": str(exc)[:120]})
        return render(request, "subscription.html", plan=billing.current(kind, owner_id),
                      options={n: c for n, c in PLANS.items() if c["audience"] == kind},
                      kind=kind, used=billing.used(kind, owner_id, "ai_questions_per_day"),
                      orders=billing.orders_for(kind, owner_id),
                      error="The payment could not be confirmed with the provider yet. "
                            "Nothing was activated; this order stays open for the webhook.")
    if str(payment.get("order_id")) != order_id or payment.get("status") not in (
            "captured", "authorized"):
        billing.mark_failed(order_id, "provider status not paid")
        market.audit(user["id"], "payment_rejected", "subscription_order", None,
                     {"provider_status": payment.get("status")})
        return render(request, "subscription.html", plan=billing.current(kind, owner_id),
                      options={n: c for n, c in PLANS.items() if c["audience"] == kind},
                      kind=kind, used=billing.used(kind, owner_id, "ai_questions_per_day"),
                      orders=billing.orders_for(kind, owner_id),
                      error="The provider reports this payment as unpaid. No plan was changed.")
    billing.mark_paid(order_id, payment_id)
    notify_payment(order_id)
    market.audit(user["id"], "payment_verified", "subscription_order", None,
                 {"plan": order["plan"]})
    return go("/app/subscription")


@router.post("/app/subscription/cancel")
async def subscription_cancel(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    if owner_id and _check_csrf(request, form):
        billing.cancel(kind, owner_id)
        market.audit(user["id"], "subscription_cancelled", "subscription", owner_id)
    return go("/app/subscription")


@router.post("/app/subscription/mandate")
async def subscription_mandate(request: Request) -> Response:
    """Create a provider-side subscription. Nothing is activated here: only webhooks can do that."""
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/")
    plan_name = str(form.get("plan", ""))
    context = subscription_context(kind, owner_id)
    if not _check_csrf(request, form):
        return render(request, "subscription.html", error="Session expired, try again.",
                      **context)
    plan = PLANS.get(plan_name)
    if plan is None or plan["audience"] != kind or plan["price_inr"] <= 0:
        return render(request, "subscription.html", error="Choose a paid plan for your account.",
                      **context)
    existing = billing.mandate(kind, owner_id)
    if existing and existing["status"] in ("CREATED", "ACTIVE", "PAUSED"):
        return render(request, "subscription.html",
                      error="An auto-renew mandate already exists for this account. "
                            "Cancel it before creating another.", **context)
    if not gateway.configured():
        return render(request, "subscription.html",
                      error="Payments are not configured on this deployment, so no mandate "
                            "was created.", **context)
    try:
        plan_id = gateway.plan_id_for(plan_name)
    except gateway.GatewayError as exc:
        return render(request, "subscription.html", error=str(exc), **context)
    if not plan_id:
        return render(request, "subscription.html",
                      error=f"No Razorpay plan id is mapped for {plan_name}. "
                            "Set RAZORPAY_PLAN_IDS to the plan ids from the Razorpay dashboard.",
                      **context)
    try:
        subscription = gateway.create_subscription(
            plan_id, total_count=12, notes={"owner_type": kind, "owner_id": str(owner_id),
                                            "plan": plan_name})
    except gateway.GatewayError as exc:
        market.audit(user["id"], "mandate_create_failed", "subscription", owner_id,
                     {"reason": str(exc)[:120]})
        return render(request, "subscription.html",
                      error="The provider refused the subscription request. Nothing changed.",
                      **context)
    billing.create_mandate(kind, owner_id, plan_name, str(subscription["id"]),
                           total_count=12,
                           status=str(subscription.get("status", "created")).upper())
    market.audit(user["id"], "mandate_created", "subscription", owner_id,
                 {"plan": plan_name})
    return render(request, "mandate_checkout.html", subscription_id=str(subscription["id"]),
                  key_id=os.environ.get("RAZORPAY_KEY_ID", ""), plan_name=plan_name,
                  price_inr=plan["price_inr"], csrf_token=_csrf(request))


@router.post("/app/subscription/mandate/cancel")
async def subscription_mandate_cancel(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    context = subscription_context(kind, owner_id) if owner_id else None
    if not owner_id or not _check_csrf(request, form):
        return go("/app/subscription")
    mandate = billing.mandate(kind, owner_id)
    if mandate is None or mandate["status"] in ("CANCELLED", "COMPLETED", "HALTED"):
        return render(request, "subscription.html", error="No active mandate to cancel.",
                      **context)
    try:
        gateway.cancel_subscription(mandate["subscription_id"])
    except gateway.GatewayError as exc:
        market.audit(user["id"], "mandate_cancel_failed", "subscription", owner_id,
                     {"reason": str(exc)[:120]})
        return render(request, "subscription.html",
                      error="The provider did not confirm the cancellation. Your plan is "
                            "unchanged.", **context)
    billing.update_mandate(mandate["subscription_id"], event="cancelled_by_user",
                           status="CANCELLED")
    billing.revoke(kind, owner_id)
    notifications.add(kind, owner_id, "subscription", "Auto-renew cancelled",
                      "The mandate was cancelled with the provider and the paid plan ended.",
                      "/app/subscription", f"mandate-cancelled:{mandate['subscription_id']}")
    market.audit(user["id"], "mandate_cancelled", "subscription", owner_id)
    return go("/app/subscription")


@router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request) -> Response:
    body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")
    if not gateway.verify_webhook(body, signature):
        return JSONResponse({"status": "invalid signature"}, status_code=400)
    try:
        event = json.loads(body or b"{}")
    except ValueError:
        return JSONResponse({"status": "invalid payload"}, status_code=400)
    event_id = request.headers.get("X-Razorpay-Event-Id") or hashlib.sha256(body).hexdigest()
    if not billing.claim_event(event_id):
        return JSONResponse({"status": "duplicate"})
    name = event.get("event", "")
    payload = event.get("payload") or {}
    subscription = payload.get("subscription", {}).get("entity", {})
    subscription_id = str(subscription.get("id", ""))
    if subscription_id and name.startswith("subscription."):
        local = billing.mandate_by_subscription(subscription_id)
        if local is None:
            return JSONResponse({"status": "unknown subscription"})
        owner_type, owner_id = local["owner_type"], int(local["owner_id"])
        current_end = subscription.get("current_end")
        current_end = int(current_end) if isinstance(current_end, (int, float)) else None
        payment = payload.get("payment", {}).get("entity", {})
        if name == "subscription.activated":
            billing.update_mandate(subscription_id, event=name, status="ACTIVE",
                                   paid_count=subscription.get("paid_count"),
                                   current_start=subscription.get("current_start"),
                                   current_end=current_end,
                                   charge_at=subscription.get("charge_at"))
            billing.activate_until(owner_type, owner_id, local["plan"], current_end)
            notifications.add(owner_type, owner_id, "subscription", "Subscription active",
                              f"Your {local['plan']} plan is active and renews automatically.",
                              "/app/subscription", f"mandate-active:{subscription_id}")
        elif name == "subscription.charged":
            billing.update_mandate(subscription_id, event=name, status="ACTIVE",
                                   paid_count=subscription.get("paid_count"),
                                   current_start=subscription.get("current_start"),
                                   current_end=current_end,
                                   charge_at=subscription.get("charge_at"),
                                   last_payment_id=payment.get("id"))
            billing.activate_until(owner_type, owner_id, local["plan"], current_end)
            notifications.add(owner_type, owner_id, "payment", "Renewal charged",
                              f"Razorpay charged the {local['plan']} plan. Access continues.",
                              "/app/subscription",
                              f"mandate-charge:{payment.get('id') or subscription_id}")
        elif name in ("subscription.cancelled", "subscription.halted"):
            billing.update_mandate(subscription_id, event=name,
                                   status="CANCELLED" if name.endswith("cancelled") else "HALTED",
                                   current_end=current_end, charge_at=subscription.get("charge_at"))
            billing.revoke(owner_type, owner_id)
            notifications.add(owner_type, owner_id, "subscription", "Subscription ended",
                              "The mandate ended, so the paid plan was removed.",
                              "/app/subscription", f"mandate-ended:{subscription_id}:{name}")
        elif name == "subscription.paused":
            billing.update_mandate(subscription_id, event=name, status="PAUSED",
                                   current_end=current_end)
        elif name == "subscription.completed":
            billing.update_mandate(subscription_id, event=name, status="COMPLETED",
                                   current_end=current_end)
            billing.revoke(owner_type, owner_id)
        return JSONResponse({"status": "ok"})
    payment = payload.get("payment", {}).get("entity", {})
    order_id = payment.get("order_id", "")
    if order_id and name == "payment.captured":
        billing.mark_paid(order_id, payment.get("id", ""))
        notify_payment(order_id)
    elif order_id and name == "payment.failed":
        billing.mark_failed(order_id, payment.get("error_description", "failed"))
    return JSONResponse({"status": "ok"})


@router.get("/app/instagram", response_class=HTMLResponse)
async def instagram_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    web = _web()
    account = social.account(kind, owner_id) if owner_id else None
    return render(request, "instagram.html", account=account,
                  configured=bool(web.settings.meta_app_id and web.settings.meta_app_secret),
                  coverage=evidence.coverage(kind, owner_id) if owner_id else {},
                  profile_ready=bool(owner_id), error="")


@router.get("/app/instagram/connect")
async def instagram_connect(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/instagram")
    web = _web()
    if not (web.settings.meta_app_id and web.settings.meta_app_secret):
        return render(request, "instagram.html", account=None, configured=False,
                      coverage={}, profile_ready=True,
                      error="Instagram is not configured on this deployment. "
                            "META_APP_ID and META_APP_SECRET are missing.")
    if key_is_default():
        return render(request, "instagram.html", account=None, configured=False,
                      coverage={}, profile_ready=True,
                      error="Token encryption key is not configured. Set TOKEN_ENCRYPTION_KEY "
                            "before connecting accounts.")
    state = social.start_state(kind, owner_id)
    redirect_uri = str(request.url_for("instagram_callback"))
    return RedirectResponse(authorize_url(web.settings.meta_app_id, redirect_uri, state),
                            status_code=303)


@router.get("/app/instagram/callback", name="instagram_callback", response_class=HTMLResponse)
async def instagram_callback(request: Request, code: str = "", state: str = "",
                             error: str = "") -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    if error:
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True, error=f"Instagram returned: {error}")
    pending = social.consume_state(state)
    if pending is None or not code:
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True, error="This connection link expired. Please try again.")
    kind, owner_id = _owner(user)
    if (pending["owner_type"], int(pending["owner_id"])) != (kind, int(owner_id)):
        market.audit(user["id"], "oauth_state_mismatch", "social_account", None,
                     {"state_owner_type": pending["owner_type"]})
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True,
                      error="This connection link belongs to a different account.", status=403)
    web = _web()
    import httpx
    try:
        with httpx.Client(timeout=30) as client:
            token_body = exchange_code(client, web.settings.meta_app_id,
                                       web.settings.meta_app_secret,
                                       str(request.url_for("instagram_callback")), code)
            short = token_body["access_token"]
            try:
                long_body = long_lived_token(client, web.settings.meta_app_secret, short)
                token, expires_in = long_body["access_token"], long_body.get("expires_in")
            except InstagramError:
                token, expires_in = short, None
            result = sync_account(client, token, evidence, pending["owner_type"],
                                  pending["owner_id"])
            profile = result.get("profile", {})
            account = social.connect(
                pending["owner_type"], pending["owner_id"],
                str(profile.get("user_id") or token_body.get("user_id", "")),
                str(profile.get("username", "")), str(profile.get("account_type", "PROFESSIONAL")),
                token, "instagram_business_basic,instagram_business_manage_insights",
                int(time.time()) + int(expires_in) if expires_in else None)
            social.mark_sync(account["id"], "OK")
    except (InstagramError, KeyError, httpx.HTTPError) as exc:
        return render(request, "instagram.html", account=None, configured=True, coverage={},
                      profile_ready=True, error=f"Connection failed: {exc}")
    market.audit(user["id"], "instagram_connected", "social_account", account["id"])
    return go("/app/instagram")


@router.post("/app/instagram/sync")
async def instagram_sync(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    form = await request.form()
    account = social.account(kind, owner_id) if owner_id else None
    if account is None or not _check_csrf(request, form):
        return go("/app/instagram")
    try:
        result = sync_one(account)
        market.audit(user["id"], "instagram_synced", "social_account", account["id"],
                     {"metrics": result["metrics"]})
    except InstagramError as exc:
        hint = "Instagram rate limit reached; try again later." if exc.rate_limited else str(exc)
        return render(request, "instagram.html", account=social.account(kind, owner_id),
                      configured=True, coverage=evidence.coverage(kind, owner_id),
                      profile_ready=True, error=f"Sync failed: {hint}")
    return go("/app/instagram")


@router.post("/app/instagram/disconnect")
async def instagram_disconnect(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    form = await request.form()
    if owner_id and _check_csrf(request, form):
        social.disconnect(kind, owner_id)
        market.audit(user["id"], "instagram_disconnected", "social_account", None)
    return go("/app/instagram")


@router.get("/app/ai", response_class=HTMLResponse)
async def ai_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    plan = billing.current(kind, owner_id) if owner_id else None
    question = request.query_params.get("q", "")[:500]
    return render(request, "ai.html", answer=None, question=question, role=kind, plan=plan,
                  llm_enabled=LLM().enabled,
                  remaining=(plan["limits"]["ai_questions_per_day"]
                             - billing.used(kind, owner_id, "ai_questions_per_day"))
                  if plan else 0)


@router.post("/app/ai")
async def ai_ask(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    question = str(form.get("question", "")).strip()[:500]
    plan = billing.current(kind, owner_id) if owner_id else None
    if not _check_csrf(request, form) or not question:
        return go("/app/ai")
    if not owner_id:
        return render(request, "ai.html", answer=None, question=question, role=kind,
                      plan=plan, llm_enabled=LLM().enabled, remaining=0)
    if not billing.consume(kind, owner_id, "ai_questions_per_day"):
        return render(request, "ai.html", answer={
            "answer": "You have reached today's question limit for your plan. "
                      "Upgrade to continue, or come back tomorrow.",
            "mode": "limit", "evidence": ""}, question=question, role=kind, plan=plan,
            llm_enabled=LLM().enabled, remaining=0)
    tools = Tools(evidence, market, kind, owner_id)
    result = ask(question, kind, tools)
    market.audit(user["id"], "ai_question", "ai", None, {"mode": result["mode"]})
    return render(request, "ai.html", answer=result, question=question, role=kind, plan=plan,
                  llm_enabled=LLM().enabled,
                  remaining=plan["limits"]["ai_questions_per_day"]
                  - billing.used(kind, owner_id, "ai_questions_per_day"))


@router.get("/app/matches", response_class=HTMLResponse)
async def matches_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    campaign = None
    campaign_id = request.query_params.get("campaign")
    if campaign_id and campaign_id.isdigit():
        campaign = market.campaign(int(campaign_id))
    matches = match_creators(market, evidence, brand, campaign)
    return render(request, "matches.html", matches=matches, brand=brand, campaign=campaign,
                  campaigns=market.campaigns_for_brand(brand["id"]))


@router.get("/app/growth", response_class=HTMLResponse)
async def growth_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/")
    metrics = ("followers", "reach", "impressions", "profile_views")
    series = {m: evidence.series(kind, owner_id, m, 180) for m in metrics}
    changes = {m: evidence.change(kind, owner_id, m, 30) for m in metrics}
    followers = [{"captured_at": p["captured_on"], "followers": p["value"]}
                 for p in series["followers"]]
    return render(request, "growth.html", series=series, changes=changes,
                  coverage=evidence.coverage(kind, owner_id), kind=kind,
                  audience=audience_report(evidence, kind, owner_id),
                  content=content_report(evidence, kind, owner_id),
                  advice=recommendations(evidence, kind, owner_id),
                  graph=build_graph(followers, []))


def subscription_context(kind: str, owner_id: int) -> dict[str, Any]:
    options = {name: cfg for name, cfg in PLANS.items() if cfg["audience"] == kind}
    mandate_plans: dict[str, bool] = {}
    for name, cfg in options.items():
        if cfg["price_inr"] > 0 and gateway.configured():
            try:
                mandate_plans[name] = bool(gateway.plan_id_for(name))
            except gateway.GatewayError:
                mandate_plans[name] = False
    return {
        "plan": billing.current(kind, owner_id) if owner_id else None,
        "options": options,
        "kind": kind,
        "orders": billing.orders_for(kind, owner_id) if owner_id else [],
        "gateway_ready": gateway.configured(),
        "used": billing.used(kind, owner_id, "ai_questions_per_day") if owner_id else 0,
        "mandate": billing.mandate(kind, owner_id) if owner_id else None,
        "mandate_plans": mandate_plans,
    }


@router.get("/app/subscription", response_class=HTMLResponse)
async def subscription_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    plan = billing.current(kind, owner_id) if owner_id else None
    options = {name: cfg for name, cfg in PLANS.items() if cfg["audience"] == kind}
    return render(request, "subscription.html", error="",
                  **subscription_context(kind, owner_id))


@router.post("/app/subscription")
async def subscription_change(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    plan_name = str(form.get("plan", ""))
    if owner_id and _check_csrf(request, form):
        try:
            billing.assign(kind, owner_id, plan_name)
            market.audit(user["id"], "plan_changed", "subscription", owner_id, {"plan": plan_name})
        except ValueError:
            pass
    return go("/app/subscription")


@router.get("/app/competitors", response_class=HTMLResponse)
async def competitors_page(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    if brand is None:
        return go("/app/brand/profile")
    return render(request, "competitors.html", brand=brand,
                  entries=competitors.compare(brand["id"]), error="",
                  configured=bool(gateway.configured()) or True)


@router.post("/app/competitors/add")
async def competitors_add(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    form = await request.form()
    if brand and _check_csrf(request, form):
        username = str(form.get("username", "")).strip().lstrip("@").lower()
        import re
        if not re.fullmatch(r"[a-z0-9._]{1,30}", username):
            return render(request, "competitors.html", brand=brand,
                          entries=competitors.compare(brand["id"]),
                          error="Enter a valid public Instagram username.",
                          configured=True)
        if competitors.add(brand["id"], username):
            competitor = next(
                (item for item in competitors.list(brand["id"])
                 if item["ig_username"] == username),
                None,
            )
            account = social.account("brand", brand["id"])
            if competitor and account:
                token = social.token(account["id"])
                if token:
                    import httpx
                    try:
                        with httpx.Client(timeout=30) as client:
                            data = fetch_public(
                                client, token, account["ig_user_id"], username)
                        if data:
                            competitors.record(competitor["id"], data)
                            competitors.record_attempt(competitor["id"])
                    except InstagramError as exc:
                        competitors.record_attempt(
                            competitor["id"], f"@{username}: {exc.reconnect_hint}")
                        if exc.auth_failed:
                            social.mark_sync(account["id"], "FAILED", exc.reconnect_hint)
                            social.mark_status(account["id"], "REVOKED")
                    except Exception as exc:
                        competitors.record_attempt(
                            competitor["id"], f"@{username}: {type(exc).__name__}: {exc}")
            market.audit(user["id"], "competitor_added", "competitor", None,
                         {"username": username})
    return go("/app/competitors")


@router.post("/app/competitors/remove")
async def competitors_remove(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    form = await request.form()
    if brand and _check_csrf(request, form) and str(form.get("id", "")).isdigit():
        competitors.remove(brand["id"], int(form["id"]))
    return go("/app/competitors")


@router.post("/app/competitors/refresh", response_class=HTMLResponse)
async def competitors_refresh(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "brand":
        return go("/login")
    brand = market.brand_by_user(user["id"])
    form = await request.form()
    if brand is None or not _check_csrf(request, form):
        return go("/app/competitors")
    result = refresh_competitors(brand["id"])
    if result["updated"]:
        market.audit(user["id"], "competitors_refreshed", "brand", brand["id"],
                     {"updated": result["updated"]})
    return render(request, "competitors.html", brand=brand,
                  entries=competitors.compare(brand["id"]),
                  error="; ".join(result["errors"]))


@router.get("/api/ai/status")
async def ai_status(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return JSONResponse({"error": "login required"}, status_code=401)
    from .ai import LLM
    return JSONResponse(LLM().status())


@router.get("/admin/jobs", response_class=HTMLResponse)
async def admin_jobs(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "admin":
        return go("/login")
    return render(request, "admin_jobs.html", jobs=jobs.recent(50), stats=jobs.stats(),
                  orders=billing.orders_for_admin(50) if hasattr(billing, "orders_for_admin") else [])


@router.post("/admin/jobs/run")
async def admin_jobs_run(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "admin":
        return go("/login")
    form = await request.form()
    if _check_csrf(request, form):
        jobs.run_pending(run_job)
    return go("/admin/jobs")


@router.post("/admin/refund")
async def admin_refund(request: Request) -> Response:
    user = current_user(request)
    if user is None or user["role"] != "admin":
        return go("/login")
    form = await request.form()
    if not _check_csrf(request, form):
        return go("/admin/jobs")
    order_id = str(form.get("order_id", ""))
    order = billing.order(order_id)
    if order is None or order["status"] != "PAID" or not order.get("payment_id"):
        return go("/admin/jobs")
    try:
        gateway.refund(order["payment_id"])
    except gateway.GatewayError as exc:
        market.audit(user["id"], "refund_failed", "subscription_order", None,
                     {"reason": str(exc)[:120]})
        return go("/admin/jobs")
    billing.mark_refunded(order_id)
    market.audit(user["id"], "refund_issued", "subscription_order", None,
                 {"order": order_id})
    return go("/admin/jobs")


@router.get("/app/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    kind, owner_id = _owner(user)
    if not owner_id:
        return go("/app/")
    return render(request, "notifications.html",
                  entries=notifications.list(kind, owner_id, 50),
                  unread=notifications.unread_count(kind, owner_id), role=kind)


@router.post("/app/notifications/read-all")
async def notifications_read_all(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    if owner_id and _check_csrf(request, form):
        notifications.mark_all_read(kind, owner_id)
    return go("/app/notifications")


@router.post("/app/notifications/{notification_id}/read")
async def notification_read(request: Request, notification_id: int) -> Response:
    user = current_user(request)
    if user is None:
        return go("/login")
    form = await request.form()
    kind, owner_id = _owner(user)
    if owner_id and _check_csrf(request, form):
        notifications.mark_read(notification_id, kind, owner_id)
    return go("/app/notifications")
