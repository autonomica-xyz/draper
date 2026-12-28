"""Per-project platform constraints with backward-compatible defaults."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

DEFAULT_PLATFORM_CONSTRAINTS: Dict[str, bool] = {
    # Existing projects keep publishing long X posts until they opt into
    # the free-tier 280-weighted-character hard fail.
    "x_premium": True,
    "allow_links_in_first_post": True,
    "allow_mentions_in_quotes": True,
}

CONSTRAINT_KEYS = tuple(DEFAULT_PLATFORM_CONSTRAINTS)


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def normalize_platform_constraints(raw: Optional[Mapping[str, Any]]) -> Dict[str, bool]:
    data = raw if isinstance(raw, Mapping) else {}
    return {
        key: _as_bool(data.get(key), DEFAULT_PLATFORM_CONSTRAINTS[key])
        for key in CONSTRAINT_KEYS
    }


def load_platform_constraints(store: Any, project_id: str) -> Dict[str, bool]:
    """Load constraints from project settings KV, then the project record."""
    settings: Dict[str, Any] = {}
    if store is not None and project_id:
        try:
            settings = store.get_project_value(project_id, "settings", {}) or {}
        except Exception:
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        if "platform_constraints" not in settings:
            try:
                record = store.get_project_record(project_id) or {}
                rec_settings = record.get("settings") or {}
                if isinstance(rec_settings, dict):
                    settings = rec_settings
            except Exception:
                pass
    raw = settings.get("platform_constraints") if isinstance(settings, dict) else None
    return normalize_platform_constraints(raw if isinstance(raw, Mapping) else None)


def save_platform_constraints(store: Any, project_id: str, updates: Mapping[str, Any]) -> Dict[str, bool]:
    current_settings: Dict[str, Any] = {}
    try:
        current_settings = store.get_project_value(project_id, "settings", {}) or {}
    except Exception:
        current_settings = {}
    if not isinstance(current_settings, dict):
        current_settings = {}
    merged = dict(current_settings.get("platform_constraints") or {})
    merged.update(dict(updates or {}))
    normalized = normalize_platform_constraints(merged)
    current_settings["platform_constraints"] = normalized
    store.set_project_value(project_id, "settings", current_settings)
    return normalized
