"""Human-handoff queue for replies that cannot be scheduled via Typefully.

Typefully v2 returns 403 when asked to publish or schedule an X reply
(``x_policy_reply_publish_blocked`` / "publishing or scheduling replies via
the API is blocked"). Draft creation without ``publish_at`` is still
allowed. This service:

* resolves per-project ``reply_mode`` (``handoff`` vs ``schedule``)
* detects the Typefully policy error
* saves an unscheduled draft and enqueues a 1-click handoff card
* expires stale cards so humans never see dead threads
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

REPLY_MODE_HANDOFF = "handoff"
REPLY_MODE_SCHEDULE = "schedule"
DEFAULT_REPLY_MODE = REPLY_MODE_SCHEDULE

HANDOFF_READY = "ready"
HANDOFF_HANDED_OFF = "handed_off"
HANDOFF_POSTED = "posted"
HANDOFF_EXPIRED = "expired"
HANDOFF_STATUSES = frozenset(
    {HANDOFF_READY, HANDOFF_HANDED_OFF, HANDOFF_POSTED, HANDOFF_EXPIRED}
)

DEFAULT_HOT_TTL_HOURS = 3.0
DEFAULT_MAX_TTL_HOURS = 48.0
HOT_THREAD_AGE_HOURS = 3.0

POLICY_MARKERS = (
    "x_policy_reply_publish_blocked",
    "publishing or scheduling replies via the api is blocked",
    "you can create reply drafts, but publishing or scheduling replies",
)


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


def is_reply_publish_blocked(error: Any = None, error_code: Any = None) -> bool:
    """True when Typefully refused to schedule/publish a reply."""
    code = str(getattr(error_code, "value", error_code) or "").lower()
    if code in {"reply_publish_blocked", "x_policy_reply_publish_blocked"}:
        return True
    blob = str(error or "").lower()
    return any(marker in blob for marker in POLICY_MARKERS)


def load_reply_mode(project_manager: Any, project_id: str) -> str:
    settings: Dict[str, Any] = {}
    if project_manager is not None and project_id:
        try:
            settings = project_manager.get_project_settings(project_id) or {}
        except Exception:
            settings = {}
    if not isinstance(settings, dict):
        settings = {}
    raw = str(settings.get("reply_mode") or DEFAULT_REPLY_MODE).strip().lower()
    if raw in {REPLY_MODE_HANDOFF, REPLY_MODE_SCHEDULE}:
        return raw
    return DEFAULT_REPLY_MODE


def load_handoff_ttl_config(project_manager: Any, project_id: str) -> Dict[str, float]:
    settings: Dict[str, Any] = {}
    if project_manager is not None and project_id:
        try:
            settings = project_manager.get_project_settings(project_id) or {}
        except Exception:
            settings = {}
    raw = settings.get("reply_handoff") if isinstance(settings, dict) else {}
    if not isinstance(raw, dict):
        raw = {}
    hot = raw.get("hot_ttl_hours", DEFAULT_HOT_TTL_HOURS)
    max_ttl = raw.get("max_ttl_hours", DEFAULT_MAX_TTL_HOURS)
    try:
        hot = float(hot)
    except (TypeError, ValueError):
        hot = DEFAULT_HOT_TTL_HOURS
    try:
        max_ttl = float(max_ttl)
    except (TypeError, ValueError):
        max_ttl = DEFAULT_MAX_TTL_HOURS
    max_ttl = min(max(max_ttl, 0.1), DEFAULT_MAX_TTL_HOURS)
    hot = min(max(hot, 0.1), max_ttl)
    return {"hot_ttl_hours": hot, "max_ttl_hours": max_ttl}


def compute_best_before(
    *,
    now: datetime,
    target_created_at: Any = None,
    hot_ttl_hours: float = DEFAULT_HOT_TTL_HOURS,
    max_ttl_hours: float = DEFAULT_MAX_TTL_HOURS,
) -> datetime:
    """Hot threads expire after ``hot_ttl_hours``; everything else caps at 48h."""
    now = _aware(now)
    created = _parse_iso(target_created_at)
    ttl = max_ttl_hours
    if created is not None:
        age_hours = max(0.0, (now - created).total_seconds() / 3600.0)
        if age_hours <= HOT_THREAD_AGE_HOURS:
            ttl = hot_ttl_hours
    ttl = min(ttl, max_ttl_hours)
    return now + timedelta(hours=ttl)


def handoff_card(record: Dict[str, Any]) -> Dict[str, Any]:
    """Structured 1-click card for digest / MCP listing."""
    return {
        "handoff_id": record.get("handoff_id"),
        "review_id": record.get("review_id"),
        "project_id": record.get("project_id"),
        "status": record.get("status"),
        "target_url": record.get("target_url") or "",
        "target_author": record.get("target_author") or "",
        "target_age_hours": record.get("target_age_hours"),
        "reply_count": record.get("reply_count"),
        "why": record.get("why") or "",
        "reply_text": record.get("reply_text") or "",
        "best_before": record.get("best_before"),
        "draft_id": record.get("draft_id"),
        "draft_url": record.get("draft_url"),
        "created_at": record.get("created_at"),
    }


class ReplyHandoffService:
    def __init__(
        self,
        store: Any = None,
        project_manager: Any = None,
        feedback_manager: Any = None,
        publishing_service: Any = None,
    ):
        self.store = store or getattr(feedback_manager, "store", None)
        self.project_manager = project_manager
        self.feedback_manager = feedback_manager
        self.publishing_service = publishing_service

    def reply_mode(self, project_id: str) -> str:
        return load_reply_mode(self.project_manager, project_id)

    def expire_stale(
        self,
        project_id: Optional[str] = None,
        *,
        now: Optional[datetime] = None,
    ) -> int:
        now = _aware(now or datetime.now(timezone.utc))
        expired = 0
        for record in self._list(project_id=project_id, status=HANDOFF_READY):
            best_before = _parse_iso(record.get("best_before"))
            if best_before is None or now < best_before:
                continue
            record["status"] = HANDOFF_EXPIRED
            record["expired_at"] = now.isoformat()
            self._save(record)
            expired += 1
            self._archive_review(record)
        return expired

    def enqueue_from_review(
        self,
        record: Dict[str, Any],
        *,
        draft_id: str = "",
        draft_url: str = "",
        why: str = "",
        now: Optional[datetime] = None,
        target_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = _aware(now or datetime.now(timezone.utc))
        post = record.get("post_data") or {}
        project_id = record.get("project_id") or post.get("project_id") or ""
        ttl = load_handoff_ttl_config(self.project_manager, project_id)
        meta = dict(target_meta or {})
        stored_target = self._lookup_reply_target(project_id, post.get("reply_to_url") or "")
        if stored_target:
            meta.setdefault(
                "created_at",
                stored_target.get("created_at_target")
                or stored_target.get("target_created_at")
                or stored_target.get("created_at"),
            )
            if meta.get("reply_count") is None:
                meta["reply_count"] = stored_target.get("reply_count")
            meta.setdefault("author_handle", stored_target.get("author_handle"))
        target_created = (
            meta.get("created_at")
            or post.get("target_created_at")
            or record.get("target_created_at")
        )
        created_dt = _parse_iso(target_created)
        age_hours = None
        if created_dt is not None:
            age_hours = round(max(0.0, (now - created_dt).total_seconds() / 3600.0), 2)
        reply_count = meta.get("reply_count")
        if reply_count is None:
            reply_count = post.get("target_reply_count")
        best_before = compute_best_before(
            now=now,
            target_created_at=target_created,
            hot_ttl_hours=ttl["hot_ttl_hours"],
            max_ttl_hours=ttl["max_ttl_hours"],
        )
        author = (
            meta.get("author_handle")
            or post.get("reply_target_author")
            or ""
        )
        rationale = why or post.get("handoff_why") or self._default_why(post, age_hours)
        handoff = {
            "project_id": project_id,
            "review_id": record.get("review_id"),
            "status": HANDOFF_READY,
            "target_url": post.get("reply_to_url") or "",
            "target_author": str(author).lstrip("@"),
            "target_age_hours": age_hours,
            "reply_count": reply_count,
            "why": rationale,
            "reply_text": post.get("content") or "",
            "best_before": best_before.isoformat(),
            "draft_id": draft_id or record.get("draft_id") or "",
            "draft_url": draft_url or record.get("draft_url") or "",
            "created_at": now.isoformat(),
        }
        existing = self.find_by_review_id(str(record.get("review_id") or ""))
        if existing:
            handoff["handoff_id"] = existing.get("handoff_id")
            handoff["created_at"] = existing.get("created_at") or handoff["created_at"]
        self._save(handoff)
        return handoff

    def create_unscheduled_draft(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Create a Typefully reply draft with no publish_at. Never marks scheduled."""
        if self.publishing_service is None:
            return {"success": False, "error": "publishing service is not configured"}
        try:
            attempt = self.publishing_service.publish_record(
                record,
                scheduled_at=None,
                schedule_next_slot=False,
                as_draft=True,
            )
        except Exception as exc:
            return {"success": False, "error": str(exc)}
        result = attempt.result
        if not result.success:
            return {
                "success": False,
                "error": result.error,
                "error_code": getattr(result.error_code, "value", result.error_code),
            }
        return {
            "success": True,
            "draft_id": result.draft_id,
            "draft_url": result.url,
            "scheduled": False,
        }

    def route_to_handoff(
        self,
        record: Dict[str, Any],
        *,
        why: str = "",
        now: Optional[datetime] = None,
        create_draft: bool = True,
    ) -> Dict[str, Any]:
        """Save an unscheduled draft (when possible) and enqueue a handoff card."""
        draft_id = str(record.get("draft_id") or "")
        draft_url = str(record.get("draft_url") or "")
        draft_error = None
        if create_draft and not draft_id:
            drafted = self.create_unscheduled_draft(record)
            if drafted.get("success"):
                draft_id = str(drafted.get("draft_id") or "")
                draft_url = str(drafted.get("draft_url") or "")
            else:
                draft_error = drafted.get("error")
        if draft_id:
            record["draft_id"] = draft_id
        if draft_url:
            record["draft_url"] = draft_url
        # Never mark scheduled: keep approved (or pending) so humans can act.
        if record.get("status") == "scheduled":
            record["status"] = "approved"
        record.pop("scheduled_at", None)
        record["handoff_status"] = HANDOFF_READY
        record["reply_mode"] = REPLY_MODE_HANDOFF
        if self.store is not None:
            self.store.save_review_record(record)
        elif self.feedback_manager is not None:
            loaded = self.feedback_manager._load_review_record(record.get("review_id"))
            if loaded is not None:
                loaded.update(record)
                self.store = getattr(self.feedback_manager, "store", None)
                if self.store is not None:
                    self.store.save_review_record(loaded)
        handoff = self.enqueue_from_review(
            record, draft_id=draft_id, draft_url=draft_url, why=why, now=now
        )
        payload = {
            "success": True,
            "handoff": True,
            "scheduled": False,
            "status": record.get("status"),
            "review_id": record.get("review_id"),
            "card": handoff_card(handoff),
        }
        if draft_error:
            payload["draft_error"] = draft_error
        return payload

    def list_queue(
        self,
        project_id: Optional[str] = None,
        *,
        status: Optional[str] = HANDOFF_READY,
        now: Optional[datetime] = None,
        expire: bool = True,
    ) -> Dict[str, Any]:
        if expire:
            self.expire_stale(project_id, now=now)
        items = self._list(project_id=project_id, status=status)
        items.sort(key=lambda r: r.get("best_before") or r.get("created_at") or "")
        return {"count": len(items), "items": [handoff_card(item) for item in items]}

    def mark(
        self,
        handoff_id: str,
        status: str,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        wanted = (status or "").strip().lower()
        if wanted not in {HANDOFF_HANDED_OFF, HANDOFF_POSTED, HANDOFF_EXPIRED}:
            return {
                "success": False,
                "error": "status must be handed_off, posted, or expired",
            }
        record = self.get(handoff_id)
        if not record:
            return {"success": False, "error": f"Handoff not found: {handoff_id}"}
        now = _aware(now or datetime.now(timezone.utc))
        record["status"] = wanted
        record[f"{wanted}_at"] = now.isoformat()
        self._save(record)
        if wanted == HANDOFF_EXPIRED:
            self._archive_review(record)
        return {"success": True, "card": handoff_card(record)}

    def find_by_review_id(self, review_id: str) -> Optional[Dict[str, Any]]:
        if not review_id:
            return None
        for record in self._list():
            if record.get("review_id") == review_id:
                return record
        return None

    def get(self, handoff_id: str) -> Optional[Dict[str, Any]]:
        getter = getattr(self.store, "get_handoff_record", None)
        if callable(getter):
            return getter(handoff_id)
        return None

    def _list(
        self,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        lister = getattr(self.store, "list_handoff_records", None)
        if not callable(lister):
            return []
        return list(lister(project_id=project_id, status=status) or [])

    def _save(self, record: Dict[str, Any]) -> None:
        saver = getattr(self.store, "save_handoff_record", None)
        if callable(saver):
            saver(record)

    def _lookup_reply_target(self, project_id: str, target_url: str) -> Optional[Dict[str, Any]]:
        if not project_id or not target_url or self.store is None:
            return None
        finder = getattr(self.store, "find_reply_target_by_url", None)
        if not callable(finder):
            return None
        try:
            return finder(project_id, target_url)
        except Exception:
            return None

    def _archive_review(self, handoff: Dict[str, Any]) -> None:
        review_id = handoff.get("review_id")
        if not review_id or self.feedback_manager is None:
            return
        record = self.feedback_manager._load_review_record(review_id)
        if not record:
            return
        if record.get("status") in {"published", "declined"}:
            return
        record["handoff_status"] = HANDOFF_EXPIRED
        record["status"] = "declined"
        record["feedback"] = "Handoff expired: target thread is past its best-before TTL"
        store = self.store or getattr(self.feedback_manager, "store", None)
        if store is not None:
            store.save_review_record(record)

    @staticmethod
    def _default_why(post: Dict[str, Any], age_hours: Optional[float]) -> str:
        author = str(post.get("reply_target_author") or "target").lstrip("@")
        if age_hours is not None:
            return f"Reply to @{author} while the thread is still active ({age_hours:.1f}h old)"
        return f"Reply to @{author} needs a human publish click (X blocks API reply scheduling)"


__all__ = [
    "DEFAULT_HOT_TTL_HOURS",
    "DEFAULT_MAX_TTL_HOURS",
    "DEFAULT_REPLY_MODE",
    "HANDOFF_EXPIRED",
    "HANDOFF_HANDED_OFF",
    "HANDOFF_POSTED",
    "HANDOFF_READY",
    "POLICY_MARKERS",
    "REPLY_MODE_HANDOFF",
    "REPLY_MODE_SCHEDULE",
    "ReplyHandoffService",
    "compute_best_before",
    "handoff_card",
    "is_reply_publish_blocked",
    "load_handoff_ttl_config",
    "load_reply_mode",
]
