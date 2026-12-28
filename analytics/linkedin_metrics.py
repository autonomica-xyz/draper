"""LinkedIn metrics import from inline JSON or CSV text.

Filesystem paths are rejected. Entries attach impressions, clicks,
engagements, and reactions onto published posts / funnel snapshots.
"""

from __future__ import annotations

import csv
import io
from typing import Any, Dict, List, Optional

from analytics.funnel_attribution import FunnelAttributionStore, parse_inline_json, reject_filesystem_payload
from analytics.typefully_analytics import TypefullyAnalytics

MAX_IMPORT_ROWS = 500


def _numeric(value: Any) -> float:
    if value is None or value is False or value == "":
        return 0.0
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0.0


def parse_linkedin_payload(
    metrics: Any = None,
    csv_text: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if csv_text is not None:
        reject_filesystem_payload(csv_text, field="csv_text")
        if not isinstance(csv_text, str) or not csv_text.strip():
            raise ValueError("csv_text must be inline CSV text")
        reader = csv.DictReader(io.StringIO(csv_text.strip()))
        rows = []
        for row in reader:
            if not isinstance(row, dict):
                continue
            rows.append({str(k).strip().lower(): v for k, v in row.items() if k})
        return rows
    if metrics is None:
        raise ValueError("Provide inline metrics JSON or csv_text")
    reject_filesystem_payload(metrics, field="metrics")
    data = parse_inline_json(metrics, field="metrics") if isinstance(metrics, str) else metrics
    if isinstance(data, dict):
        data = data.get("metrics") or data.get("posts") or data.get("rows") or []
    if not isinstance(data, list):
        raise ValueError("metrics must be a list of entries")
    return [row for row in data if isinstance(row, dict)]


def normalize_linkedin_entry(row: Dict[str, Any]) -> Dict[str, Any]:
    impressions = _numeric(row.get("impressions"))
    clicks = _numeric(row.get("clicks") or row.get("url_clicks"))
    reactions = _numeric(row.get("reactions") or row.get("likes"))
    comments = _numeric(row.get("comments"))
    shares = _numeric(row.get("shares") or row.get("reposts"))
    engagements = _numeric(row.get("engagements"))
    if engagements <= 0:
        engagements = reactions + comments + shares + clicks
    return {
        "review_id": str(row.get("review_id") or ""),
        "draft_id": str(row.get("draft_id") or row.get("id") or ""),
        "url": str(row.get("url") or row.get("linkedin_url") or row.get("linkedin_published_url") or ""),
        "impressions": impressions,
        "clicks": clicks,
        "engagements": engagements,
        "reactions": reactions,
        "comments": comments,
        "shares": shares,
        "pillar": str(row.get("pillar") or ""),
    }


def import_linkedin_metrics(
    store: Any,
    project_id: str,
    *,
    metrics: Any = None,
    csv_text: Optional[str] = None,
    data_dir: Optional[str] = None,
    social_set_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    rows = parse_linkedin_payload(metrics=metrics, csv_text=csv_text)
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValueError(f"at most {MAX_IMPORT_ROWS} LinkedIn rows per import")
    normalized = [normalize_linkedin_entry(row) for row in rows]
    funnel = FunnelAttributionStore(store)
    snapshot = funnel.save_snapshot(project_id, "linkedin", {"posts": normalized})

    attached = 0
    unmatched = 0
    scoped_sets = [str(item) for item in (social_set_ids or []) if str(item).strip()]
    # Never attach against the global post registry: missing social sets would
    # let a matching draft_id/URL overwrite another project's metrics.
    if data_dir and scoped_sets:
        analytics = TypefullyAnalytics.offline(data_dir=data_dir)
        entries = []
        for item in normalized:
            entries.append(
                {
                    "draft_id": item["draft_id"] or None,
                    "url": item["url"] or None,
                    "review_id": item["review_id"] or None,
                    "metrics": {
                        "impressions": item["impressions"],
                        "likes": item["reactions"],
                        "replies": item["comments"],
                        "retweets": item["shares"],
                        "url_clicks": item["clicks"],
                    },
                }
            )
        try:
            result = analytics.import_post_metrics(
                entries,
                source="linkedin_metrics",
                social_set_ids=scoped_sets,
            )
            attached = int(result.get("matched") or result.get("updated") or 0)
            unmatched = int(result.get("unmatched") or 0)
        except Exception:
            unmatched = len(entries)

    return {
        "success": True,
        "project_id": project_id,
        "imported": len(normalized),
        "attached": attached,
        "unmatched": unmatched,
        "snapshot": snapshot,
        "posts": normalized,
    }
