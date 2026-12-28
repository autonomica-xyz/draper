"""Ingest Google Search Console striking-distance opportunities into Idea Lab."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

from analytics.funnel_attribution import parse_inline_json


def new_id(prefix: str = "") -> str:
    value = uuid.uuid4().hex
    return f"{prefix}{value}" if prefix else value


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

SOURCE_TYPE = "gsc_opportunity"
DEFAULT_MIN_IMPRESSIONS = 50.0
DEFAULT_LOW_CTR = 0.02
STRIKING_MIN = 4.0
STRIKING_MAX = 14.0
MAX_ROWS = 500


def normalize_query(query: str) -> str:
    text = re.sub(r"\s+", " ", (query or "").strip().lower())
    return text


def normalize_page_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


def opportunity_key(query: str, page: str) -> str:
    return f"{normalize_query(query)}|{normalize_page_url(page)}"


def opportunity_score(
    *,
    impressions: float,
    clicks: float,
    ctr: float,
    position: float,
) -> float:
    impressions = max(0.0, float(impressions or 0))
    clicks = max(0.0, float(clicks or 0))
    ctr = max(0.0, float(ctr or 0))
    position = max(0.0, float(position or 0))
    striking = STRIKING_MIN <= position <= STRIKING_MAX
    low_ctr_gap = impressions >= DEFAULT_MIN_IMPRESSIONS and ctr <= DEFAULT_LOW_CTR
    position_weight = 1.0
    if striking:
        # Closer to page one ranks higher inside the striking-distance band.
        position_weight = 1.0 + ((STRIKING_MAX - position) / 10.0)
    gap_weight = 1.0 + max(0.0, DEFAULT_LOW_CTR - ctr) * 10.0
    if low_ctr_gap:
        gap_weight += 0.5
    return round(impressions * position_weight * gap_weight + clicks, 4)


def classify_opportunity(row: Dict[str, Any]) -> Optional[str]:
    impressions = float(row.get("impressions") or 0)
    position = float(row.get("position") or 0)
    ctr = float(row.get("ctr") or 0)
    if impressions < DEFAULT_MIN_IMPRESSIONS:
        return None
    if STRIKING_MIN <= position <= STRIKING_MAX:
        return "striking_distance"
    if ctr <= DEFAULT_LOW_CTR and impressions >= DEFAULT_MIN_IMPRESSIONS:
        return "low_ctr_gap"
    return None


def _row_fields(row: Dict[str, Any]) -> Dict[str, Any]:
    keys = row.get("keys") if isinstance(row.get("keys"), list) else []
    query = str(row.get("query") or (keys[0] if keys else "") or "")
    page = str(row.get("page") or (keys[1] if len(keys) > 1 else "") or "")
    impressions = float(row.get("impressions") or 0)
    clicks = float(row.get("clicks") or 0)
    ctr = row.get("ctr")
    if ctr is None and impressions:
        ctr = clicks / impressions
    return {
        "query": query,
        "page": page,
        "impressions": impressions,
        "clicks": clicks,
        "ctr": float(ctr or 0),
        "position": float(row.get("position") or 0),
    }


class GscOpportunityImporter:
    def __init__(self, store: Any):
        self.store = store

    def existing_keys(self, project_id: str) -> Dict[str, Dict[str, Any]]:
        found: Dict[str, Dict[str, Any]] = {}
        for record in self.store.list_source_material_records(project_id=project_id) or []:
            source_type = record.get("source_type") or (record.get("metadata_json") or {}).get(
                "source_type"
            )
            material_type = record.get("material_type")
            if source_type != SOURCE_TYPE and material_type != SOURCE_TYPE:
                continue
            meta = record.get("metadata_json") or {}
            key = opportunity_key(
                str(meta.get("query") or record.get("title") or ""),
                str(meta.get("page") or record.get("url") or ""),
            )
            found[key] = record
        return found

    def import_opportunities(
        self,
        project_id: str,
        payload: Any,
        *,
        min_impressions: float = DEFAULT_MIN_IMPRESSIONS,
    ) -> Dict[str, Any]:
        if not project_id:
            raise ValueError("project_id is required")
        data = parse_inline_json(payload, field="payload")
        rows = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ValueError("GSC opportunities must be a list or an object with rows")
        if len(rows) > MAX_ROWS:
            raise ValueError(f"at most {MAX_ROWS} GSC rows per import")

        existing = self.existing_keys(project_id)
        imported: List[Dict[str, Any]] = []
        skipped_dupes = 0
        skipped_ineligible = 0
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            fields = _row_fields(raw)
            if fields["impressions"] < float(min_impressions):
                skipped_ineligible += 1
                continue
            kind = classify_opportunity(fields)
            if not kind:
                skipped_ineligible += 1
                continue
            key = opportunity_key(fields["query"], fields["page"])
            if key in existing:
                skipped_dupes += 1
                continue
            score = opportunity_score(
                impressions=fields["impressions"],
                clicks=fields["clicks"],
                ctr=fields["ctr"],
                position=fields["position"],
            )
            material_id = new_id("sm_")
            now = utc_now()
            record = {
                "material_id": material_id,
                "project_id": project_id,
                "material_type": SOURCE_TYPE,
                "source_type": SOURCE_TYPE,
                "title": fields["query"] or fields["page"] or "GSC opportunity",
                "url": fields["page"],
                "text_content": (
                    f"GSC {kind}: query={fields['query']!r} page={fields['page']!r} "
                    f"position={fields['position']} impressions={fields['impressions']} "
                    f"ctr={fields['ctr']}"
                ),
                "note": f"priority_score={score}",
                "source_attribution": "google_search_console",
                "tags": ["gsc", kind],
                "priority_score": score,
                "metadata_json": {
                    "source_type": SOURCE_TYPE,
                    "kind": kind,
                    "query": fields["query"],
                    "page": fields["page"],
                    "impressions": fields["impressions"],
                    "clicks": fields["clicks"],
                    "ctr": fields["ctr"],
                    "position": fields["position"],
                    "priority_score": score,
                    "normalized_key": key,
                },
                "created_at": now,
                "updated_at": now,
            }
            self.store.save_source_material_record(record)
            existing[key] = record
            imported.append(record)

        imported.sort(key=lambda item: float(item.get("priority_score") or 0), reverse=True)
        return {
            "success": True,
            "project_id": project_id,
            "imported": len(imported),
            "skipped_duplicates": skipped_dupes,
            "skipped_ineligible": skipped_ineligible,
            "items": imported,
        }

    def list_opportunities(self, project_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        items = []
        for record in self.store.list_source_material_records(project_id=project_id) or []:
            source_type = record.get("source_type") or (record.get("metadata_json") or {}).get(
                "source_type"
            )
            if source_type == SOURCE_TYPE or record.get("material_type") == SOURCE_TYPE:
                items.append(record)
        items.sort(key=lambda item: float(item.get("priority_score") or 0), reverse=True)
        return items[: max(1, min(int(limit), 200))]
