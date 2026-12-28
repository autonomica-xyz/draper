"""Funnel-to-revenue attribution: Plausible, GSC, and conversion events.

Plausible fetches use an SSRF-safe, injectable HTTP client. Imports accept
inline JSON only — never server filesystem paths. Bot-filtered human-floor
heuristics separate qualified visits from direct-bounce inflation.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode, urljoin, urlparse

from data.sqlite_store import new_id, utc_now
from services.url_verifier import hostname_is_ssrf_safe, validate_http_url

HttpGet = Callable[[str, Dict[str, str], float], Any]

DEFAULT_PLAUSIBLE_BASE = "https://plausible.io"
MAX_IMPORT_ROWS = 500
ENGAGED_DURATION_SECONDS = 10.0
DIRECT_SOURCES = frozenset({"", "direct", "(direct)", "direct / none", "(none)"})


def reject_filesystem_payload(value: Any, *, field: str = "payload") -> None:
    """Refuse strings that look like server filesystem paths."""
    if not isinstance(value, str):
        return
    text = value.strip()
    if not text:
        return
    looks_like_path = (
        text.startswith("/")
        or text.startswith("~")
        or text.startswith(".\\")
        or text.startswith("..")
        or (len(text) > 2 and text[1] == ":" and text[2] in {"\\", "/"})
    )
    has_inline_shape = ("\n" in text) or ("," in text) or text[:1] in {"{", "["}
    if looks_like_path and not has_inline_shape:
        raise ValueError(f"{field} must be inline JSON or CSV text, not a filesystem path")
    if (
        not has_inline_shape
        and text.lower().endswith((".json", ".csv", ".txt"))
        and ("/" in text or "\\" in text)
    ):
        raise ValueError(f"{field} must be inline JSON or CSV text, not a filesystem path")


def parse_inline_json(payload: Any, *, field: str = "payload") -> Any:
    reject_filesystem_payload(payload, field=field)
    if isinstance(payload, (dict, list)):
        return payload
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            raise ValueError(f"{field} is empty")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} must be valid JSON") from exc
    raise ValueError(f"{field} must be inline JSON")


def _numeric(value: Any) -> float:
    if value is None or value is False:
        return 0.0
    if isinstance(value, dict) and "value" in value:
        return _numeric(value.get("value"))
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _host_of(url: str) -> str:
    return (urlparse(url).hostname or "").strip().lower()


def load_plausible_server_config(
    project_manager: Any = None,
    project_id: str = "",
) -> Dict[str, str]:
    """Resolve Plausible credentials from server env / per-project config only."""
    settings: Dict[str, Any] = {}
    if project_manager is not None and project_id:
        try:
            settings = project_manager.get_project_settings(project_id) or {}
        except Exception:
            settings = {}
    plausible = settings.get("plausible") if isinstance(settings, dict) else {}
    if not isinstance(plausible, dict):
        plausible = {}
    secrets: Dict[str, Any] = {}
    if project_manager is not None and project_id and hasattr(project_manager, "get_project_secrets"):
        try:
            secrets = project_manager.get_project_secrets(project_id) or {}
        except Exception:
            secrets = {}
    secret_plausible = secrets.get("plausible") if isinstance(secrets, dict) else {}
    if not isinstance(secret_plausible, dict):
        secret_plausible = {}
    api_key = (
        str(secret_plausible.get("api_key") or "").strip()
        or os.environ.get("PLAUSIBLE_API_KEY", "").strip()
    )
    site_id = (
        str(plausible.get("site_id") or secret_plausible.get("site_id") or "").strip()
        or os.environ.get("PLAUSIBLE_SITE_ID", "").strip()
    )
    base_url = (
        str(plausible.get("api_base") or "").strip()
        or os.environ.get("PLAUSIBLE_API_BASE", "").strip()
        or DEFAULT_PLAUSIBLE_BASE
    )
    return {"api_key": api_key, "site_id": site_id, "base_url": base_url}


class SsrfSafeHttpClient:
    """GET JSON with manual redirect following and SSRF re-validation."""

    def __init__(
        self,
        getter: Optional[HttpGet] = None,
        timeout: float = 8.0,
        resolver: Optional[Callable[[str], tuple[bool, str]]] = None,
        max_redirects: int = 5,
    ):
        self.getter = getter or self._default_get
        self.timeout = timeout
        self.resolver = resolver or hostname_is_ssrf_safe
        self.max_redirects = max_redirects

    @staticmethod
    def _default_get(url: str, headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
        import httpx

        with httpx.Client(follow_redirects=False, timeout=timeout) as client:
            response = client.get(url, headers=headers)
            location = response.headers.get("location")
            body: Any
            try:
                body = response.json()
            except Exception:
                body = {"raw": response.text[:2000]}
            return {
                "status_code": int(response.status_code),
                "location": location,
                "json": body,
            }

    def get_json(self, url: str, headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        current = (url or "").strip()
        hops = 0
        headers = dict(headers or {})
        origin_host = _host_of(current)
        while True:
            safe, reason = validate_http_url(current, self.resolver)
            if not safe:
                raise ValueError(f"ssrf_blocked:{reason or 'blocked'}")
            result = self.getter(current, headers, self.timeout)
            if not isinstance(result, dict):
                raise ValueError("http client must return a dict")
            status = int(result.get("status_code") or 0)
            location = result.get("location")
            if status in {301, 302, 303, 307, 308} and location:
                hops += 1
                if hops > self.max_redirects:
                    raise ValueError("too_many_redirects")
                next_url = urljoin(current, str(location))
                if _host_of(next_url) != origin_host:
                    headers = {
                        key: value
                        for key, value in headers.items()
                        if key.lower() != "authorization"
                    }
                    origin_host = _host_of(next_url)
                current = next_url
                continue
            if status < 200 or status >= 300:
                raise ValueError(f"http_{status}")
            payload = result.get("json")
            return payload if isinstance(payload, dict) else {"results": payload}


def human_floor_from_plausible(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Separate qualified human visits from direct-bounce bot inflation."""
    sources = snapshot.get("sources") or snapshot.get("results") or []
    if isinstance(sources, dict):
        sources = sources.get("results") or sources.get("sources") or []
    pages = snapshot.get("pages") or []
    totals = snapshot.get("totals") or snapshot.get("results") or {}
    if isinstance(totals, list):
        totals = {}

    raw_visitors = _numeric(
        snapshot.get("visitors")
        or (totals.get("visitors") if isinstance(totals, dict) else 0)
        or snapshot.get("pageviews")
    )
    raw_pageviews = _numeric(
        snapshot.get("pageviews")
        or (totals.get("pageviews") if isinstance(totals, dict) else 0)
        or raw_visitors
    )

    qualified_visits = 0.0
    direct_bounce_visits = 0.0
    engaged_sessions = 0.0
    non_direct_visits = 0.0

    rows = sources if isinstance(sources, list) else []
    if not rows and isinstance(pages, list):
        rows = pages

    for row in rows:
        if not isinstance(row, dict):
            continue
        visitors = _numeric(row.get("visitors") or row.get("visits") or row.get("pageviews"))
        bounce = _numeric(row.get("bounce_rate"))
        duration = _numeric(row.get("visit_duration") or row.get("avg_duration"))
        source = str(
            row.get("source") or row.get("referrer") or row.get("name") or row.get("utm_source") or ""
        ).strip().lower()
        is_direct = source in DIRECT_SOURCES
        engaged = duration >= ENGAGED_DURATION_SECONDS or (bounce > 0 and bounce < 70)
        if not is_direct:
            non_direct_visits += visitors
            qualified_visits += visitors
        elif engaged:
            engaged_sessions += visitors
            qualified_visits += visitors
        else:
            direct_bounce_visits += visitors

    if not rows:
        bounce = _numeric(snapshot.get("bounce_rate") or (totals.get("bounce_rate") if isinstance(totals, dict) else 0))
        duration = _numeric(
            snapshot.get("visit_duration")
            or (totals.get("visit_duration") if isinstance(totals, dict) else 0)
        )
        if duration >= ENGAGED_DURATION_SECONDS or (bounce > 0 and bounce < 70):
            qualified_visits = raw_visitors
            engaged_sessions = raw_visitors
        else:
            direct_bounce_visits = raw_visitors

    human_floor = max(0.0, qualified_visits)
    return {
        "raw_visitors": raw_visitors,
        "raw_pageviews": raw_pageviews,
        "qualified_visits": qualified_visits,
        "non_direct_visits": non_direct_visits,
        "engaged_sessions": engaged_sessions,
        "direct_bounce_visits": direct_bounce_visits,
        "human_floor_visits": human_floor,
        "bot_inflation": max(0.0, raw_visitors - human_floor),
    }


class PlausibleClient:
    """Plausible Stats API client with SSRF-safe HTTP."""

    def __init__(
        self,
        api_key: str = "",
        site_id: str = "",
        base_url: str = "",
        http_client: Optional[SsrfSafeHttpClient] = None,
        project_manager: Any = None,
        project_id: str = "",
    ):
        resolved = load_plausible_server_config(project_manager, project_id)
        # Explicit constructor args are for tests / internal callers only.
        # Dashboard and MCP routes must not pass caller-supplied secrets or hosts.
        self.api_key = api_key or resolved["api_key"]
        self.site_id = site_id or resolved["site_id"]
        self.base_url = (base_url or resolved["base_url"] or DEFAULT_PLAUSIBLE_BASE).rstrip("/")
        self.http = http_client or SsrfSafeHttpClient()

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def fetch_snapshot(self, period: str = "7d") -> Dict[str, Any]:
        if not self.site_id:
            raise ValueError("PLAUSIBLE_SITE_ID is required")
        parsed = urlparse(self.base_url)
        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError("unsupported Plausible base URL")
        query = urlencode(
            {
                "site_id": self.site_id,
                "period": period,
                "metrics": "visitors,pageviews,bounce_rate,visit_duration",
            }
        )
        aggregate = self.http.get_json(
            f"{self.base_url}/api/v1/stats/aggregate?{query}",
            self._headers(),
        )
        source_query = urlencode(
            {
                "site_id": self.site_id,
                "period": period,
                "property": "visit:source",
                "metrics": "visitors,pageviews,bounce_rate,visit_duration",
            }
        )
        sources = self.http.get_json(
            f"{self.base_url}/api/v1/stats/breakdown?{source_query}",
            self._headers(),
        )
        page_query = urlencode(
            {
                "site_id": self.site_id,
                "period": period,
                "property": "event:page",
                "metrics": "visitors,pageviews,bounce_rate,visit_duration",
            }
        )
        pages = self.http.get_json(
            f"{self.base_url}/api/v1/stats/breakdown?{page_query}",
            self._headers(),
        )
        results = aggregate.get("results") if isinstance(aggregate, dict) else {}
        snapshot = {
            "site_id": self.site_id,
            "period": period,
            "totals": results if isinstance(results, dict) else {},
            "sources": (sources.get("results") if isinstance(sources, dict) else sources) or [],
            "pages": (pages.get("results") if isinstance(pages, dict) else pages) or [],
            "visitors": _numeric((results or {}).get("visitors") if isinstance(results, dict) else 0),
            "pageviews": _numeric((results or {}).get("pageviews") if isinstance(results, dict) else 0),
            "bounce_rate": _numeric((results or {}).get("bounce_rate") if isinstance(results, dict) else 0),
            "visit_duration": _numeric(
                (results or {}).get("visit_duration") if isinstance(results, dict) else 0
            ),
        }
        snapshot["human_floor"] = human_floor_from_plausible(snapshot)
        return snapshot


class FunnelAttributionStore:
    """Per-project funnel metric persistence on SQLite."""

    def __init__(self, store: Any):
        self.store = store

    def save_snapshot(
        self,
        project_id: str,
        source: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        record = {
            "metric_id": new_id("fm_"),
            "project_id": project_id,
            "source": source,
            "payload": payload,
            "collected_at": utc_now(),
        }
        self.store.save_funnel_metric(record)
        return record

    def list_snapshots(
        self,
        project_id: str,
        source: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return self.store.list_funnel_metrics(project_id=project_id, source=source, limit=limit)

    def latest(self, project_id: str, source: str) -> Optional[Dict[str, Any]]:
        rows = self.list_snapshots(project_id, source=source, limit=1)
        return rows[0] if rows else None

    def import_plausible(self, project_id: str, payload: Any) -> Dict[str, Any]:
        data = parse_inline_json(payload, field="payload")
        if not isinstance(data, dict):
            raise ValueError("Plausible payload must be a JSON object")
        snapshot = dict(data)
        snapshot["human_floor"] = human_floor_from_plausible(snapshot)
        saved = self.save_snapshot(project_id, "plausible", snapshot)
        return {"success": True, "project_id": project_id, "snapshot": saved}

    def sync_plausible(
        self,
        project_id: str,
        *,
        client: Optional[PlausibleClient] = None,
        period: str = "7d",
    ) -> Dict[str, Any]:
        plausible = client or PlausibleClient()
        snapshot = plausible.fetch_snapshot(period=period)
        saved = self.save_snapshot(project_id, "plausible", snapshot)
        return {"success": True, "project_id": project_id, "snapshot": saved}

    def import_gsc_metrics(self, project_id: str, payload: Any) -> Dict[str, Any]:
        data = parse_inline_json(payload, field="payload")
        rows = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ValueError("GSC metrics must be a list or an object with rows")
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValueError(f"at most {MAX_IMPORT_ROWS} GSC rows per import")
        normalized = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            keys = row.get("keys") if isinstance(row.get("keys"), list) else []
            normalized.append(
                {
                    "query": str(row.get("query") or (keys[0] if keys else "") or ""),
                    "page": str(row.get("page") or (keys[1] if len(keys) > 1 else "") or ""),
                    "clicks": _numeric(row.get("clicks")),
                    "impressions": _numeric(row.get("impressions")),
                    "ctr": _numeric(row.get("ctr")),
                    "position": _numeric(row.get("position")),
                    "review_id": row.get("review_id") or "",
                    "pillar": row.get("pillar") or "",
                }
            )
        saved = self.save_snapshot(
            project_id,
            "gsc",
            {"rows": normalized, "imported_at": datetime.now(timezone.utc).isoformat()},
        )
        return {
            "success": True,
            "project_id": project_id,
            "imported": len(normalized),
            "snapshot": saved,
        }

    def import_conversions(self, project_id: str, payload: Any) -> Dict[str, Any]:
        data = parse_inline_json(payload, field="payload")
        rows = data.get("events") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ValueError("conversion payload must be a list or an object with events")
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValueError(f"at most {MAX_IMPORT_ROWS} conversion events per import")
        normalized = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            normalized.append(
                {
                    "event": str(row.get("event") or row.get("name") or "conversion"),
                    "path": str(row.get("path") or row.get("page") or ""),
                    "review_id": str(row.get("review_id") or row.get("utm_content") or ""),
                    "pillar": str(row.get("pillar") or row.get("utm_campaign") or ""),
                    "hook_type": str(row.get("hook_type") or ""),
                    "utm_campaign": str(row.get("utm_campaign") or row.get("pillar") or ""),
                    "utm_content": str(row.get("utm_content") or row.get("review_id") or ""),
                    "count": _numeric(row.get("count") or row.get("conversions") or 1),
                    "revenue": _numeric(row.get("revenue")),
                    "occurred_at": str(row.get("occurred_at") or row.get("date") or utc_now()),
                }
            )
        saved = self.save_snapshot(project_id, "conversion", {"events": normalized})
        return {
            "success": True,
            "project_id": project_id,
            "imported": len(normalized),
            "snapshot": saved,
        }

    def funnel_summary(self, project_id: str) -> Dict[str, Any]:
        plausible = self.latest(project_id, "plausible")
        gsc = self.latest(project_id, "gsc")
        conversions = self.latest(project_id, "conversion")
        linkedin = self.latest(project_id, "linkedin")
        human_floor = {}
        if plausible:
            human_floor = (plausible.get("payload") or {}).get("human_floor") or {}
        events = ((conversions or {}).get("payload") or {}).get("events") or []
        by_pillar: Dict[str, Dict[str, float]] = {}
        by_review: Dict[str, Dict[str, float]] = {}
        revenue = 0.0
        signups = 0.0
        pricing_visits = 0.0
        paid = 0.0
        for event in events:
            pillar = str(event.get("pillar") or event.get("utm_campaign") or "unknown")
            review_id = str(event.get("review_id") or event.get("utm_content") or "")
            count = _numeric(event.get("count"))
            rev = _numeric(event.get("revenue"))
            revenue += rev
            name = str(event.get("event") or "").lower()
            path = str(event.get("path") or "")
            if "pricing" in name or path.rstrip("/").endswith("/pricing"):
                pricing_visits += count
            if "signup" in name:
                signups += count
            if "paid" in name or "purchase" in name or rev > 0:
                paid += count
            bucket = by_pillar.setdefault(
                pillar, {"events": 0.0, "revenue": 0.0, "qualified_visits": 0.0}
            )
            bucket["events"] += count
            bucket["revenue"] += rev
            if any(token in name for token in ("visit", "pricing", "landing", "pageview", "page")):
                bucket["qualified_visits"] += count
            if review_id:
                review_bucket = by_review.setdefault(
                    review_id,
                    {
                        "events": 0.0,
                        "revenue": 0.0,
                        "qualified_visits": 0.0,
                        "pillar": pillar,
                        "hook_type": str(event.get("hook_type") or ""),
                    },
                )
                review_bucket["events"] += count
                review_bucket["revenue"] += rev
                if any(token in name for token in ("visit", "pricing", "landing", "pageview", "page")):
                    review_bucket["qualified_visits"] += count
        pages = ((plausible or {}).get("payload") or {}).get("pages") or []
        if isinstance(pages, list):
            for page in pages:
                if not isinstance(page, dict):
                    continue
                page_url = str(page.get("page") or page.get("name") or "")
                campaign = str(
                    page.get("utm_campaign") or page.get("campaign") or page.get("pillar") or ""
                )
                if not campaign and "utm_campaign=" in page_url:
                    campaign = page_url.split("utm_campaign=", 1)[1].split("&", 1)[0]
                if not campaign:
                    continue
                visits = _numeric(page.get("visitors") or page.get("pageviews") or page.get("visits"))
                bucket = by_pillar.setdefault(
                    campaign, {"events": 0.0, "revenue": 0.0, "qualified_visits": 0.0}
                )
                bucket["qualified_visits"] += visits
        return {
            "project_id": project_id,
            "human_floor": human_floor,
            "gsc_rows": len(((gsc or {}).get("payload") or {}).get("rows") or []),
            "linkedin": (linkedin or {}).get("payload") or {},
            "conversions": {
                "pricing_visits": pricing_visits,
                "signups": signups,
                "paid": paid,
                "revenue": revenue,
                "by_pillar": by_pillar,
                "by_review": by_review,
            },
            "has_funnel_data": bool(plausible or conversions or gsc),
        }
