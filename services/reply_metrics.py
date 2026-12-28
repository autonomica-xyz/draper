"""Per-reply analytics sync + top-performer feedback loop.

Typefully exposes per-draft stats (impressions, likes, retweets,
comments) for published drafts. This service:

1. syncs those stats onto each scheduled/published reply review record
   (``record["reply_metrics"]``),
2. marks replies as ``published`` when the provider shows them published,
3. feeds top-performing replies (engagement >= the configurable
   ``top_performer_threshold``) back into the Idea Lab as source
   material / content ideas so future generation can lean into what
   worked.

Everything is per project: social sets, replies, thresholds, and source
materials are all scoped by ``project_id`` (project isolation).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def social_set_ids_for_project(project_manager, project_id: str) -> List[int]:
    """Collect the Typefully social set ids configured for one project.

    Sources, in order: enabled ``social_profiles`` account ids shaped
    ``typefully_{set}_{platform}``, then the legacy per-project config
    fields ``twitter_social_set_id`` / ``linkedin_social_set_id``.
    """
    ids: List[int] = []
    try:
        settings = project_manager.get_project_settings(project_id) or {}
    except Exception:
        settings = {}
    for profile in settings.get("social_profiles") or []:
        if not profile.get("enabled"):
            continue
        raw = str(profile.get("account_id", ""))
        if raw.startswith("typefully_"):
            parts = raw.split("_")
            if len(parts) >= 2 and parts[1].isdigit():
                value = int(parts[1])
                if value not in ids:
                    ids.append(value)
    project = getattr(project_manager, "get_project", lambda _pid: None)(project_id)
    config = getattr(project, "config", None) or {}
    if isinstance(config, dict):
        legacy_values = [
            config.get(field) for field in ("twitter_social_set_id", "linkedin_social_set_id")
        ]
    else:
        legacy_values = [
            getattr(config, field, None)
            for field in ("twitter_social_set_id", "linkedin_social_set_id")
        ]
    # ProjectService's canonical Project drops the legacy config dict; the
    # store record keeps it, so fall back to the raw record when present.
    store = getattr(project_manager, "store", None)
    if not any(str(v or "").strip().isdigit() for v in legacy_values) and store is not None:
        try:
            record = store.get_project_record(project_id) or {}
        except Exception:
            record = {}
        record_config = record.get("config") or {}
        if isinstance(record_config, dict):
            legacy_values.extend(
                [
                    record_config.get(field)
                    for field in ("twitter_social_set_id", "linkedin_social_set_id")
                ]
            )
    for value in legacy_values:
        if value is not None and str(value).strip().isdigit():
            num = int(str(value).strip())
            if num not in ids:
                ids.append(num)
    return ids


class ReplyMetricsService:
    """Syncs provider stats onto reply records and mines top performers."""

    def __init__(
        self,
        feedback_manager=None,
        project_manager=None,
        store=None,
        idea_lab=None,
        provider=None,
        guardrails=None,
    ):
        self.feedback_manager = feedback_manager
        self.project_manager = project_manager
        self.store = (
            store
            or getattr(feedback_manager, "store", None)
            or getattr(project_manager, "store", None)
        )
        self.idea_lab = idea_lab
        self._provider = provider
        if guardrails is None:
            from services.reply_guardrails import ReplyGuardrailsService

            guardrails = ReplyGuardrailsService(
                feedback_manager=feedback_manager,
                project_manager=project_manager,
                store=self.store,
            )
        self.guardrails = guardrails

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

    def _drafts_by_id(self, project_id: str) -> Dict[str, Dict[str, Any]]:
        provider = self._provider_for(project_id)
        set_ids = social_set_ids_for_project(self.project_manager, project_id)
        drafts: Dict[str, Dict[str, Any]] = {}
        for set_id in set_ids:
            for draft in provider.list_drafts_for_social_set(set_id) or []:
                draft_id = draft.get("id")
                if draft_id is not None and str(draft_id) not in drafts:
                    drafts[str(draft_id)] = draft
        return drafts

    @staticmethod
    def _stats_from_draft(draft: Dict[str, Any]) -> Dict[str, Any]:
        stats = draft.get("stats") or {}
        likes = int(stats.get("likes", 0) or 0)
        retweets = int(stats.get("retweets", 0) or 0)
        comments = int(stats.get("comments", 0) or 0)
        impressions = int(stats.get("impressions", 0) or 0)
        engagement = likes + retweets + comments
        return {
            "impressions": impressions,
            "likes": likes,
            "retweets": retweets,
            "replies": comments,
            "engagement": engagement,
            "engagement_rate": round(engagement / impressions, 4) if impressions else 0.0,
        }

    def sync_project(
        self, project_id: str, *, drafts: Optional[Dict[str, Dict]] = None
    ) -> Dict[str, Any]:
        """Sync per-reply metrics for one project.

        ``drafts`` can be injected by tests (an ``{draft_id: draft}`` map);
        otherwise drafts are fetched from the Typefully provider for the
        project's social sets.
        """
        from services.reply_guardrails import ReplyGuardrailsService

        result: Dict[str, Any] = {
            "success": True,
            "project_id": project_id,
            "checked": 0,
            "metrics_updated": 0,
            "published_marked": 0,
            "top_performers": [],
            "errors": [],
        }
        if self.store is None:
            result["errors"].append("no store configured")
            result["success"] = False
            return result

        try:
            draft_map = drafts if drafts is not None else self._drafts_by_id(project_id)
        except Exception as exc:
            result["errors"].append(f"provider fetch failed: {exc}")
            result["success"] = False
            return result

        guardrails = ReplyGuardrailsService(
            feedback_manager=self.feedback_manager,
            project_manager=self.project_manager,
            store=self.store,
        )
        config = guardrails.resolve_config(project_id)
        threshold = int(config.get("top_performer_threshold", 10) or 0)

        replies = guardrails.list_replies(project_id)
        for record in replies:
            if str(record.get("published_via") or "").lower() == "postiz":
                # Postiz records are reconciled below (different provider,
                # different truth source) -- never matched against the
                # Typefully social-set drafts.
                continue
            draft_id = str(record.get("draft_id") or "")
            if not draft_id or draft_id not in draft_map:
                continue
            result["checked"] += 1
            draft = draft_map[draft_id]
            metrics = self._stats_from_draft(draft)
            metrics["draft_status"] = draft.get("status", "")
            metrics["published_at"] = draft.get("published_at")
            metrics["synced_at"] = datetime.now(timezone.utc).isoformat()

            record["reply_metrics"] = metrics
            try:
                self.store.save_review_record(record)
                result["metrics_updated"] += 1
            except Exception as exc:
                result["errors"].append(f"{record.get('review_id')}: {exc}")
                continue

            draft_status = str(draft.get("status") or "").lower()
            if (
                draft_status == "published"
                and record.get("status") == "scheduled"
                and self.feedback_manager is not None
            ):
                try:
                    self.feedback_manager.mark_published(
                        record.get("review_id"),
                        extras={"draft_url": draft.get("private_url")},
                    )
                    result["published_marked"] += 1
                except Exception:
                    pass

            if threshold > 0 and metrics["engagement"] >= threshold:
                entry = self._register_top_performer(project_id, record, metrics)
                if entry:
                    result["top_performers"].append(entry)

        # Postiz-scheduled items (replies AND posts): status reconcile
        # (QUEUE/PUBLISHED/ERROR) + per-post analytics into reply_metrics.
        # Skipped entirely when the project has no Postiz records -- no
        # config reads, no HTTP.
        postiz_result = self._sync_postiz(project_id)
        if postiz_result is not None:
            result["postiz"] = postiz_result
            if not postiz_result.get("success", True):
                result["errors"].extend(postiz_result.get("errors") or [])

        return result

    def _sync_postiz(self, project_id: str) -> Optional[Dict[str, Any]]:
        """Run the Postiz reconcile/analytics sync when Postiz items exist.

        Returns None when the project has no Postiz-scheduled records (the
        common case) so disabled projects stay zero-HTTP.
        """
        if self.store is None:
            return None
        try:
            has_postiz = any(
                str(record.get("published_via") or "").lower() == "postiz"
                for record in self.store.list_review_records(project_id=project_id) or []
            )
        except Exception:
            return None
        if not has_postiz:
            return None
        try:
            from services.postiz_service import PostizService

            service = PostizService(
                self.project_manager,
                store=self.store,
                feedback_manager=self.feedback_manager,
            )
            return service.sync_metrics(project_id, metrics_service=self)
        except Exception as exc:
            return {"success": False, "errors": [str(exc)]}

    def _register_top_performer(
        self, project_id: str, record: Dict[str, Any], metrics: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Add a top-performing reply as Idea Lab source material (once)."""
        post_data = record.get("post_data") or {}
        content = post_data.get("content", "")
        if not content.strip():
            return None
        author = post_data.get("reply_target_author", "")
        title = f"Top-performing reply to @{author}" if author else "Top-performing reply"
        if self.idea_lab is not None:
            try:
                existing = self.idea_lab.list_source_material(project_id=project_id, limit=500)
                for material in existing or []:
                    if getattr(material, "title", "") == title and (
                        getattr(material, "url", "") == (post_data.get("reply_to_url") or "")
                    ):
                        return None
                self.idea_lab.add_source_material(
                    project_id=project_id,
                    title=title,
                    url=post_data.get("reply_to_url") or None,
                    text_content=content,
                    note=(
                        f"Engagement {metrics['engagement']} "
                        f"(likes {metrics['likes']}, RTs {metrics['retweets']}, "
                        f"replies {metrics['replies']}, impressions "
                        f"{metrics['impressions']})"
                    ),
                    tags="kind=reply,top_reply",
                )
            except Exception:
                # Feedback loop is best-effort; never fail the sync on it.
                return None
        return {
            "review_id": record.get("review_id"),
            "engagement": metrics["engagement"],
            "title": title,
        }

    def top_performers(
        self, project_id: str, threshold: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Return reply records whose stored engagement meets the threshold."""
        from services.reply_guardrails import ReplyGuardrailsService

        guardrails = ReplyGuardrailsService(
            feedback_manager=self.feedback_manager,
            project_manager=self.project_manager,
            store=self.store,
        )
        if threshold is None:
            threshold = int(
                guardrails.resolve_config(project_id).get("top_performer_threshold", 10) or 0
            )
        out = []
        for record in guardrails.list_replies(project_id):
            metrics = record.get("reply_metrics") or {}
            engagement = int(metrics.get("engagement", 0) or 0)
            if threshold > 0 and engagement >= threshold:
                out.append(
                    {
                        "review_id": record.get("review_id"),
                        "engagement": engagement,
                        "metrics": metrics,
                        "reply_to_url": (record.get("post_data") or {}).get("reply_to_url"),
                        "content": (record.get("post_data") or {}).get("content", ""),
                    }
                )
        out.sort(key=lambda item: item["engagement"], reverse=True)
        return out


__all__ = ["ReplyMetricsService", "social_set_ids_for_project"]
