"""Reply workflow orchestration shared by MCP tools, CLI, and dashboard.

A reply is a review record whose ``post_data`` carries:

* ``content_type = "reply"``
* ``reply_to_url`` -- the target post URL (Typefully v2 reply setting)
* ``reply_to_post_id`` -- optional target post id
* ``reply_target_author`` -- target author handle (per-author pacing)
* ``platform`` -- publishing platform (twitter/x today)

Because replies are ordinary review records, the existing
approve/decline/needs-work/auto-fix workflow works on them unchanged;
this service only adds reply-specific creation, listing, and guarded
scheduling on top of ``ReviewWorkflowService`` transitions.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from data.review_models import ReviewAction
from services.reply_guardrails import (
    REPLY_CONTENT_TYPE,
    ReplyGuardrailsError,
    ReplyGuardrailsService,
)
from services.reply_handoff import (
    REPLY_MODE_HANDOFF,
    ReplyHandoffService,
    is_reply_publish_blocked,
    load_reply_mode,
)
from services.review_workflow_service import ReviewTransitionError


def is_reply(record: Dict[str, Any]) -> bool:
    return ReplyGuardrailsService.is_reply_record(record)


def reply_summary(record: Dict[str, Any]) -> Dict[str, Any]:
    post_data = record.get("post_data") or {}
    return {
        "review_id": record.get("review_id"),
        "status": record.get("status"),
        "platform": post_data.get("platform", ""),
        "content": post_data.get("content", ""),
        "reply_to_url": post_data.get("reply_to_url", ""),
        "reply_to_post_id": post_data.get("reply_to_post_id", ""),
        "reply_target_author": post_data.get("reply_target_author", ""),
        "scheduled_at": record.get("scheduled_at"),
        "draft_id": record.get("draft_id"),
        "draft_url": record.get("draft_url"),
        "scheduling_error": record.get("scheduling_error"),
        "reply_metrics": record.get("reply_metrics"),
        "created_at": record.get("created_at"),
    }


class ReplyService:
    def __init__(
        self,
        feedback_manager,
        review_workflow=None,
        project_manager=None,
        store=None,
        guardrails: Optional[ReplyGuardrailsService] = None,
        publishing_service=None,
        handoff: Optional[ReplyHandoffService] = None,
    ):
        self.feedback_manager = feedback_manager
        self.review_workflow = review_workflow
        self.project_manager = project_manager
        self.store = (
            store
            or getattr(feedback_manager, "store", None)
            or getattr(project_manager, "store", None)
        )
        self.guardrails = guardrails or ReplyGuardrailsService(
            feedback_manager=feedback_manager,
            project_manager=project_manager,
            store=self.store,
        )
        self.publishing_service = publishing_service or getattr(
            review_workflow, "publishing_service", None
        )
        self.handoff = handoff or ReplyHandoffService(
            store=self.store,
            project_manager=project_manager,
            feedback_manager=feedback_manager,
            publishing_service=self.publishing_service,
        )

    # -- Create --------------------------------------------------------------

    def create_reply(
        self,
        project_id: str,
        content: str,
        reply_to_url: str,
        *,
        reply_to_post_id: str = "",
        reply_target_author: str = "",
        platform: str = "twitter",
        channel: str = "MCP",
        target_created_at: str = "",
        target_reply_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Create a pending reply draft after content guardrail checks.

        Pacing is NOT checked here (it depends on the schedule time);
        it is enforced by :meth:`schedule_reply`.
        """
        if not project_id:
            return {"success": False, "error": "project_id is required"}
        if not (reply_to_url or "").strip():
            return {"success": False, "error": "reply_to_url is required"}

        violations = self.guardrails.validate_reply(
            project_id, content, reply_target_author, check_pacing=False
        )
        if violations:
            return {
                "success": False,
                "error": "Reply violates guardrails",
                "violations": [v.to_dict() for v in violations],
            }

        stored_target = None
        finder = getattr(self.store, "find_reply_target_by_url", None)
        if callable(finder):
            stored_target = finder(project_id, reply_to_url.strip())
        created_at = (target_created_at or "").strip()
        reply_count = target_reply_count
        if stored_target:
            created_at = created_at or str(
                stored_target.get("created_at_target")
                or stored_target.get("target_created_at")
                or stored_target.get("created_at")
                or ""
            )
            if reply_count is None and stored_target.get("reply_count") is not None:
                reply_count = stored_target.get("reply_count")
            if not reply_target_author:
                reply_target_author = str(stored_target.get("author_handle") or "")
            if not reply_to_post_id:
                reply_to_post_id = str(stored_target.get("target_post_id") or "")

        post_data = {
            "project_id": project_id,
            "platform": platform or "twitter",
            "content_type": REPLY_CONTENT_TYPE,
            "content": content,
            "reply_to_url": reply_to_url.strip(),
            "reply_to_post_id": (reply_to_post_id or "").strip(),
            "reply_target_author": (reply_target_author or "").strip().lstrip("@"),
            "kind": "reply",
        }
        if created_at:
            post_data["target_created_at"] = created_at
        if reply_count is not None:
            post_data["target_reply_count"] = reply_count
        record = self.feedback_manager.add_for_review(post_data, channel=channel)
        return {
            "success": True,
            "review_id": record.get("review_id"),
            "status": record.get("status"),
            "reply": reply_summary(record),
        }

    # -- List ----------------------------------------------------------------

    def list_replies(
        self,
        project_id: str,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        records = self.guardrails.list_replies(
            project_id, status=status, limit=max(1, min(int(limit or 20), 200))
        )
        return {"count": len(records), "items": [reply_summary(r) for r in records]}

    # -- Schedule ------------------------------------------------------------

    def schedule_reply(
        self,
        review_id: str,
        *,
        scheduled_date: Optional[str] = None,
        feedback: str = "",
        now: Optional[datetime] = None,
        apply_jitter: bool = True,
    ) -> Dict[str, Any]:
        """Approve + schedule a reply through the review workflow.

        Enforces pacing guardrails (daily cap, min spacing, per-author cap)
        at the resolved schedule time. When ``scheduled_date`` is omitted,
        the time is computed by the guardrails service (min spacing honored,
        plus random jitter).
        """
        if self.review_workflow is None:
            return {"success": False, "error": "review workflow is not configured"}

        record = self.feedback_manager._load_review_record(review_id)
        if not record:
            return {"success": False, "error": f"Reply not found: {review_id}"}
        if not is_reply(record):
            return {"success": False, "error": f"{review_id} is not a reply"}

        project_id = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
        post_data = record.get("post_data") or {}
        author = post_data.get("reply_target_author", "")
        now = now or datetime.now(timezone.utc)

        if scheduled_date:
            try:
                when = datetime.fromisoformat(scheduled_date.replace("Z", "+00:00"))
            except ValueError:
                return {"success": False, "error": f"Invalid scheduled_date: {scheduled_date}"}
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        else:
            when = self.guardrails.compute_schedule_time(project_id, now=now)

        violations = self.guardrails.validate_reply(
            project_id,
            post_data.get("content", ""),
            author,
            check_pacing=True,
            scheduled_at=when,
            now=now,
            exclude_review_id=review_id,
        )
        _PACING_CODES = {
            "daily_cap_exceeded",
            "min_spacing_violation",
            "author_cap_exceeded",
            "author_week_cap_exceeded",
        }
        content_violations = [v for v in violations if v.code not in _PACING_CODES]
        if content_violations:
            return {
                "success": False,
                "error": "Reply violates guardrails",
                "violations": [v.to_dict() for v in content_violations],
            }
        pacing_violations = [v for v in violations if v.code in _PACING_CODES]
        if pacing_violations:
            return {
                "success": False,
                "error": "Reply pacing guardrails violated",
                "violations": [v.to_dict() for v in pacing_violations],
                "suggested_time": self.guardrails.compute_schedule_time(
                    project_id, now=now
                ).isoformat(),
            }

        scheduled_iso = when.astimezone(timezone.utc).isoformat()
        reply_mode = load_reply_mode(self.project_manager, project_id)
        try:
            if record.get("status") == "pending_review":
                self.review_workflow.transition(review_id, ReviewAction.APPROVE, feedback=feedback)
            record = self.feedback_manager._load_review_record(review_id) or record
            if reply_mode == REPLY_MODE_HANDOFF:
                return self.handoff.route_to_handoff(
                    record,
                    why="Project reply_mode is handoff; X blocks API reply scheduling",
                    now=now,
                )
            scheduled = self.review_workflow.transition(
                review_id,
                ReviewAction.SCHEDULE,
                feedback=feedback or "Reply approved and scheduled",
                scheduled_date=scheduled_iso,
            )
        except ReviewTransitionError as exc:
            if is_reply_publish_blocked(exc.message, getattr(exc, "code", None)):
                record = self.feedback_manager._load_review_record(review_id) or record
                return self.handoff.route_to_handoff(
                    record,
                    why="Typefully blocked reply scheduling (x_policy_reply_publish_blocked)",
                    now=now,
                )
            return {"success": False, "error": exc.message, "code": exc.code}
        except ReplyGuardrailsError as exc:
            return {"success": False, "error": str(exc)}

        raw = scheduled.raw
        if raw.get("status") == "scheduled":
            return {
                "success": True,
                "review_id": review_id,
                "status": raw.get("status"),
                "scheduled_at": raw.get("scheduled_at"),
                "provider": raw.get("published_via"),
                "draft_id": raw.get("draft_id"),
                "draft_url": raw.get("draft_url"),
            }
        if raw.get("handoff_status") or raw.get("status") != "scheduled":
            # Workflow fell back to handoff after a policy block.
            handoff = self.handoff.find_by_review_id(review_id)
            if handoff:
                return {
                    "success": True,
                    "handoff": True,
                    "scheduled": False,
                    "review_id": review_id,
                    "status": raw.get("status"),
                    "card": handoff,
                }
        return {
            "success": True,
            "review_id": review_id,
            "status": raw.get("status"),
            "scheduled_at": raw.get("scheduled_at"),
            "provider": raw.get("published_via"),
            "draft_id": raw.get("draft_id"),
            "draft_url": raw.get("draft_url"),
        }


__all__ = ["ReplyService", "is_reply", "reply_summary"]
