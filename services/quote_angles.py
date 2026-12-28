"""Per-project quote-angle rotation and cooldown tracking."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

DEFAULT_QUOTE_ANGLES = ("comparison", "data", "wit", "contrarian")
DEFAULT_ANGLE_COOLDOWN_HOURS = 24

QUOTE_CONTENT_TYPE = "quote"


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return _aware(value)
    try:
        return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def load_quote_angle_config(project_manager: Any, project_id: str) -> Dict[str, Any]:
    """Return configured angles and per-angle cooldown hours."""
    settings: Dict[str, Any] = {}
    if project_manager is not None and project_id:
        try:
            settings = project_manager.get_project_settings(project_id) or {}
        except Exception:
            settings = {}
    if not isinstance(settings, dict):
        settings = {}
    raw = settings.get("quote_angles") if isinstance(settings.get("quote_angles"), dict) else {}
    angles = raw.get("angles") or settings.get("quote_angle_list") or list(DEFAULT_QUOTE_ANGLES)
    cleaned = []
    for item in angles:
        tag = str(item).strip().lower()
        if tag and tag not in cleaned:
            cleaned.append(tag)
    if not cleaned:
        cleaned = list(DEFAULT_QUOTE_ANGLES)
    default_hours = raw.get("default_cooldown_hours", DEFAULT_ANGLE_COOLDOWN_HOURS)
    try:
        default_hours = float(default_hours)
    except (TypeError, ValueError):
        default_hours = float(DEFAULT_ANGLE_COOLDOWN_HOURS)
    cooldowns: Dict[str, float] = {}
    raw_cooldowns = raw.get("cooldowns") or raw.get("cooldown_hours") or {}
    if isinstance(raw_cooldowns, dict):
        for key, value in raw_cooldowns.items():
            try:
                cooldowns[str(key).strip().lower()] = float(value)
            except (TypeError, ValueError):
                continue
    return {
        "angles": cleaned,
        "default_cooldown_hours": default_hours,
        "cooldowns": cooldowns,
    }


def cooldown_hours_for(config: Dict[str, Any], angle: str) -> float:
    tag = (angle or "").strip().lower()
    cooldowns = config.get("cooldowns") or {}
    if tag in cooldowns:
        return float(cooldowns[tag])
    return float(config.get("default_cooldown_hours", DEFAULT_ANGLE_COOLDOWN_HOURS))


class QuoteAngleService:
    """Tracks quote-angle usage so the same angle is not repeated back-to-back."""

    def __init__(self, store: Any = None, project_manager: Any = None):
        self.store = store
        self.project_manager = project_manager

    def config(self, project_id: str) -> Dict[str, Any]:
        return load_quote_angle_config(self.project_manager, project_id)

    def last_used_at(self, project_id: str, angle: str) -> Optional[datetime]:
        if self.store is None or not project_id:
            return None
        tag = (angle or "").strip().lower()
        latest = None
        lister = getattr(self.store, "list_quote_angle_events", None)
        events = lister(project_id=project_id, angle=tag) if callable(lister) else []
        for event in events or []:
            stamp = _parse_iso(event.get("used_at") or event.get("created_at"))
            if stamp is None:
                continue
            if latest is None or stamp > latest:
                latest = stamp
        return latest

    def angle_on_cooldown(
        self,
        project_id: str,
        angle: str,
        *,
        now: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        tag = (angle or "").strip().lower()
        if not tag:
            return None
        config = self.config(project_id)
        hours = cooldown_hours_for(config, tag)
        if hours <= 0:
            return None
        last = self.last_used_at(project_id, tag)
        if last is None:
            return None
        now = _aware(now or datetime.now(timezone.utc))
        ready_at = last + timedelta(hours=hours)
        if now < ready_at:
            return {
                "angle": tag,
                "cooldown_hours": hours,
                "last_used_at": last.isoformat(),
                "ready_at": ready_at.isoformat(),
            }
        return None

    def next_available_angle(
        self,
        project_id: str,
        *,
        preferred: str = "",
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        config = self.config(project_id)
        angles: List[str] = list(config.get("angles") or DEFAULT_QUOTE_ANGLES)
        preferred_tag = (preferred or "").strip().lower()
        ordered = []
        if preferred_tag:
            ordered.append(preferred_tag)
        for angle in angles:
            if angle not in ordered:
                ordered.append(angle)
        blocked = []
        for angle in ordered:
            cooldown = self.angle_on_cooldown(project_id, angle, now=now)
            if cooldown is None:
                return {"angle": angle, "available": True, "blocked": blocked}
            blocked.append(cooldown)
        return {"angle": "", "available": False, "blocked": blocked}

    def record_use(
        self,
        project_id: str,
        angle: str,
        *,
        review_id: str = "",
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        tag = (angle or "").strip().lower()
        stamp = _aware(now or datetime.now(timezone.utc)).isoformat()
        event = {
            "project_id": project_id,
            "angle": tag,
            "review_id": review_id,
            "used_at": stamp,
        }
        saver = getattr(self.store, "save_quote_angle_event", None)
        if callable(saver):
            saver(event)
        return event


__all__ = [
    "DEFAULT_ANGLE_COOLDOWN_HOURS",
    "DEFAULT_QUOTE_ANGLES",
    "QUOTE_CONTENT_TYPE",
    "QuoteAngleService",
    "cooldown_hours_for",
    "load_quote_angle_config",
]
