"""Project-scoped publishing orchestration."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Union

import services.media_resolution as media_resolution
from integrations.late_provider import LateProvider
from integrations.nostr_provider import NostrProvider
from integrations.publishing_provider import (
    PublishErrorCode,
    PublishRequest,
    PublishResult,
    PublishingManager,
)
from integrations.typefully_provider import TypefullyProvider

from .observability import get_logger
from .project_context import ProjectContextService
from .secrets import ProjectSecretService


_logger = get_logger(__name__)


@dataclass
class PublishingAttempt:
    """A publish call plus the routing context used to make it."""

    result: PublishResult
    project_id: str
    platform: str
    provider_name: Optional[str]
    account_id: Optional[str]
    scheduled_at: Optional[datetime] = None


class ProjectPublishingService:
    """Builds project-aware providers and publishes verified review records."""

    def __init__(
        self,
        project_manager,
        data_dir: Union[str, Path],
        project_context: Optional[ProjectContextService] = None,
        store=None,
        feedback_manager=None,
        job_queue=None,
    ):
        self.project_manager = project_manager
        self.data_dir = Path(data_dir)
        self.project_context = project_context or ProjectContextService(project_manager)
        self.secret_service = ProjectSecretService(project_manager)
        self.store = store if store is not None else getattr(project_manager, "store", None)
        self.feedback_manager = feedback_manager

        # Nostr signing workflow: NIP-07 extension requests + sign-now-publish-later.
        # Constructed lazily-safe: build_manager() reads it at publish time.
        from services.nostr_signing_service import NostrSigningService

        self.nostr_signing = NostrSigningService(
            self.store,
            job_queue=job_queue,
            feedback_manager=feedback_manager,
            data_dir=str(self.data_dir),
        )

    def build_manager(self, project_id: str = None) -> PublishingManager:
        """Build a publishing manager using project-scoped secrets when available."""
        manager = PublishingManager()
        typefully_key = self.secret_service.get_api_key(project_id, "typefully")
        late_key = self.secret_service.get_api_key(project_id, "late")

        manager.register_provider(TypefullyProvider(api_key=typefully_key), primary=True)
        manager.register_provider(LateProvider(api_key=late_key))
        self._register_postiz_provider(manager, project_id)
        manager.register_provider(
            NostrProvider(
                private_key=self.secret_service.get_api_key(project_id, "nostr"),
                data_dir=str(self.data_dir),
                signing_service=self.nostr_signing,
            )
        )
        return manager

    def _register_postiz_provider(self, manager: PublishingManager, project_id: str) -> None:
        """Register Postiz when both flags are on and credentials exist.

        Postiz is OFF by default and never primary; registering it changes
        nothing for Typefully/Nostr/Late routing.
        """
        if not project_id:
            return
        try:
            from services.postiz_service import resolve_config

            config = resolve_config(
                self.project_manager, project_id, secret_service=self.secret_service
            )
            if (
                not config["enabled"]
                or config["issues"]
                or not config["base_url"]
                or not config["api_key"]
            ):
                return
            from integrations.postiz_provider import PostizProvider

            manager.register_provider(
                PostizProvider(
                    base_url=config["base_url"],
                    api_key=config["api_key"],
                    channels=config["channels"],
                    customer_id=config["customer_id"],
                    enabled=True,
                )
            )
        except Exception as exc:  # optional provider: never break the manager
            _logger.warning("Postiz provider registration skipped: %s", exc)

    def publish_record(
        self,
        record: Dict,
        provider_name: str = None,
        platform: str = None,
        fallback_platform: str = "twitter",
        scheduled_at: Union[str, datetime, None] = None,
        content_type: str = None,
        as_draft: bool = True,
        auto_publish: bool = False,
        schedule_next_slot: bool = False,
    ) -> PublishingAttempt:
        """Publish a review record after verifying project scope and routing."""
        if str(record.get("status") or "") == "quarantined" or record.get("quarantined"):
            return self._failed_attempt(
                project_id=record.get("project_id")
                or (record.get("post_data") or {}).get("project_id")
                or "",
                review_id=record.get("review_id"),
                platform=platform or (record.get("post_data") or {}).get("platform") or fallback_platform,
                provider_name=provider_name,
                account_id=None,
                scheduled_at=None,
                error=(
                    "Quarantined drafts cannot be scheduled or published; "
                    "unquarantine first"
                ),
                error_code=PublishErrorCode.GUARDRAIL_BLOCKED,
            )
        post_data = record.get("post_data", {})
        project_id = self.project_context.require_record_project_id(record)
        selected_platform = (
            platform
            or post_data.get("publish_channel")
            or post_data.get("platform")
            or fallback_platform
        )
        # Normalize the X/Twitter naming: review records may carry either
        # "x" or "twitter"; project social profiles and provider mappings
        # consistently use "twitter".
        if selected_platform in ("x", "twitter"):
            selected_platform = "twitter"
        selected_provider = (
            provider_name
            or self.project_context.get_provider_for_platform(project_id, selected_platform)
            or self.project_context.infer_provider_for_platform(project_id, selected_platform)
        )

        # Postiz routing: platforms Typefully does not cover (reddit,
        # instagram, facebook, youtube, tiktok, pinterest, telegram,
        # discord, gmb, threads, bluesky, mastodon, ...) route to the
        # Postiz path when the project opted in -- the pre-publish gate
        # then enforces the exact "Postiz publisher disabled" error when
        # either flag is off (zero HTTP). Typefully stays the default for
        # x/linkedin; explicit provider_name and existing Late/Nostr
        # behavior are untouched.
        if (
            not provider_name
            and selected_provider in (None, "typefully")
            and selected_platform not in ("twitter", "x", "linkedin", "nostr")
        ):
            from services.postiz_service import postiz_routes_platform

            if postiz_routes_platform(self.project_manager, project_id, selected_platform):
                selected_provider = "postiz"

        # Nostr has no per-project social "account" -- the identity comes
        # from whichever key signs (server key or NIP-07 extension), so route
        # nostr always to the nostr provider and skip the account lookup.
        if selected_platform == "nostr":
            selected_provider = provider_name or "nostr"
            account_id = None
        elif selected_provider == "postiz":
            # Postiz accounts come from the project channel mapping, not
            # from social_profiles; the pre-publish gate below produces a
            # clean error when the mapping is missing.
            account_id = self._postiz_integration_id(project_id, selected_platform)
        else:
            account_id = self.project_context.find_enabled_account_id(
                project_id,
                selected_platform,
                selected_provider,
            )
        parsed_scheduled_at = self._parse_datetime(scheduled_at)

        safety_failure = self._universal_gate_failure(record, platform=selected_platform)
        if safety_failure is not None:
            return self._failed_attempt(
                project_id=project_id,
                review_id=record.get("review_id"),
                platform=selected_platform,
                provider_name=selected_provider,
                account_id=account_id,
                scheduled_at=parsed_scheduled_at,
                error=safety_failure["error"],
                error_code=safety_failure["error_code"],
            )

        # Postiz policy gate: both-flags enablement, instance isolation,
        # cross-brand channel reuse, third-party reply refusal, and the
        # shared guardrails -- all BEFORE any HTTP call. Reuses the exact
        # same guardrail functions as the Typefully reply path.
        if selected_provider == "postiz":
            gate = self._postiz_gate_failure(
                project_id=project_id,
                record=record,
                platform=selected_platform,
                scheduled_at=parsed_scheduled_at,
            )
            if gate is not None:
                return self._failed_attempt(
                    project_id=project_id,
                    review_id=record.get("review_id"),
                    platform=selected_platform,
                    provider_name=selected_provider,
                    account_id=account_id,
                    scheduled_at=parsed_scheduled_at,
                    error=gate["error"],
                    error_code=gate["error_code"],
                )

        if not selected_provider:
            return self._failed_attempt(
                project_id=project_id,
                review_id=record.get("review_id"),
                platform=selected_platform,
                provider_name=None,
                account_id=None,
                scheduled_at=parsed_scheduled_at,
                error=(
                    f"No enabled publishing provider configured for project "
                    f"{project_id} on {selected_platform}"
                ),
            )

        if not account_id and selected_platform != "nostr" and selected_provider != "postiz":
            return self._failed_attempt(
                project_id=project_id,
                review_id=record.get("review_id"),
                platform=selected_platform,
                provider_name=selected_provider,
                account_id=None,
                scheduled_at=parsed_scheduled_at,
                error=(
                    f"No enabled {selected_provider} account configured for project "
                    f"{project_id} on {selected_platform}"
                ),
            )

        # Postiz cannot accept reply_to_* fields on the wire; a verified
        # follow-up on our own Postiz post is published as its own post
        # (the gate below verified ownership), so drop the reply fields.
        if selected_provider == "postiz":
            reply_to_url = None
            reply_to_post_id = None
        else:
            reply_to_url = post_data.get("reply_to_url") or None
            reply_to_post_id = post_data.get("reply_to_post_id") or None

        quote_post_url = post_data.get("quote_post_url") or None

        publish_content = post_data.get("content", "")
        try:
            from analytics.utm import tag_outbound_links
            from services.platform_constraints import load_platform_constraints

            constraints = {}
            if self.store is not None:
                constraints = load_platform_constraints(self.store, project_id)
            publish_content = tag_outbound_links(
                str(publish_content or ""),
                platform=selected_platform,
                pillar=str(post_data.get("pillar") or ""),
                review_id=str(record.get("review_id") or ""),
                allow_links_in_first_post=bool(
                    constraints.get("allow_links_in_first_post", True)
                ),
            )
        except Exception:
            publish_content = post_data.get("content", "")

        publish_request = PublishRequest(
            content=publish_content,
            platform=selected_platform,
            account_id=account_id,
            content_type=content_type
            if content_type is not None
            else post_data.get("content_type", ""),
            media_urls=self._resolve_media_urls(
                record=record,
                platform=selected_platform,
            ),
            as_draft=as_draft,
            auto_publish=auto_publish,
            scheduled_at=parsed_scheduled_at,
            schedule_next_slot=schedule_next_slot,
            review_id=record.get("review_id"),
            project_id=project_id,
            reply_to_url=reply_to_url,
            reply_to_post_id=reply_to_post_id,
            quote_post_url=quote_post_url,
        )

        self._emit_attempted(
            project_id=project_id,
            review_id=record.get("review_id"),
            provider=selected_provider or "",
            platform=selected_platform,
        )

        result = self.build_manager(project_id).publish(
            publish_request,
            provider_name=selected_provider,
        )

        if result.success:
            self._emit_succeeded(
                project_id=project_id,
                review_id=record.get("review_id"),
                provider=result.provider or selected_provider or "",
                platform=selected_platform,
            )
        else:
            self._emit_failed(
                project_id=project_id,
                review_id=record.get("review_id"),
                provider=result.provider or selected_provider or "",
                platform=selected_platform,
                error_code=result.error_code,
            )

        return PublishingAttempt(
            result=result,
            project_id=project_id,
            platform=selected_platform,
            provider_name=selected_provider,
            account_id=account_id,
            scheduled_at=parsed_scheduled_at,
        )

    def _resolve_media_urls(self, *, record: Dict, platform: str) -> List[str]:
        """Resolve media attachments for a publish request.

        LinkedIn carousels publish as ONE PDF document media entry -- never
        as N loose PNG album images.

        Twitter/X attaches ONE image when a visual_prop / punch PNG exists.
        Publishing without media is logged so review can catch text-only posts.
        """
        platform_l = (platform or "").lower()

        if platform_l == "linkedin":
            if not media_resolution.carousel_entries(record.get("media")):
                return []
            pdf_path = media_resolution.resolve_linkedin_carousel_pdf(record, self.data_dir)
            if pdf_path:
                print(
                    f"LinkedIn carousel publish: attaching single PDF document "
                    f"media {pdf_path} (review_id={record.get('review_id')})"
                )
                return [pdf_path]
            print(
                f"WARNING: LinkedIn carousel has no PDF export available "
                f"(review_id={record.get('review_id')}); publishing WITHOUT document "
                f"media. Loose PNGs are intentionally not attached for LinkedIn "
                f"carousels -- regenerate the carousel or download the Gamma PDF "
                f"export first."
            )
            return []

        if platform_l in {"twitter", "x"}:
            image_path = media_resolution.resolve_twitter_image(record, self.data_dir)
            if image_path:
                print(
                    f"Twitter/X publish: attaching image media {image_path} "
                    f"(review_id={record.get('review_id')})"
                )
                return [image_path]
            print(
                f"WARNING: Twitter/X publish WITHOUT media "
                f"(review_id={record.get('review_id')}). Attach a "
                f"visual_prop / Gamma 1x1 punch via attach_media first if the post "
                f"should carry a visual."
            )
            return []

        return []

    def _postiz_integration_id(self, project_id: str, platform: str) -> Optional[str]:
        """Return the mapped Postiz integration id for a platform (or None)."""
        try:
            from services.postiz_service import resolve_config

            config = resolve_config(
                self.project_manager, project_id, secret_service=self.secret_service
            )
            mapping = config["channels"].get((platform or "").lower())
            if mapping and mapping.get("integration_id"):
                return str(mapping["integration_id"])
        except Exception as exc:
            _logger.warning("Postiz channel lookup failed: %s", exc)
        return None

    def _universal_gate_failure(self, record: Dict, platform: str = "") -> Optional[Dict]:
        """Run PrePublishGate + Truth-Lint + daily queue cap before any provider."""
        from integrations.publishing_provider import PublishErrorCode
        from services.publish_safety import attach_safety_findings, evaluate_publish_safety
        from services.queue_caps import check_daily_queue_cap

        try:
            safety = evaluate_publish_safety(
                record,
                store=self.store,
                platform=platform,
            )
            attach_safety_findings(record, safety)
            if not safety.get("ok"):
                return {
                    "error": safety.get("reason") or "Pre-publish gate blocked this draft",
                    "error_code": PublishErrorCode.GATE_BLOCKED,
                }
            cap = check_daily_queue_cap(self.store, record)
            if cap is not None:
                record["cap_blocked"] = cap
                return {
                    "error": cap.get("reason") or "Daily queue cap reached",
                    "error_code": PublishErrorCode.GUARDRAIL_BLOCKED,
                }
        except Exception as exc:
            _logger.warning("universal pre-publish gate failed open-safe: %s", exc)
            return {
                "error": f"Pre-publish gate error: {exc}",
                "error_code": PublishErrorCode.GATE_BLOCKED,
            }
        return None

    def unschedule_record(self, record: Dict) -> Dict:
        """Delete the downstream Typefully draft for a scheduled review.

        Returns ``{"success": bool, "error": optional str}``. Local callers
        must not reset status until this succeeds.
        """
        draft_id = str(record.get("draft_id") or "")
        provider = str(record.get("published_via") or "typefully").lower()
        project_id = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
        if not draft_id:
            return {"success": True, "skipped": "no_draft_id"}
        if provider != "typefully":
            return {
                "success": False,
                "error": (
                    f"Provider '{provider}' does not support remote unscheduling; "
                    "refusing to reset local status while a remote schedule may still be live"
                ),
            }
        try:
            manager = self.build_manager(project_id)
            typefully = None
            for candidate in getattr(manager, "providers", []) or []:
                if getattr(candidate, "get_name", lambda: "")() == "typefully":
                    typefully = candidate
                    break
            if typefully is None:
                typefully = manager.get_provider("typefully") if hasattr(manager, "get_provider") else None
            if typefully is None or not hasattr(typefully, "delete_draft"):
                return {"success": False, "error": "Typefully provider cannot unschedule drafts"}
            account_id = None
            platform = (record.get("post_data") or {}).get("platform") or "twitter"
            if platform in ("x", "twitter"):
                platform = "twitter"
            try:
                account_id = self.project_context.find_enabled_account_id(
                    project_id, platform, "typefully"
                )
            except Exception:
                account_id = None
            social_set_id = None
            if account_id and str(account_id).startswith("typefully_"):
                parts = str(account_id).split("_")
                if len(parts) >= 2:
                    social_set_id = int(parts[1])
            ok = typefully.delete_draft(social_set_id, draft_id)
            if not ok:
                return {"success": False, "error": "Typefully draft delete failed"}
            return {"success": True, "draft_id": draft_id}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def update_scheduled_draft(self, record: Dict) -> Dict:
        """Patch an existing Typefully draft in place, keeping the slot."""
        draft_id = str(record.get("draft_id") or "")
        if not draft_id:
            return {"success": False, "error": "No draft_id to update in place"}
        project_id = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
        content = (record.get("post_data") or {}).get("content", "")
        try:
            manager = self.build_manager(project_id)
            typefully = None
            for candidate in getattr(manager, "providers", []) or []:
                if getattr(candidate, "get_name", lambda: "")() == "typefully":
                    typefully = candidate
                    break
            if typefully is None or not hasattr(typefully, "update_draft_text"):
                return {"success": False, "error": "Typefully provider cannot update drafts"}
            platform = (record.get("post_data") or {}).get("platform") or "twitter"
            if platform in ("x", "twitter"):
                platform = "twitter"
            account_id = None
            try:
                account_id = self.project_context.find_enabled_account_id(
                    project_id, platform, "typefully"
                )
            except Exception:
                account_id = None
            social_set_id = None
            if account_id and str(account_id).startswith("typefully_"):
                parts = str(account_id).split("_")
                if len(parts) >= 2:
                    social_set_id = int(parts[1])
            post_data = record.get("post_data") or {}
            content_type = str(post_data.get("content_type") or "").lower()
            if (
                content_type in {"thread", "quote"}
                or record.get("media")
                or post_data.get("reply_to_url")
                or post_data.get("quote_post_url")
            ):
                return {
                    "success": False,
                    "error": (
                        "In-place update refused for thread, media, reply, or quote drafts. "
                        "Use unschedule_first=True instead."
                    ),
                }
            if hasattr(typefully, "draft_blocks_inplace_update"):
                blocked = typefully.draft_blocks_inplace_update(social_set_id, draft_id)
                if blocked:
                    return {"success": False, "error": blocked}
            ok = typefully.update_draft_text(social_set_id, draft_id, content, platform=platform)
            if not ok:
                return {"success": False, "error": "Typefully draft update failed"}
            return {"success": True, "draft_id": draft_id}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def _postiz_gate_failure(
        self,
        *,
        project_id: str,
        record: Dict,
        platform: str,
        scheduled_at: Optional[datetime],
    ) -> Optional[Dict]:
        """Run the Postiz pre-publish gate; return failure info or None."""
        from services.postiz_service import PostizPublishError, PostizService

        post_data = record.get("post_data") or {}
        service = PostizService(
            self.project_manager,
            store=self.store,
            feedback_manager=self.feedback_manager,
            secret_service=self.secret_service,
        )
        is_reply_record = (
            post_data.get("content_type") == "reply"
            or bool(post_data.get("reply_to_url"))
            or bool(post_data.get("reply_to_post_id"))
        )
        # A reply targeting OUR OWN Postiz post is a follow-up comment:
        # allowed (published as its own post). Anything else is third-party
        # and refused with no HTTP call.
        targets_own = self._reply_targets_own_postiz_post(record)
        try:
            error = service.pre_publish_check(
                project_id,
                platform=platform,
                content=post_data.get("content", ""),
                is_reply=is_reply_record,
                reply_target_author=post_data.get("reply_target_author", ""),
                has_third_party_reply_target=is_reply_record and not targets_own,
                scheduled_at=scheduled_at,
                exclude_review_id=record.get("review_id"),
            )
        except PostizPublishError as exc:
            error = exc
        if error is None:
            return None
        try:
            error_code = PublishErrorCode(error.code)
        except ValueError:
            error_code = PublishErrorCode.PROVIDER_ERROR
        return {"error": error.message, "error_code": error_code}

    def _reply_targets_own_postiz_post(self, record: Dict) -> bool:
        """True when reply_to_post_id matches a post WE created via Postiz.

        reply_to_url-only targets cannot be verified, so they are treated
        as third-party (conservative).
        """
        post_data = record.get("post_data") or {}
        target_id = str(post_data.get("reply_to_post_id") or record.get("reply_to_post_id") or "")
        if not target_id or self.store is None:
            return False
        parent = None
        project_id = record.get("project_id") or post_data.get("project_id")
        try:
            for candidate in self.store.list_review_records(project_id=project_id) or []:
                if (
                    str(candidate.get("published_via") or "").lower() == "postiz"
                    and str(candidate.get("draft_id") or "") == target_id
                ):
                    parent = candidate
                    break
        except Exception:
            parent = None
        return parent is not None

    def _failed_attempt(
        self,
        *,
        project_id: str,
        review_id: Optional[str],
        platform: str,
        provider_name: Optional[str],
        account_id: Optional[str],
        scheduled_at: Optional[datetime],
        error: str,
        error_code: Optional[PublishErrorCode] = None,
    ) -> PublishingAttempt:
        provider = provider_name or ""
        self._emit_attempted(
            project_id=project_id,
            review_id=review_id,
            provider=provider,
            platform=platform,
        )
        result = PublishResult(
            success=False,
            error=error,
            provider=provider or "unknown",
            error_code=error_code or PublishErrorCode.ACCOUNT_NOT_FOUND,
        )
        self._emit_failed(
            project_id=project_id,
            review_id=review_id,
            provider=provider,
            platform=platform,
            error_code=result.error_code,
        )
        return PublishingAttempt(
            result=result,
            project_id=project_id,
            platform=platform,
            provider_name=provider_name,
            account_id=account_id,
            scheduled_at=scheduled_at,
        )

    def _emit_attempted(self, *, project_id, review_id, provider, platform) -> None:
        if self.store is None or not hasattr(self.store, "record_event"):
            return
        try:
            self.store.record_event(
                category="publish",
                action="attempted",
                project_id=project_id,
                review_id=review_id,
                payload={"provider": provider, "platform": platform},
            )
        except Exception as exc:
            _logger.warning("system_events.publish.attempted failed: %s", exc)

    def _emit_succeeded(self, *, project_id, review_id, provider, platform) -> None:
        if self.store is None or not hasattr(self.store, "record_event"):
            return
        try:
            self.store.record_event(
                category="publish",
                action="succeeded",
                project_id=project_id,
                review_id=review_id,
                payload={"provider": provider, "platform": platform},
            )
        except Exception as exc:
            _logger.warning("system_events.publish.succeeded failed: %s", exc)

    def _emit_failed(self, *, project_id, review_id, provider, platform, error_code) -> None:
        if self.store is None or not hasattr(self.store, "record_event"):
            return
        payload: Dict = {"provider": provider, "platform": platform}
        if error_code is not None:
            payload["error_code"] = error_code.value
        try:
            self.store.record_event(
                category="publish",
                action="failed",
                project_id=project_id,
                review_id=review_id,
                payload=payload,
            )
        except Exception as exc:
            _logger.warning("system_events.publish.failed failed: %s", exc)

    @staticmethod
    def _parse_datetime(value: Union[str, datetime, None]) -> Optional[datetime]:
        if not value:
            return None
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
