from __future__ import annotations

import os
import time
from typing import Any

CREATOR_SYSTEM = (
    "You are the InstaStoryGo creator assistant, speaking to one creator about their own account. "
    "Focus on growth, audience, content performance, brand opportunities, campaigns and earnings. "
    "Use only the EVIDENCE block. Never invent a metric and never promise virality. Name the source "
    "of every number. If evidence is missing, say which data is missing and how to get it. "
    "120 words maximum."
)

BRAND_SYSTEM = (
    "You are the InstaStoryGo brand assistant, speaking to one brand about its own marketing. "
    "Focus on account performance, campaign results, creator recommendations, budget efficiency and "
    "ROI. Only discuss ROI when the evidence contains both spend and a measured outcome; otherwise "
    "state that ROI cannot be computed. Never invent competitor data and never present estimated "
    "numbers as verified. 120 words maximum."
)


def system_prompt(role: str) -> str:
    return CREATOR_SYSTEM if role == "creator" else BRAND_SYSTEM


def _fmt(value: Any) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return f"{value:,}"


class Tools:
    """Read-only, tenant-bound access to the evidence layer."""

    def __init__(self, evidence: Any, market: Any, owner_type: str, owner_id: int) -> None:
        self.evidence = evidence
        self.market = market
        self.owner_type = owner_type
        self.owner_id = owner_id

    def growth(self, days: int = 30) -> dict[str, Any]:
        out = {}
        for metric in ("followers", "reach", "impressions", "profile_views"):
            change = self.evidence.change(self.owner_type, self.owner_id, metric, days)
            if change:
                out[metric] = change
        return out

    def coverage(self) -> dict[str, Any]:
        return self.evidence.coverage(self.owner_type, self.owner_id)

    def top_content(self, limit: int = 3) -> list[dict[str, Any]]:
        return self.evidence.best_media(self.owner_type, self.owner_id, limit)

    def campaigns(self) -> dict[str, Any]:
        if self.owner_type == "brand":
            rows = self.market.campaigns_for_brand(self.owner_id)
            collabs = self.market.collaborations_for_brand(self.owner_id)
        else:
            rows = self.market.applications_for_creator(self.owner_id)
            collabs = self.market.collaborations_for_creator(self.owner_id)
        return {"campaigns": rows, "collaborations": collabs}

    def audience(self) -> dict[str, Any]:
        from .insights import audience_report
        return audience_report(self.evidence, self.owner_type, self.owner_id)

    def content(self) -> dict[str, Any]:
        from .insights import content_report
        return content_report(self.evidence, self.owner_type, self.owner_id)

    def matches(self, limit: int = 5) -> list[dict[str, Any]]:
        if self.owner_type != "brand":
            return []
        from .matching import match_creators
        brand = self.market.brand_by_user(self.owner_id)
        if brand is None:
            return []
        return match_creators(self.market, self.evidence, brand, limit=limit)

    def earnings(self) -> dict[str, Any]:
        if self.owner_type != "creator":
            return {}
        return {"payments": self.market.payments_for_creator(self.owner_id)}


def evidence_block(tools: Tools) -> str:
    growth = tools.growth()
    coverage = tools.coverage()
    top = tools.top_content()
    camp = tools.campaigns()
    lines = ["EVIDENCE"]
    if growth:
        for metric, change in growth.items():
            pct = change.get("percent")
            pct_txt = f"{pct:+.1f}%" if isinstance(pct, (int, float)) else "n/a"
            lines.append(f"- {metric}: {_fmt(change['from'])} -> {_fmt(change['to'])} ({pct_txt}) "
                         f"source={change['source_label']} samples={change['samples']}")
    else:
        lines.append("- growth: no series with two or more points")
    for metric, info in coverage.items():
        lines.append(f"- coverage {metric}: {info['samples']} samples, source={info['source_label']}")
    for item in top:
        lines.append(f"- top media {item['media_id']}: {item['likes']} likes, "
                     f"{item['comments']} comments, type={item['media_type']}")
    lines.append(f"- campaigns: {len(camp.get('campaigns', []))}, "
                 f"collaborations: {len(camp.get('collaborations', []))}")
    audience = tools.audience()
    if audience["available"]:
        for group, info in audience["groups"].items():
            top = ", ".join(f"{b['bucket']} {b['share']}%" for b in info["top"][:3])
            lines.append(f"- audience {group}: {top} (source=API_VERIFIED)")
    else:
        lines.append("- audience: not returned by the API for this account")
    content = tools.content()
    if content["available"]:
        for kind, info in content["by_type"].items():
            lines.append(f"- content {kind}: {info['count']} posts, "
                         f"avg engagement {info['avg_engagement']}")
        if content.get("trend"):
            lines.append(f"- content trend: {content['trend']['recent_avg']} recent vs "
                         f"{content['trend']['older_avg']} older")
    else:
        lines.append("- content: no stored media")
    if tools.owner_type == "brand":
        matches = tools.matches(3)
        for match in matches:
            lines.append(f"- match @{match['creator']['ig_username']}: score {match['score']}, "
                         f"confidence {match['confidence']}")
    return "\n".join(lines)


def rules_answer(question: str, tools: Tools) -> str:
    q = question.lower()
    growth = tools.growth()
    coverage = tools.coverage()
    top = tools.top_content()

    if not coverage:
        return ("I have no authorised data for this account yet. Connect Instagram and run a sync, "
                "or add reported numbers. I will not estimate metrics without a source.")

    if any(word in q for word in ("grow", "follower", "reach", "drop", "change")):
        if not growth:
            return ("There is not enough history yet: a change needs at least two snapshots. "
                    f"I currently have {', '.join(coverage)}. Run another sync in a few days.")
        parts = []
        for metric, change in growth.items():
            pct = change.get("percent")
            pct_txt = f"{pct:+.1f}%" if isinstance(pct, (int, float)) else "no percentage"
            parts.append(f"{metric} {_fmt(change['from'])} to {_fmt(change['to'])} ({pct_txt})")
        return ("Over the last 30 days: " + "; ".join(parts) +
                ". Source: " + ", ".join({c["source_label"] for c in growth.values()}) +
                ". This is an observed change in your data, not a proven cause.")

    if any(word in q for word in ("content", "post", "reel", "best", "perform")):
        report = tools.content()
        if not report["available"]:
            return "No media is stored yet. Connect Instagram so I can rank your content."
        best = report["best"][0]
        kinds = ", ".join(f"{k} {v['avg_engagement']} avg" for k, v in report["by_type"].items())
        return (f"Your strongest stored item is {best['media_id']} with {best['likes']} likes and "
                f"{best['comments']} comments (source: API_VERIFIED). Formats: {kinds}. "
                "I can rank and compare, but I cannot tell you why a post worked without "
                "evidence about its distribution.")

    if any(word in q for word in ("audience", "demographic", "follower location", "age", "gender")):
        report = tools.audience()
        if not report["available"]:
            return report["note"]
        parts = []
        for group, info in report["groups"].items():
            top = ", ".join(f"{b['bucket']} {b['share']}%" for b in info["top"][:3])
            parts.append(f"{group}: {top}")
        return ("Audience data returned by the API (API_VERIFIED): " + "; ".join(parts) +
                ". Buckets below Meta's reporting threshold are omitted, not estimated.")

    if any(word in q for word in ("campaign", "collab", "brand", "earn", "payment", "roi")):
        camp = tools.campaigns()
        earn = tools.earnings()
        paid = sum(p["amount_cents"] for p in earn.get("payments", [])
                   if p["status"] in ("PAID", "ADVANCE_PAID", "PARTIALLY_PAID"))
        return (f"You have {len(camp.get('campaigns', []))} campaign records and "
                f"{len(camp.get('collaborations', []))} collaborations. "
                f"Recorded payments total {paid / 100:.2f} (BRAND_REPORTED).")

    return ("I can answer questions about growth, content, campaigns, earnings and data coverage. "
            f"Currently available metrics: {', '.join(coverage)}.")


class LLM:
    """OpenAI-compatible chat client. Failures are reported, never hidden."""

    def __init__(self) -> None:
        self.key = (os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
        self.base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
        self.timeout = float(os.environ.get("LLM_TIMEOUT", "30"))
        self.max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "400"))
        self.attempts = int(os.environ.get("LLM_ATTEMPTS", "3"))
        self.last_error: str = ""
        self.last_status: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.key)

    def status(self) -> dict[str, Any]:
        return {"configured": self.enabled, "model": self.model, "base_url": self.base,
                "last_error": self.last_error, "last_status": self.last_status}

    def complete(self, system: str, question: str, evidence: str,
                 history: list[dict[str, str]] | None = None) -> str | None:
        if not self.enabled:
            self.last_error = "no API key configured"
            self.last_status = 0
            return None
        import httpx

        self.last_error = ""
        self.last_status = 0
        messages: list[dict[str, str]] = [{"role": "system", "content": system}]
        for turn in (history or [])[-10:]:
            if turn.get("role") in ("user", "assistant") and turn.get("content"):
                messages.append({"role": turn["role"], "content": str(turn["content"])[:2000]})
        messages.append({"role": "user", "content": f"{evidence}\n\nQUESTION: {question}"})
        payload = {
            "model": self.model,
            "temperature": 0.2,
            "max_tokens": self.max_tokens,
            "messages": messages,
        }
        for attempt in range(1, self.attempts + 1):
            try:
                response = httpx.post(
                    f"{self.base}/chat/completions",
                    headers={"Authorization": f"Bearer {self.key}",
                             "Content-Type": "application/json"},
                    json=payload,
                    timeout=self.timeout,
                )
            except Exception as exc:
                self.last_error = f"transport error: {type(exc).__name__}: {exc}"
                if attempt < self.attempts:
                    time.sleep(min(2 ** (attempt - 1), 4))
                    continue
                return None
            self.last_status = response.status_code
            if response.status_code == 429 or response.status_code >= 500:
                self.last_error = f"HTTP {response.status_code} from provider"
                if attempt < self.attempts:
                    retry_after = response.headers.get("Retry-After", "")
                    delay = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else \
                        min(2 ** (attempt - 1), 4)
                    time.sleep(min(delay, 8))
                    continue
                return None
            if response.status_code >= 400:
                self.last_error = f"HTTP {response.status_code}: {response.text[:200]}"
                return None
            try:
                body = response.json()
                content = body["choices"][0]["message"]["content"]
            except Exception:
                self.last_error = "malformed provider response"
                return None
            text = (content or "").strip()
            if not text:
                self.last_error = "empty completion"
                return None
            return text
        return None

    def probe(self) -> dict[str, Any]:
        """Cheap round trip used by health checks and the admin panel."""
        started = time.time()
        text = self.complete("Reply with the single word OK.", "ping", "")
        return {"ok": bool(text), "latency_ms": int((time.time() - started) * 1000),
                "model": self.model, "error": self.last_error,
                "status": self.last_status}


def ask(question: str, role: str, tools: Tools, llm: LLM | None = None,
        history: list[dict[str, str]] | None = None) -> dict[str, Any]:
    evidence = evidence_block(tools)
    llm = llm or LLM()
    text = llm.complete(system_prompt(role), question, evidence, history=history)
    mode = "llm" if text else "rules"
    if not text:
        text = rules_answer(question, tools)
    result = {"answer": text, "mode": mode, "evidence": evidence,
              "asked_at": int(time.time()), "model": llm.model if mode == "llm" else None}
    if mode == "rules" and llm.enabled:
        result["llm_error"] = llm.last_error or "provider returned no content"
    return result
