"""Daily post queue caps with launch-priority bypass."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

DAILY_CAP_EXCEEDED = "daily_queue_cap_exceeded"


def record_priority(record: Dict[str, Any]) -> str:
    post = record.get("post_data") or {}
    return str(record.get("priority") or post.get("priority") or "").strip().lower()


def is_launch_priority(record: Dict[str, Any]) -> bool:
    return record_priority(record) == "launch"


def _as_positive_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def posts_per_day_for_project(store: Any, project_id: str) -> int:
    """Return the opt-in daily queue cap, or 0 when the project has not opted in.

    Default ``posting_strategy.posts_per_day`` is a planning hint, not a hard
    cap. Enforcement requires ``daily_queue_cap`` > 0 or ``queue_cap_enabled``.
    """
    settings: Dict[str, Any] = {}
    if store is not None and project_id:
        try:
            settings = store.get_project_value(project_id, "settings", {}) or {}
        except Exception:
            settings = {}
    if not isinstance(settings, dict):
        return 0
    explicit = _as_positive_int(settings.get("daily_queue_cap"))
    if explicit > 0:
        return explicit
    if not _truthy(settings.get("queue_cap_enabled")):
        return 0
    strategy = settings.get("posting_strategy")
    if isinstance(strategy, dict):
        return _as_positive_int(strategy.get("posts_per_day"))
    return _as_positive_int(settings.get("posts_per_day"))


def count_queued_today(store: Any, project_id: str, now: Optional[datetime] = None) -> int:
    if store is None or not project_id:
        return 0
    now = now or datetime.now(timezone.utc)
    day = now.date()
    count = 0
    try:
        records = store.list_review_records(project_id=project_id) or []
    except Exception:
        return 0
    for record in records:
        if record.get("status") not in {"scheduled", "published"}:
            continue
        stamp = record.get("scheduled_at") or record.get("published_at") or record.get("created_at")
        if not stamp:
            continue
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.date() == day:
            count += 1
    return count


def check_daily_queue_cap(
    store: Any,
    record: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Return a violation dict when the daily cap blocks this record.

    Launch-priority items bypass the cap.
    """
    if is_launch_priority(record):
        return None
    project_id = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
    cap = posts_per_day_for_project(store, str(project_id or ""))
    if cap <= 0:
        return None
    used = count_queued_today(store, str(project_id or ""), now=now)
    if used >= cap:
        return {
            "code": DAILY_CAP_EXCEEDED,
            "reason": f"Daily queue cap reached ({used}/{cap})",
            "used": used,
            "cap": cap,
        }
    return None
