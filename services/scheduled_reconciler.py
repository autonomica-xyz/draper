"""Reconcile reviews stuck in ``scheduled`` with provider truth.

Some historical records sit in ``scheduled`` even though nothing was ever
sent to a provider (or the provider draft no longer exists). Any later
workflow action on them fails with ``INVALID_TRANSITION`` because the
scheduled state is a dead end unless PUBLISH is explicitly driven.

This admin "unstick" path:

* finds reviews stuck in ``scheduled``,
* reconciles each one against the Typefully draft state (by ``draft_id``
  on the project's social sets),
* plans one of: mark ``published`` (provider shows it published), leave
  ``scheduled`` (provider draft exists), or reset to ``pending_review``
  (no provider draft -- the item never reached a provider),
* runs dry by default; ``dry_run=False`` applies the planned actions.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from services.reply_metrics import social_set_ids_for_project

STUCK_STATUS = "scheduled"


class ScheduledReviewReconciler:
    def __init__(
        self,
        feedback_manager=None,
        project_manager=None,
        store=None,
        provider=None,
        review_workflow=None,
        postiz_provider=None,
    ):
        self.feedback_manager = feedback_manager
        self.project_manager = project_manager
        self.review_workflow = review_workflow
        self.store = (
            store
            or getattr(feedback_manager, "store", None)
            or getattr(project_manager, "store", None)
        )
        self._provider = provider
        self._postiz_provider = postiz_provider

    # -- Provider access -----------------------------------------------------

    def _provider_for(self, project_id: str):
        if self._provider is not None:
            return self._provider
        from integrations.typefully_provider import TypefullyProvider

        api_key = None
        try:
            from services.secrets import ProjectSecretService

            if self.project_manager is not None:
                api_key = ProjectSecretService(self.project_manager).get_api_key(
                    project_id, "typefully"
                )
        except Exception:
            api_key = None
        self._provider = TypefullyProvider(api_key=api_key)
        return self._provider

    def _provider_draft(self, project_id: str, draft_id: str) -> Optional[Dict[str, Any]]:
        """Fetch the draft from any of the project's social sets, or None."""
        provider = self._provider_for(project_id)
        if not provider.is_configured():
            return _PROVIDER_UNAVAILABLE
        set_ids = social_set_ids_for_project(self.project_manager, project_id)
        if not set_ids:
            # No project mapping: fall back to every connected social set
            # (admin tooling -- a lookup, never a write).
            for account in provider.get_accounts() or []:
                raw = str(account.account_id)
                if raw.startswith("typefully_"):
                    parts = raw.split("_")
                    if len(parts) >= 2 and parts[1].isdigit():
                        set_ids.append(int(parts[1]))
        for set_id in set_ids:
            draft = provider.get_draft(set_id, draft_id)
            if draft is not None:
                return draft
        return None

    # -- Reconciliation ------------------------------------------------------

    def list_stuck(self, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if self.store is None:
            return []
        records = self.store.list_review_records(project_id=project_id, status=STUCK_STATUS) or []
        return sorted(records, key=lambda r: r.get("created_at") or "")

    def reconcile(
        self,
        project_id: Optional[str] = None,
        *,
        dry_run: bool = True,
        drafts_by_project: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Plan (and optionally apply) recovery for stuck scheduled reviews.

        ``drafts_by_project`` lets tests inject ``{project_id: {draft_id:
        draft}}`` so no HTTP happens.
        """
        result: Dict[str, Any] = {
            "dry_run": bool(dry_run),
            "checked": 0,
            "actions": [],
            "applied": 0,
            "errors": [],
        }
        for record in self.list_stuck(project_id):
            result["checked"] += 1
            review_id = record.get("review_id") or ""
            pid = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
            draft_id = str(record.get("draft_id") or "")

            if str(record.get("published_via") or "").lower() == "postiz":
                # Postiz truth source: post state from GET /posts.
                if not draft_id:
                    action = "leave_scheduled"
                    reason = "postiz record without a post id; cannot verify"
                else:
                    state, detail = self._postiz_state(
                        pid, draft_id, (record.get("post_data") or {}).get("project_id"), result
                    )
                    if state is _PROVIDER_UNAVAILABLE:
                        action = "leave_scheduled"
                        reason = "postiz unavailable; cannot verify"
                    elif state == "PUBLISHED":
                        action = "mark_published"
                        reason = "postiz post is published"
                    elif state == "ERROR":
                        action = "reset_to_pending_review"
                        reason = f"postiz reported ERROR: {detail}"
                    elif state is None:
                        action = "leave_scheduled"
                        reason = "postiz post not found in the recent-posts window"
                    else:
                        action = "leave_scheduled"
                        reason = f"postiz post state: {state}"
            elif not draft_id:
                action = "reset_to_pending_review"
                reason = "no draft_id: never reached a provider"
            else:
                draft = self._lookup_draft(pid, draft_id, drafts_by_project or {}, result)
                if draft is _PROVIDER_UNAVAILABLE:
                    action = "leave_scheduled"
                    reason = "provider unavailable; cannot verify"
                elif draft is None:
                    action = "reset_to_pending_review"
                    reason = f"draft {draft_id} not found at the provider"
                elif str(draft.get("status") or "").lower() == "published":
                    action = "mark_published"
                    reason = "provider draft is published"
                else:
                    action = "leave_scheduled"
                    reason = f"provider draft status: {draft.get('status')}"

            entry = {
                "review_id": review_id,
                "project_id": pid,
                "draft_id": draft_id or None,
                "action": action,
                "reason": reason,
            }
            result["actions"].append(entry)

            if dry_run:
                continue
            try:
                self._apply(record, entry)
                entry["applied"] = True
                result["applied"] += 1
            except Exception as exc:
                entry["applied"] = False
                entry["error"] = str(exc)
                result["errors"].append(f"{review_id}: {exc}")

        return result

    def _postiz_state(
        self,
        project_id: Optional[str],
        post_id: str,
        record_project_id: Optional[str],
        result: Dict[str, Any],
    ):
        """Fetch one Postiz post's state; returns (state, detail) where state
        is 'QUEUE'|'PUBLISHED'|'ERROR'|'DRAFT'|None or the unavailable
        sentinel. Inject ``postiz_provider`` to bypass HTTP in tests."""
        if self._postiz_provider is not None:
            try:
                post = self._postiz_provider.fetch_post(post_id)
            except Exception as exc:
                result["errors"].append(f"postiz lookup failed for {post_id}: {exc}")
                return _PROVIDER_UNAVAILABLE, ""
            if post is None:
                return None, ""
            return str(post.get("state") or "").upper(), str(post.get("error") or "")
        if not project_id:
            return _PROVIDER_UNAVAILABLE, ""
        try:
            from services.postiz_service import PostizService

            service = PostizService(
                self.project_manager,
                store=self.store,
                feedback_manager=self.feedback_manager,
            )
            provider = service.provider_for(project_id)
            post = provider.fetch_post(post_id)
        except Exception as exc:
            result["errors"].append(f"postiz lookup failed for {post_id}: {exc}")
            return _PROVIDER_UNAVAILABLE, ""
        if post is None:
            return None, ""
        return str(post.get("state") or "").upper(), str(post.get("error") or "")

    def _lookup_draft(
        self,
        project_id: Optional[str],
        draft_id: str,
        drafts_by_project: Dict[str, Dict[str, Dict[str, Any]]],
        result: Dict[str, Any],
    ):
        if project_id and project_id in drafts_by_project:
            return drafts_by_project[project_id].get(draft_id)
        if not project_id:
            return _PROVIDER_UNAVAILABLE
        try:
            return self._provider_draft(project_id, draft_id)
        except Exception as exc:
            result["errors"].append(f"draft lookup failed for {draft_id}: {exc}")
            return _PROVIDER_UNAVAILABLE

    def _apply(self, record: Dict[str, Any], entry: Dict[str, Any]) -> None:
        action = entry["action"]
        review_id = record.get("review_id") or ""
        now = datetime.now(timezone.utc).isoformat()

        if action == "leave_scheduled":
            return

        if action == "mark_published":
            record["status"] = "published"
            record["published_at"] = record.get("published_at") or now
            record.pop("scheduling_error", None)
            self._append_history(
                record,
                "scheduled",
                "published",
                f"Reconciler: {entry.get('reason', '')}",
            )
            self._save(review_id, record)
            return

        if action == "reset_to_pending_review":
            record["status"] = "pending_review"
            if str(record.get("published_via") or "").lower() == "postiz" and "ERROR" in str(
                entry.get("reason", "")
            ):
                # Keep the provider error text Pipeline-visible.
                record["postiz_error"] = entry.get("reason", "")[:500]
                record["scheduling_error"] = entry.get("reason", "")[:300]
            else:
                record.pop("scheduling_error", None)
            self._append_history(
                record,
                "scheduled",
                "pending_review",
                f"Reconciler unstick: {entry.get('reason', '')}",
            )
            self._save(review_id, record)
            return

        raise ValueError(f"unknown action: {action}")

    def _append_history(
        self, record: Dict[str, Any], from_status: str, to_status: str, feedback: str
    ) -> None:
        history = record.get("feedback_history") or []
        history.append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "from_status": from_status,
                "to_status": to_status,
                "feedback": feedback,
                "learning_tags": [],
                "auto_fix_applied": False,
            }
        )
        record["feedback_history"] = history

    def _save(self, review_id: str, record: Dict[str, Any]) -> None:
        # The store's public save is the legitimate writer here (this is
        # admin tooling reconciling records that the review workflow can no
        # longer transition); FeedbackManager's private save method stays
        # reserved for ReviewWorkflowService.
        if self.store is not None:
            self.store.save_review_record(record)
        else:
            raise RuntimeError("no store configured")


# Sentinel: provider unreachable (no API key / network) -- do not guess.
class _ProviderUnavailable:
    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "PROVIDER_UNAVAILABLE"


_PROVIDER_UNAVAILABLE = _ProviderUnavailable()


__all__ = ["ScheduledReviewReconciler", "STUCK_STATUS"]
