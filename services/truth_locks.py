"""Per-project truth locks: approved facts, banned claims, redaction terms."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

DEFAULT_TRUTH_LOCKS: Dict[str, Any] = {
    "approved_facts": [],
    "pricing": [],
    "banned_claims": [],
    "redaction_terms": [],
    "unattributed_numbers": "warn",
    "url_verify": True,
    "url_timeout_seconds": 3.0,
}


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def normalize_truth_locks(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    data = dict(DEFAULT_TRUTH_LOCKS)
    if isinstance(raw, Mapping):
        data.update({k: raw[k] for k in raw})
    severity = str(data.get("unattributed_numbers") or "warn").strip().lower()
    if severity not in {"warn", "block"}:
        severity = "warn"
    timeout = data.get("url_timeout_seconds", 3.0)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = 3.0
    url_verify = data.get("url_verify", True)
    if not isinstance(url_verify, bool):
        url_verify = str(url_verify).strip().lower() not in {"0", "false", "no", "off"}
    return {
        "approved_facts": _as_list(data.get("approved_facts")),
        "pricing": _as_list(data.get("pricing")),
        "banned_claims": [str(item) for item in _as_list(data.get("banned_claims")) if str(item).strip()],
        "redaction_terms": [
            str(item) for item in _as_list(data.get("redaction_terms")) if str(item).strip()
        ],
        "unattributed_numbers": severity,
        "url_verify": bool(url_verify),
        "url_timeout_seconds": max(0.5, min(timeout, 15.0)),
    }


class TruthLockStore:
    """SQLite-backed truth-lock registry with YAML/JSON import."""

    def __init__(self, store: Any):
        self.store = store

    def get(self, project_id: str) -> Dict[str, Any]:
        raw = None
        getter = getattr(self.store, "get_truth_locks", None)
        if callable(getter):
            raw = getter(project_id)
        if not raw:
            try:
                raw = self.store.get_project_value(project_id, "truth_locks", {})
            except Exception:
                raw = {}
        return normalize_truth_locks(raw if isinstance(raw, Mapping) else {})

    def save(self, project_id: str, locks: Mapping[str, Any]) -> Dict[str, Any]:
        normalized = normalize_truth_locks(locks)
        saver = getattr(self.store, "save_truth_locks", None)
        if callable(saver):
            saver(project_id, normalized)
        self.store.set_project_value(project_id, "truth_locks", normalized)
        return normalized

    def update(self, project_id: str, updates: Mapping[str, Any]) -> Dict[str, Any]:
        current = self.get(project_id)
        merged = dict(current)
        merged.update(dict(updates or {}))
        return self.save(project_id, merged)

    def import_payload(self, project_id: str, payload: Any) -> Dict[str, Any]:
        if isinstance(payload, (str, Path)):
            payload = load_locks_file(payload)
        if not isinstance(payload, Mapping):
            raise ValueError("Truth-lock import payload must be a JSON/YAML object")
        return self.save(project_id, payload)


def load_locks_file(path: Any) -> Dict[str, Any]:
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise ValueError("PyYAML is required to import YAML truth locks") from exc
        loaded = yaml.safe_load(text) or {}
    else:
        loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError("Truth-lock file must contain a JSON/YAML object")
    return loaded
