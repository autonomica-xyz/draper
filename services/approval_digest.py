"""Approval digest: what's waiting for review, per project.

Builds a compact digest of pending replies and pending posts for one or
all projects, plus optional delivery to a Slack/Telegram webhook.

Webhook posting is OFF by default: nothing is sent unless
``DRAPER_DIGEST_WEBHOOK_URL`` is set in the environment.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

import requests

from services.gate_metrics import gate_pass_rate
from services.quote_service import is_quote
from services.reply_guardrails import ReplyGuardrailsService
from services.reply_handoff import HANDOFF_READY, ReplyHandoffService, handoff_card

_PENDING_STATUSES = ("pending_review", "needs_work")


class ApprovalDigestService:
    """Builds (and optionally posts) the pending-content digest."""

    def __init__(
        self,
        project_manager=None,
        store=None,
        feedback_manager=None,
    ):
        self.project_manager = project_manager
        self.store = (
            store
            or getattr(feedback_manager, "store", None)
            or getattr(project_manager, "store", None)
        )
        self.feedback_manager = feedback_manager
        self.guardrails = ReplyGuardrailsService(
            feedback_manager=feedback_manager,
            project_manager=project_manager,
            store=self.store,
        )
        self.handoff = ReplyHandoffService(
            store=self.store,
            project_manager=project_manager,
            feedback_manager=feedback_manager,
        )

    # -- Building ------------------------------------------------------------

    def build_digest(self, project_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Return pending replies and posts per project.

        ``project_ids`` restricts the digest (project isolation); when None,
        every project with pending content is included.
        """
        if self.store is None:
            return {"projects": [], "totals": {"replies": 0, "posts": 0}}

        self.handoff.expire_stale()
        wanted = set(project_ids) if project_ids else None
        per_project: Dict[str, Dict[str, Any]] = {}

        for record in self.store.list_review_records() or []:
            project_id = record.get("project_id") or (record.get("post_data") or {}).get(
                "project_id"
            )
            if not project_id:
                continue
            if wanted is not None and project_id not in wanted:
                continue
            status = record.get("status", "pending_review")
            scheduling_error = bool(str(record.get("scheduling_error") or "").strip())
            cap_blocked = bool(record.get("cap_blocked"))
            priority = str(
                record.get("priority")
                or (record.get("post_data") or {}).get("priority")
                or ""
            ).lower()
            is_launch_waiting = priority == "launch" and status in {
                "pending_review",
                "approved",
                "needs_work",
            }
            is_pending = (
                status in _PENDING_STATUSES
                or (status == "approved" and scheduling_error)
                or cap_blocked
                or is_launch_waiting
            )
            if not is_pending:
                continue

            bucket = per_project.setdefault(
                project_id,
                {
                    "project_id": project_id,
                    "replies": [],
                    "posts": [],
                    "launch_blocked": [],
                    "handoff": [],
                    "quotes": [],
                    "gate": {},
                    "counts": {"replies": 0, "posts": 0},
                },
            )
            item = self._digest_item(record)
            if cap_blocked or (priority == "launch" and scheduling_error):
                bucket["launch_blocked"].append(item)
            if self.guardrails.is_reply_record(record):
                bucket["replies"].append(item)
                bucket["counts"]["replies"] += 1
            else:
                bucket["posts"].append(item)
                bucket["counts"]["posts"] += 1
                if is_quote(record):
                    bucket["quotes"].append(item)

        projects = []
        for project_id in sorted(per_project):
            bucket = per_project[project_id]
            bucket["replies"].sort(key=lambda i: i["created_at"] or "", reverse=True)
            bucket["posts"].sort(key=lambda i: i["created_at"] or "", reverse=True)
            bucket["name"] = self._project_name(project_id)
            bucket["gate"] = gate_pass_rate(self.store, project_id)
            projects.append(bucket)

        for handoff in self.handoff.list_queue(status=HANDOFF_READY, expire=False).get("items") or []:
            project_id = handoff.get("project_id")
            if not project_id:
                continue
            if wanted is not None and project_id not in wanted:
                continue
            bucket = per_project.setdefault(
                project_id,
                {
                    "project_id": project_id,
                    "replies": [],
                    "posts": [],
                    "launch_blocked": [],
                    "handoff": [],
                    "quotes": [],
                    "gate": gate_pass_rate(self.store, project_id),
                    "counts": {"replies": 0, "posts": 0},
                    "name": self._project_name(project_id),
                },
            )
            bucket.setdefault("handoff", []).append(handoff_card(handoff) if "why" not in handoff else handoff)
            bucket["handoff_count"] = len(bucket.get("handoff") or [])
            if bucket not in projects:
                projects.append(bucket)

        projects.sort(key=lambda p: p.get("project_id") or "")
        return {
            "projects": projects,
            "totals": {
                "replies": sum(p["counts"]["replies"] for p in projects),
                "posts": sum(p["counts"]["posts"] for p in projects),
                "launch_blocked": sum(len(p.get("launch_blocked") or []) for p in projects),
                "handoff": sum(len(p.get("handoff") or []) for p in projects),
                "quotes": sum(len(p.get("quotes") or []) for p in projects),
            },
        }

    @staticmethod
    def _digest_item(record: Dict[str, Any]) -> Dict[str, Any]:
        post_data = record.get("post_data") or {}
        content = post_data.get("content", "")
        item = {
            "review_id": record.get("review_id"),
            "status": record.get("status"),
            "platform": post_data.get("platform", ""),
            "content_preview": content[:160],
            "created_at": record.get("created_at", ""),
        }
        if post_data.get("reply_to_url"):
            item["reply_to_url"] = post_data["reply_to_url"]
        if post_data.get("reply_target_author"):
            item["reply_target_author"] = post_data["reply_target_author"]
        if post_data.get("quote_post_url"):
            item["quote_post_url"] = post_data["quote_post_url"]
        if post_data.get("quote_angle"):
            item["quote_angle"] = post_data["quote_angle"]
        if post_data.get("content_type"):
            item["content_type"] = post_data["content_type"]
        if record.get("scheduling_error"):
            item["scheduling_error"] = record["scheduling_error"]
        priority = record.get("priority") or post_data.get("priority")
        if priority:
            item["priority"] = priority
        if record.get("cap_blocked"):
            item["cap_blocked"] = record["cap_blocked"]
        return item

    def _project_name(self, project_id: str) -> str:
        if self.project_manager is None:
            return project_id
        try:
            project = self.project_manager.get_project(project_id)
        except Exception:
            return project_id
        return getattr(project, "name", project_id) or project_id

    # -- Formatting ----------------------------------------------------------

    @staticmethod
    def format_text(digest: Dict[str, Any]) -> str:
        """Render the digest as plain text (CLI stdout / webhook body)."""
        totals = digest.get("totals", {})
        lines = [
            "Draper approval digest",
            f"Pending: {totals.get('replies', 0)} replies, {totals.get('posts', 0)} posts",
        ]
        for project in digest.get("projects", []):
            counts = project.get("counts", {})
            lines.append("")
            lines.append(f"## {project.get('name') or project['project_id']}")
            if counts.get("replies"):
                lines.append(f"Replies ({counts['replies']}):")
                for item in project.get("replies", []):
                    lines.append(
                        f"  - [{item.get('status')}] to @{item.get('reply_target_author', '?')}"
                        f" {item.get('reply_to_url', '')}: {item.get('content_preview', '')}"
                    )
            if counts.get("posts"):
                lines.append(f"Posts ({counts['posts']}):")
                for item in project.get("posts", []):
                    lines.append(
                        f"  - [{item.get('status')}] {item.get('platform')}: "
                        f"{item.get('content_preview', '')}"
                    )
            if project.get("handoff"):
                lines.append(f"Handoff ({len(project.get('handoff') or [])}):")
                for card in project.get("handoff") or []:
                    lines.append(
                        f"  - @{card.get('target_author', '?')} {card.get('target_url', '')} "
                        f"best_before={card.get('best_before', '')}: {card.get('why', '')}"
                    )
            gate = project.get("gate") or {}
            if gate.get("total"):
                lines.append(
                    f"Gate pass rate: {gate.get('pass_rate')} "
                    f"({gate.get('passed')}/{gate.get('total')})"
                )
            if not counts.get("replies") and not counts.get("posts") and not project.get("handoff"):
                lines.append("Nothing pending.")
        return "\n".join(lines)

    # -- Webhook delivery ----------------------------------------------------

    def post_to_webhook(
        self,
        digest: Optional[Dict[str, Any]] = None,
        *,
        webhook_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST the digest to a Slack/Telegram webhook.

        OFF unless ``DRAPER_DIGEST_WEBHOOK_URL`` (or an explicit
        ``webhook_url`` argument) is provided.
        """
        url = (webhook_url or os.environ.get("DRAPER_DIGEST_WEBHOOK_URL") or "").strip()
        if not url:
            return {"posted": False, "reason": "webhook not configured"}

        digest = digest or self.build_digest()
        payload: Dict[str, Any] = {"text": self.format_text(digest)}
        if "api.telegram.org" in url:
            chat_id = os.environ.get("DRAPER_DIGEST_TELEGRAM_CHAT_ID", "")
            if chat_id:
                payload["chat_id"] = chat_id

        try:
            response = requests.post(
                url,
                json=payload,
                timeout=15,
            )
            ok = 200 <= response.status_code < 300
            return {
                "posted": ok,
                "status_code": response.status_code,
                **({} if ok else {"error": response.text[:200]}),
            }
        except Exception as exc:
            return {"posted": False, "error": str(exc)}

    def build_and_post(
        self, project_ids: Optional[List[str]] = None, *, webhook_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """Convenience: build the digest, optionally post it, return both."""
        digest = self.build_digest(project_ids=project_ids)
        posted = self.post_to_webhook(digest, webhook_url=webhook_url)
        return {"digest": digest, "webhook": posted, "text": self.format_text(digest)}


def dump_digest(digest: Dict[str, Any]) -> str:
    return json.dumps(digest, indent=2)


__all__ = ["ApprovalDigestService", "dump_digest"]
