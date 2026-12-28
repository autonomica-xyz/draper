"""Per-project generation/publish gate pass-rate tracking."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional


def record_gate_event(
    store: Any,
    *,
    project_id: str,
    passed: bool,
    rejection_tags: Optional[List[str]] = None,
    review_id: str = "",
    source: str = "generation",
    detail: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    event = {
        "project_id": project_id,
        "passed": bool(passed),
        "rejection_tags": list(rejection_tags or []),
        "review_id": review_id,
        "source": source,
        "detail": detail or {},
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    saver = getattr(store, "save_gate_event", None)
    if callable(saver):
        saver(event)
    return event


def gate_pass_rate(
    store: Any,
    project_id: str,
    *,
    window_days: int = 30,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    lister = getattr(store, "list_gate_events", None)
    events = list(lister(project_id=project_id) or []) if callable(lister) else []
    recent = []
    for event in events:
        stamp = event.get("created_at")
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            when = now
        if when >= cutoff:
            recent.append(event)
    total = len(recent)
    passed = sum(1 for event in recent if event.get("passed"))
    tags: Counter = Counter()
    for event in recent:
        if event.get("passed"):
            continue
        for tag in event.get("rejection_tags") or []:
            tags[str(tag)] += 1
    rate = (passed / total) if total else None
    return {
        "project_id": project_id,
        "window_days": window_days,
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate": None if rate is None else round(rate, 4),
        "top_rejection_tags": [
            {"tag": tag, "count": count} for tag, count in tags.most_common(8)
        ],
    }


__all__ = ["gate_pass_rate", "record_gate_event"]
