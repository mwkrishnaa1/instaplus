from __future__ import annotations

from typing import Any

MISSING_AUDIENCE = (
    "Instagram did not return audience demographics for this account. Meta exposes them only for "
    "professional accounts above its thresholds, so nothing is shown rather than estimated."
)
MISSING_REACH = (
    "Per-post reach and impressions were not returned for these posts, so ranking uses likes "
    "and comments only. Meta omits per-post insights for media types and accounts it does not "
    "report on."
)


def _metric_observed(item: dict[str, Any], name: str) -> bool:
    status = item.get(f"{name}_status")
    if status is not None:
        return status == "observed"
    return item.get(name) is not None


def _engagement(item: dict[str, Any]) -> int | None:
    if not (_metric_observed(item, "likes") and _metric_observed(item, "comments")):
        return None
    return int(item["likes"]) + int(item["comments"])


def audience_report(evidence: Any, owner_type: str, owner_id: int) -> dict[str, Any]:
    groups = evidence.audience(owner_type, owner_id)
    if not groups:
        return {"available": False, "groups": {}, "note": MISSING_AUDIENCE}
    summary: dict[str, Any] = {}
    for group, buckets in groups.items():
        total = sum(buckets.values())
        top = sorted(buckets.items(), key=lambda kv: kv[1], reverse=True)[:5]
        summary[group] = {
            "buckets": buckets,
            "total": total,
            "top": [{"bucket": name, "count": count,
                     "share": round(count / total * 100, 1) if total else None}
                    for name, count in top],
        }
    return {"available": True, "groups": summary, "note": ""}


def content_report(evidence: Any, owner_type: str, owner_id: int,
                   limit: int = 50) -> dict[str, Any]:
    media = evidence.media(owner_type, owner_id, limit)
    if not media:
        return {"available": False, "note": "No media is stored yet.", "best": [], "weakest": [],
                "by_type": {}, "trend": None}
    for item in media:
        item["reach"] = evidence.media_metric(owner_type, owner_id, str(item["media_id"]))
        item["impressions"] = evidence.media_metric(owner_type, owner_id,
                                                    str(item["media_id"]), "impressions")
        item["engagement"] = _engagement(item)
    ranked = sorted(
        (item for item in media if item["engagement"] is not None),
        key=lambda item: item["engagement"],
        reverse=True,
    )
    by_type: dict[str, dict[str, Any]] = {}
    for item in media:
        kind = item.get("media_type") or "UNKNOWN"
        bucket = by_type.setdefault(
            kind,
            {"count": 0, "metric_count": 0, "likes": 0, "comments": 0,
             "_engagement_total": 0},
        )
        bucket["count"] += 1
        if _metric_observed(item, "likes"):
            bucket["likes"] += int(item["likes"])
        if _metric_observed(item, "comments"):
            bucket["comments"] += int(item["comments"])
        if item["engagement"] is not None:
            bucket["metric_count"] += 1
            bucket["_engagement_total"] += item["engagement"]
    for bucket in by_type.values():
        bucket["avg_engagement"] = (
            round(bucket["_engagement_total"] / bucket["metric_count"], 1)
            if bucket["metric_count"] else None
        )
        del bucket["_engagement_total"]

    ordered = sorted(
        (
            item for item in media
            if item["engagement"] is not None
            and (
                item.get("posted_at_status") == "observed"
                if item.get("posted_at_status") is not None
                else item.get("posted_at") is not None
            )
        ),
        key=lambda item: int(item["posted_at"]),
        reverse=True,
    )
    trend = None
    if len(ordered) >= 6:
        recent = sum(_engagement(m) for m in ordered[:3]) / 3
        older = sum(_engagement(m) for m in ordered[3:6]) / 3
        trend = {"recent_avg": round(recent, 1), "older_avg": round(older, 1),
                 "delta": round(recent - older, 1),
                 "note": "Comparison of the three newest and three previous stored posts."}
    has_reach = any(item.get("reach") is not None for item in media)
    return {
        "available": True,
        "note": "" if has_reach else MISSING_REACH,
        "reach_available": has_reach,
        "engagement_available": bool(ranked),
        "unknown_engagement_count": len(media) - len(ranked),
        "best": ranked[:3],
        "weakest": ranked[-3:] if len(ranked) > 3 else [],
        "by_type": by_type,
        "trend": trend,
    }


def recommendations(evidence: Any, owner_type: str, owner_id: int) -> list[dict[str, str]]:
    """Evidence-backed suggestions only; each one names the data behind it."""
    out: list[dict[str, str]] = []
    report = content_report(evidence, owner_type, owner_id)
    if report["available"]:
        by_type = report["by_type"]
        comparable = [
            item for item in by_type.items() if item[1]["avg_engagement"] is not None
        ]
        if len(comparable) > 1:
            best_type = max(comparable, key=lambda kv: kv[1]["avg_engagement"])
            out.append({
                "advice": f"{best_type[0]} content averages "
                          f"{best_type[1]['avg_engagement']} likes and comments per post, "
                          "the highest of your stored formats.",
                "evidence": f"{best_type[1]['count']} stored {best_type[0]} posts",
            })
        trend = report.get("trend")
        if trend and trend["delta"] < 0:
            out.append({
                "advice": "Your three newest posts engaged less than the three before them.",
                "evidence": f"{trend['recent_avg']} vs {trend['older_avg']} average interactions",
            })
    growth = evidence.change(owner_type, owner_id, "followers", 30)
    if growth and growth.get("percent") is not None:
        out.append({
            "advice": f"Followers changed {growth['percent']:+.1f}% over 30 days.",
            "evidence": f"{growth['samples']} snapshots, source {growth['source_label']}",
        })
    if not out:
        out.append({"advice": "Not enough stored data for a recommendation yet.",
                    "evidence": "no media or two-point follower series"})
    return out
