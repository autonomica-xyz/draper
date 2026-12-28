"""Postiz orchestration: configuration, isolation rules, and sync.

This service owns everything around the Postiz provider that must be
project-aware and policy-aware:

* double-gated enablement (env ``DRAPER_POSTIZ_ENABLED`` AND per-project
  ``postiz_enabled``; both default OFF),
* credential resolution (per-project secret ``postiz`` -> env
  ``POSTIZ_API_KEY`` / ``POSTIZ_API_KEY_FILE``, never logged),
* the per-project ``postiz_channels`` mapping (Draper platform ->
  Postiz integration + default provider settings),
* **dedicated-instance isolation**: a project whose settings carry
  ``postiz_dedicated_instance: true`` must never use the shared Postiz
  instance -- it needs its own per-project URL+key pointing at a
  DIFFERENT instance, otherwise every publish/schedule is refused with
  no HTTP call,
* **cross-brand channel reuse block**: one Postiz integration id may be
  mapped by at most one project (validated on save and before publish),
* guardrail enforcement on the Postiz path via
  ``services.reply_guardrails`` (shared functions, never duplicated):
  brand bans, cross-brand mentions, and the full reply pacing rules for
  reply records,
* status reconcile + per-post analytics sync for Postiz-scheduled
  records (QUEUE stays scheduled, PUBLISHED becomes published with the
  releaseURL as post URL, ERROR surfaces the provider error text).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from integrations.postiz_provider import (
    DISABLED_MESSAGE,
    STATE_ERROR,
    STATE_PUBLISHED,
    PostizAPIError,
    PostizProvider,
    env_flag_enabled,
    read_api_key_from_env,
)
from services.reply_guardrails import (
    ReplyGuardrailsService,
    GuardrailViolation,
)

ENV_ENABLED = "DRAPER_POSTIZ_ENABLED"
ENV_URL = "POSTIZ_URL"
ENV_API_KEY = "POSTIZ_API_KEY"
ENV_API_KEY_FILE = "POSTIZ_API_KEY_FILE"

DEDICATED_INSTANCE_SETTING = "postiz_dedicated_instance"
POSTIZ_SECRET_PROVIDER = "postiz"

# Error codes surfaced by PostizPublishError (mirror PublishErrorCode values).
CODE_NOT_CONFIGURED = "not_configured"
CODE_INVALID_ACCOUNT = "invalid_account"
CODE_GUARDRAIL_BLOCKED = "guardrail_blocked"
CODE_UNSUPPORTED = "unsupported"
CODE_INVALID_SETTINGS = "invalid_settings"

THIRD_PARTY_REPLY_MESSAGE = (
    "Postiz cannot reply to third-party posts: this reply targets an external "
    "post (reply_to_url/reply_to_post_id). Only follow-up comments on our own "
    "Postiz posts (extra thread items) are supported."
)

DEDICATED_INSTANCE_REQUIRED = (
    "Dedicated-instance isolation: this project may not use the shared Postiz "
    "instance. Configure a per-project Postiz secret (secrets['postiz'] = "
    "{'url': ..., 'api_key': ...}) pointing at a DIFFERENT instance before "
    "enabling Postiz for it."
)

DEDICATED_INSTANCE_IS_SHARED = (
    "Dedicated-instance isolation: this project's Postiz URL is identical to "
    "the shared POSTIZ_URL. Configure a separate instance for it."
)


class PostizPublishError(Exception):
    """Raised when a Postiz publish/schedule is refused before any HTTP call.

    ``code`` is machine-stable (one of the CODE_* constants); ``violations``
    carries guardrail violation dicts when applicable.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = CODE_NOT_CONFIGURED,
        violations: Optional[List[Dict[str, Any]]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.violations = list(violations or [])

    def to_dict(self) -> Dict[str, Any]:
        out = {"success": False, "error": self.message, "code": self.code}
        if self.violations:
            out["violations"] = self.violations
        return out


def project_flag_enabled(project_manager, project_id: str) -> bool:
    """Per-project ``postiz_enabled`` setting (default False)."""
    try:
        settings = project_manager.get_project_settings(project_id) or {}
    except Exception:
        return False
    if not isinstance(settings, dict):
        return False
    return bool(settings.get("postiz_enabled", False))


def normalize_channels(raw: Any) -> Dict[str, Dict[str, Any]]:
    """Normalize the ``postiz_channels`` mapping.

    Expected shape per platform::

        {"integration_id": "...", "settings": {...}, "enabled": true,
         "identifier": "reddit"}   # identifier optional
    """
    channels: Dict[str, Dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return channels
    for platform, mapping in raw.items():
        if not isinstance(mapping, dict):
            continue
        integration_id = str(mapping.get("integration_id") or "").strip()
        if not integration_id:
            continue
        settings = mapping.get("settings")
        channels[str(platform).strip().lower()] = {
            "integration_id": integration_id,
            "settings": dict(settings) if isinstance(settings, dict) else {},
            "enabled": mapping.get("enabled", True) is not False,
            "identifier": str(mapping.get("identifier") or "").strip(),
        }
    return channels


def requires_dedicated_instance(settings: Any) -> bool:
    """True when project settings forbid using the shared Postiz instance."""
    return isinstance(settings, dict) and bool(settings.get(DEDICATED_INSTANCE_SETTING, False))


def _same_url(a: str, b: str) -> bool:
    """Loose URL equality (scheme+host+path, trailing slash ignored)."""
    for url in (a, b):
        if not url:
            return False

    def _norm(url: str) -> str:
        parts = urlsplit(url.strip().rstrip("/"))
        return f"{(parts.scheme or '').lower()}://{(parts.netloc or '').lower()}{parts.path or ''}"

    return _norm(a) == _norm(b)


def resolve_config(
    project_manager,
    project_id: str,
    *,
    secret_service=None,
    environ=None,
) -> Dict[str, Any]:
    """Resolve the effective Postiz configuration for one project.

    Returns a dict with ``enabled`` (both gates on), ``project_enabled``,
    ``base_url``/``api_key`` (per-project secret override first),
    ``customer_id``, ``channels``, ``requires_dedicated_instance``, and ``issues`` (each
    issue is a clear refusal reason; any issue blocks publishing).
    """
    environ = os.environ if environ is None else environ
    try:
        settings = project_manager.get_project_settings(project_id) or {}
    except Exception:
        settings = {}
    settings = settings if isinstance(settings, dict) else {}

    project_enabled = bool(settings.get("postiz_enabled", False))
    customer_id = str(settings.get("postiz_customer_id") or "").strip()
    channels = normalize_channels(settings.get("postiz_channels"))
    dedicated = requires_dedicated_instance(settings)

    secret_config: Dict[str, Any] = {}
    if secret_service is not None:
        try:
            secret_config = secret_service.get_provider_config(project_id, POSTIZ_SECRET_PROVIDER)
        except Exception:
            secret_config = {}
    secret_config = secret_config if isinstance(secret_config, dict) else {}

    base_url = str(secret_config.get("url") or environ.get(ENV_URL, "") or "").strip()
    api_key = str(secret_config.get("api_key") or "").strip() or read_api_key_from_env(environ)

    enabled = env_flag_enabled(environ) and project_enabled

    issues: List[str] = []
    if dedicated and (project_enabled or channels):
        if not (
            str(secret_config.get("url") or "").strip()
            and str(secret_config.get("api_key") or "").strip()
        ):
            issues.append(DEDICATED_INSTANCE_REQUIRED)
        elif _same_url(str(secret_config.get("url") or ""), str(environ.get(ENV_URL, "") or "")):
            issues.append(DEDICATED_INSTANCE_IS_SHARED)

    return {
        "project_id": project_id,
        "enabled": enabled,
        "env_enabled": env_flag_enabled(environ),
        "project_enabled": project_enabled,
        "base_url": base_url,
        "api_key": api_key,
        "customer_id": customer_id,
        "channels": channels,
        "requires_dedicated_instance": dedicated,
        "issues": issues,
        "has_own_instance": bool(
            str(secret_config.get("url") or "").strip()
            and str(secret_config.get("api_key") or "").strip()
        ),
    }


def postiz_routes_platform(
    project_manager,
    project_id: str,
    platform: str,
    *,
    secret_service=None,
    environ=None,
) -> bool:
    """True when `platform` should route to the Postiz path for this project.

    The project must have opted in (``postiz_enabled`` ON or any
    ``postiz_channels`` mapping present). The env flag is deliberately
    NOT consulted here: when it is off, the pre-publish gate returns the
    exact "Postiz publisher disabled (...)" error with ZERO HTTP calls,
    so operators see which of the two switches is open. (Isolation and
    cross-brand issues are likewise raised by the gate.)
    """
    config = resolve_config(
        project_manager, project_id, secret_service=secret_service, environ=environ
    )
    return bool(config["project_enabled"] or config["channels"])


class PostizService:
    """Project-scoped Postiz operations used by publishing, MCP, and sync."""

    def __init__(
        self,
        project_manager,
        store=None,
        feedback_manager=None,
        secret_service=None,
        environ=None,
    ):
        self.project_manager = project_manager
        self.store = store or getattr(project_manager, "store", None)
        self.feedback_manager = feedback_manager
        self.environ = environ if environ is not None else os.environ
        self.secret_service = secret_service
        if secret_service is None and project_manager is not None:
            try:
                from services.secrets import ProjectSecretService

                self.secret_service = ProjectSecretService(project_manager)
            except Exception:
                self.secret_service = None

    # -- Configuration -------------------------------------------------------

    def config(self, project_id: str) -> Dict[str, Any]:
        return resolve_config(
            self.project_manager,
            project_id,
            secret_service=self.secret_service,
            environ=self.environ,
        )

    def provider_for(
        self, project_id: str, config: Optional[Dict[str, Any]] = None
    ) -> PostizProvider:
        """Build the configured provider or raise a clear refusal."""
        config = config or self.config(project_id)
        for issue in config["issues"]:
            raise PostizPublishError(issue, code=CODE_NOT_CONFIGURED)
        if not config["enabled"]:
            raise PostizPublishError(DISABLED_MESSAGE, code=CODE_NOT_CONFIGURED)
        if not config["base_url"] or not config["api_key"]:
            raise PostizPublishError(
                "Postiz is not configured (POSTIZ_URL / API key)",
                code=CODE_NOT_CONFIGURED,
            )
        return PostizProvider(
            base_url=config["base_url"],
            api_key=config["api_key"],
            channels=config["channels"],
            customer_id=config["customer_id"],
            enabled=True,
        )

    def status(self, project_id: str) -> Dict[str, Any]:
        """Status summary; never includes the API key.

        The ping is read-only and allowed even when Postiz is disabled.
        """
        config = self.config(project_id)
        result: Dict[str, Any] = {
            "project_id": project_id,
            "env_enabled": config["env_enabled"],
            "project_enabled": config["project_enabled"],
            "enabled": config["enabled"],
            "url_configured": bool(config["base_url"]),
            "api_key_configured": bool(config["api_key"]),
            "requires_dedicated_instance": config["requires_dedicated_instance"],
            "has_own_instance": config["has_own_instance"],
            "issues": list(config["issues"]),
            "customer_id": config["customer_id"] or None,
            "channels": {
                platform: {
                    "integration_id": mapping["integration_id"],
                    "enabled": mapping["enabled"],
                    "identifier": mapping["identifier"] or None,
                }
                for platform, mapping in config["channels"].items()
            },
            "ping": None,
            "ping_error": None,
        }
        if config["base_url"] and config["api_key"]:
            try:
                provider = self.provider_for(project_id, config)
                result["ping"] = provider.ping()
            except PostizPublishError as exc:
                result["ping_error"] = exc.message
            except PostizAPIError as exc:
                result["ping_error"] = str(exc)
        else:
            result["ping_error"] = "Postiz URL or API key not configured"
        return result

    def list_channels(self, project_id: str) -> Dict[str, Any]:
        """List Postiz integrations (read-only) plus the project mapping."""
        config = self.config(project_id)
        result: Dict[str, Any] = {
            "project_id": project_id,
            "enabled": config["enabled"],
            "issues": list(config["issues"]),
            "integrations": [],
            "mapping": config["channels"],
            "error": None,
        }
        if not config["base_url"] or not config["api_key"]:
            result["error"] = "Postiz URL or API key not configured"
            return result
        try:
            provider = self.provider_for(project_id, config)
            integrations = provider.list_integrations()
        except PostizPublishError as exc:
            result["error"] = exc.message
            return result
        except PostizAPIError as exc:
            result["error"] = str(exc)
            return result
        for integration in integrations:
            identifier = str(integration.get("identifier") or "").lower()
            mapped_by = [
                platform
                for platform, mapping in config["channels"].items()
                if mapping["integration_id"] == str(integration.get("id") or "")
            ]
            result["integrations"].append(
                {
                    "id": integration.get("id"),
                    "name": integration.get("name"),
                    "identifier": identifier,
                    "disabled": bool(integration.get("disabled")),
                    "customer": (integration.get("customer") or {}).get("name")
                    if isinstance(integration.get("customer"), dict)
                    else None,
                    "mapped_platforms": mapped_by,
                }
            )
        return result

    # -- Channel mapping -----------------------------------------------------

    def set_channel_mapping(
        self,
        project_id: str,
        platform: str,
        integration_id: Optional[str] = None,
        *,
        settings: Optional[Dict[str, Any]] = None,
        identifier: str = "",
        enabled: bool = True,
        clear: bool = False,
    ) -> Dict[str, Any]:
        """Set or clear one platform's channel mapping (validates isolation)."""
        platform = (platform or "").strip().lower()
        if not platform:
            return {"success": False, "error": "platform is required"}

        config = self.config(project_id)
        for issue in config["issues"]:
            return {"success": False, "error": issue, "code": CODE_NOT_CONFIGURED}
        if not config["enabled"]:
            return {
                "success": False,
                "error": DISABLED_MESSAGE,
                "code": CODE_NOT_CONFIGURED,
            }

        try:
            settings_map = self.project_manager.get_project_settings(project_id) or {}
        except Exception:
            settings_map = {}
        channels = normalize_channels(settings_map.get("postiz_channels"))
        validation_note = None

        if clear:
            channels.pop(platform, None)
        else:
            if not (integration_id or "").strip():
                return {"success": False, "error": "integration_id is required"}
            integration_id = str(integration_id).strip()

            # Cross-brand: another project already maps this integration.
            conflicts = self.cross_brand_conflicts(project_id, [integration_id])
            if conflicts:
                other = conflicts[0]
                return {
                    "success": False,
                    "error": (
                        f"Cross-brand channel reuse: Postiz integration "
                        f"{integration_id} is already mapped by project "
                        f"'{other['project_id']}' (platform "
                        f"'{other['platform']}'). One integration may only be "
                        "mapped by one project."
                    ),
                    "code": CODE_GUARDRAIL_BLOCKED,
                    "conflicts": conflicts,
                }

            # Validate the integration exists when Postiz is reachable.
            validation_note = None
            if config["base_url"] and config["api_key"]:
                try:
                    provider = self.provider_for(project_id, config)
                    known = {
                        str(item.get("id") or ""): str(item.get("identifier") or "").lower()
                        for item in provider.list_integrations()
                    }
                    if integration_id not in known:
                        return {
                            "success": False,
                            "error": (
                                f"Postiz integration '{integration_id}' not found "
                                "on the configured instance"
                            ),
                            "code": CODE_INVALID_ACCOUNT,
                        }
                    if not identifier:
                        identifier = known[integration_id]
                except PostizAPIError as exc:
                    validation_note = f"integration not validated ({exc})"

            entry: Dict[str, Any] = {
                "integration_id": integration_id,
                "enabled": bool(enabled),
            }
            if settings:
                entry["settings"] = settings
            if identifier:
                entry["identifier"] = str(identifier).strip()
            channels[platform] = entry

        settings_map["postiz_channels"] = channels
        self.project_manager.save_project_settings(project_id, settings_map)
        out: Dict[str, Any] = {
            "success": True,
            "project_id": project_id,
            "platform": platform,
            "mapping": channels.get(platform),
            "cleared": bool(clear),
        }
        if validation_note:
            out["warning"] = validation_note
        return out

    # -- Cross-brand channel reuse --------------------------------------------

    def cross_brand_conflicts(
        self,
        project_id: str,
        integration_ids: List[str],
    ) -> List[Dict[str, Any]]:
        """Return conflicts where OTHER projects map the same integration ids."""
        wanted = {str(i) for i in integration_ids if i}
        if not wanted:
            return []
        conflicts: List[Dict[str, Any]] = []
        try:
            projects = self.project_manager.list_projects()
        except Exception:
            return conflicts
        for project in projects:
            other_id = getattr(project, "project_id", None)
            if not other_id or other_id == project_id:
                continue
            try:
                settings = self.project_manager.get_project_settings(other_id) or {}
            except Exception:
                continue
            for platform, mapping in normalize_channels(settings.get("postiz_channels")).items():
                if mapping["integration_id"] in wanted:
                    conflicts.append(
                        {
                            "project_id": other_id,
                            "platform": platform,
                            "integration_id": mapping["integration_id"],
                        }
                    )
        return conflicts

    # -- Guardrails ------------------------------------------------------------

    def _guardrails(self) -> ReplyGuardrailsService:
        return ReplyGuardrailsService(
            feedback_manager=self.feedback_manager,
            project_manager=self.project_manager,
            store=self.store,
        )

    def guardrail_violations(
        self,
        project_id: str,
        content: str,
        *,
        is_reply: bool,
        reply_target_author: str = "",
        scheduled_at: Optional[datetime] = None,
        exclude_review_id: Optional[str] = None,
    ) -> List[GuardrailViolation]:
        """Reuse the shared reply-guardrails checks for the Postiz path.

        Replies get the full rules (links, brand bans, cross-brand
        mentions, near-duplicate, daily cap, spacing, per-author cap);
        regular posts get brand bans + cross-brand mentions.
        """
        guardrails = self._guardrails()
        if is_reply:
            return guardrails.validate_reply(
                project_id,
                content,
                reply_target_author,
                check_pacing=True,
                scheduled_at=scheduled_at,
                exclude_review_id=exclude_review_id,
            )
        config = guardrails.resolve_config(project_id)
        return guardrails.check_brand_safety(project_id, content, config=config)

    # -- Pre-publish gate -------------------------------------------------------

    def pre_publish_check(
        self,
        project_id: str,
        *,
        platform: str,
        content: str,
        is_reply: bool,
        reply_target_author: str = "",
        has_third_party_reply_target: bool = False,
        scheduled_at: Optional[datetime] = None,
        exclude_review_id: Optional[str] = None,
    ) -> Optional[PostizPublishError]:
        """Full refusal gate before any Postiz HTTP call. None = allowed."""
        config = self.config(project_id)
        for issue in config["issues"]:
            return PostizPublishError(issue, code=CODE_NOT_CONFIGURED)
        if not config["enabled"]:
            return PostizPublishError(DISABLED_MESSAGE, code=CODE_NOT_CONFIGURED)
        if has_third_party_reply_target:
            return PostizPublishError(THIRD_PARTY_REPLY_MESSAGE, code=CODE_UNSUPPORTED)
        mapping = config["channels"].get((platform or "").lower())
        if not mapping or not mapping.get("enabled", True):
            return PostizPublishError(
                f"No enabled Postiz channel mapping for platform '{platform}' "
                "(configure postiz_channels via MCP postiz_set_channel_mapping)",
                code=CODE_INVALID_ACCOUNT,
            )
        conflicts = self.cross_brand_conflicts(project_id, [mapping["integration_id"]])
        if conflicts:
            other = conflicts[0]
            return PostizPublishError(
                f"Cross-brand channel reuse: Postiz integration "
                f"{mapping['integration_id']} is already mapped by project "
                f"'{other['project_id']}'",
                code=CODE_GUARDRAIL_BLOCKED,
            )
        violations = self.guardrail_violations(
            project_id,
            content,
            is_reply=is_reply,
            reply_target_author=reply_target_author,
            scheduled_at=scheduled_at,
            exclude_review_id=exclude_review_id,
        )
        if violations:
            return PostizPublishError(
                "Postiz publish blocked by guardrails: " + "; ".join(str(v) for v in violations),
                code=CODE_GUARDRAIL_BLOCKED,
                violations=[v.to_dict() for v in violations],
            )
        return None

    # -- Payload building / dry run ---------------------------------------------

    def build_schedule_payload(
        self,
        project_id: str,
        platform: str,
        *,
        content: str,
        scheduled_at: Optional[datetime] = None,
        follow_up_items: Optional[List[str]] = None,
        provider_settings: Optional[Dict[str, Any]] = None,
        as_draft: bool = False,
        auto_publish: bool = False,
        media_urls: Optional[List[str]] = None,
        is_reply: bool = False,
        reply_target_author: str = "",
        has_third_party_reply_target: bool = False,
        exclude_review_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return the exact POST /posts body that would be sent (no POST).

        Runs the full pre-publish gate first (flags, instance isolation,
        cross-brand, guardrails, mapping, settings validation).
        """
        error = self.pre_publish_check(
            project_id,
            platform=platform,
            content=content,
            is_reply=is_reply,
            reply_target_author=reply_target_author,
            has_third_party_reply_target=has_third_party_reply_target,
            scheduled_at=scheduled_at,
            exclude_review_id=exclude_review_id,
        )
        if error is not None:
            raise error

        config = self.config(project_id)
        provider = self.provider_for(project_id, config)
        mapping = config["channels"][(platform or "").lower()]
        try:
            payload = provider.build_payload(
                _PayloadRequest(
                    content=content,
                    scheduled_at=scheduled_at,
                    as_draft=as_draft,
                    auto_publish=auto_publish,
                    follow_up_items=follow_up_items,
                    provider_settings=provider_settings,
                    media_urls=media_urls,
                ),
                mapping,
            )
        except PostizAPIError as exc:
            code = (
                CODE_INVALID_SETTINGS
                if "missing required settings" in str(exc)
                else CODE_INVALID_ACCOUNT
            )
            raise PostizPublishError(str(exc), code=code) from exc
        return {
            "payload": payload,
            "integration_id": mapping["integration_id"],
            "identifier": mapping.get("identifier") or "",
            "post_type": payload.get("type"),
            "scheduled_at": _iso_or_none(scheduled_at),
            "base_url": config["base_url"],
        }

    # -- Text publish (no review record) -----------------------------------------

    def publish_text(
        self,
        project_id: str,
        platform: str,
        content: str,
        *,
        scheduled_at: Optional[datetime] = None,
        follow_up_items: Optional[List[str]] = None,
        provider_settings: Optional[Dict[str, Any]] = None,
        as_draft: bool = False,
        auto_publish: bool = False,
        media_urls: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Publish raw text through the provider after the full gate."""
        from integrations.publishing_provider import PublishRequest

        built = self.build_schedule_payload(
            project_id,
            platform,
            content=content,
            scheduled_at=scheduled_at,
            follow_up_items=follow_up_items,
            provider_settings=provider_settings,
            as_draft=as_draft,
            auto_publish=auto_publish,
            media_urls=media_urls,
        )
        provider = self.provider_for(project_id)
        result = provider.publish(
            PublishRequest(
                content=content,
                platform=platform,
                scheduled_at=scheduled_at,
                as_draft=as_draft,
                auto_publish=auto_publish,
                follow_up_items=follow_up_items,
                provider_settings=provider_settings,
                media_urls=list(media_urls or []),
                project_id=project_id,
            )
        )
        out = result.__dict__.copy()
        out["payload_preview"] = built["payload"]
        return out

    # -- Metrics / status reconcile ------------------------------------------------

    def sync_metrics(
        self,
        project_id: str,
        *,
        provider: Optional[PostizProvider] = None,
        metrics_service=None,
        now: Optional[datetime] = None,
        analytics_days: int = 14,
    ) -> Dict[str, Any]:
        """Reconcile Postiz-scheduled records and store per-post analytics.

        Status mapping (Postiz ``state`` -> review record):

        - ``QUEUE``   -> stays ``scheduled``
        - ``PUBLISHED`` -> ``published`` with the releaseURL stored as the
          post URL (``draft_url``/``post_url``)
        - ``ERROR``   -> back to ``pending_review`` with the provider error
          text in ``scheduling_error``/``postiz_error`` (Pipeline-visible)

        Analytics (likes/comments/shares/impressions/views) are stored into
        ``reply_metrics`` -- the same field the learning/feedback loop reads.
        """
        result: Dict[str, Any] = {
            "success": True,
            "project_id": project_id,
            "checked": 0,
            "metrics_updated": 0,
            "published_marked": 0,
            "errors_surfaced": 0,
            "errors": [],
        }
        if self.store is None:
            result["success"] = False
            result["errors"].append("no store configured")
            return result

        config = self.config(project_id)
        for issue in config["issues"]:
            result["success"] = False
            result["errors"].append(issue)
            return result
        if not config["enabled"]:
            result["skipped"] = DISABLED_MESSAGE
            return result

        try:
            provider = provider or self.provider_for(project_id, config)
        except PostizPublishError as exc:
            result["success"] = False
            result["errors"].append(exc.message)
            return result

        records = [
            record
            for record in self.store.list_review_records(project_id=project_id) or []
            if str(record.get("published_via") or "").lower() == "postiz"
        ]
        now = now or datetime.now(timezone.utc)
        threshold = 0
        if metrics_service is not None:
            try:
                threshold = int(
                    metrics_service.guardrails.resolve_config(project_id).get(
                        "top_performer_threshold", 10
                    )
                    or 0
                )
            except Exception:
                threshold = 0

        for record in records:
            review_id = record.get("review_id") or ""
            post_id = str(record.get("draft_id") or "")
            if not post_id:
                continue
            result["checked"] += 1

            try:
                post = provider.fetch_post(post_id)
            except PostizAPIError as exc:
                result["errors"].append(f"{review_id}: {exc}")
                continue

            if post is None:
                # Not in the fetch window / already deleted: never guess.
                continue

            state = str(post.get("state") or "").upper()
            if state == STATE_PUBLISHED:
                release_url = str(post.get("releaseURL") or "") or None
                if record.get("status") == "scheduled" and self.feedback_manager is not None:
                    try:
                        self.feedback_manager.mark_published(
                            review_id,
                            extras={
                                "draft_url": release_url,
                                "post_url": release_url,
                                "postiz_state": STATE_PUBLISHED,
                            },
                        )
                        record = self.store.get_review_record(review_id) or record
                        result["published_marked"] += 1
                    except Exception as exc:
                        result["errors"].append(f"{review_id}: {exc}")
                        continue
            elif state == STATE_ERROR:
                error_text = str(post.get("error") or "unknown Postiz error")
                if record.get("status") == "scheduled":
                    self._surface_error(record, review_id, error_text)
                    result["errors_surfaced"] += 1

            # Analytics -> same metrics fields the learning/feedback code reads.
            if record.get("status") in ("scheduled", "published"):
                try:
                    metrics = provider.fetch_post_metrics(post_id, days=analytics_days)
                except PostizAPIError as exc:
                    result["errors"].append(f"{review_id}: analytics: {exc}")
                    metrics = {}
                if metrics:
                    impressions = int(metrics.get("impressions") or metrics.get("views") or 0)
                    likes = int(metrics.get("likes") or 0)
                    comments = int(metrics.get("comments") or 0)
                    shares = int(metrics.get("shares") or 0)
                    engagement = likes + comments + shares
                    post_url = str(post.get("releaseURL") or "") or record.get("post_url")
                    stored = {
                        "impressions": impressions,
                        "likes": likes,
                        "shares": shares,
                        "replies": comments,
                        "engagement": engagement,
                        "engagement_rate": round(engagement / impressions, 4)
                        if impressions
                        else 0.0,
                        "postiz_state": state,
                        "post_url": post_url,
                        "provider": "postiz",
                        "synced_at": now.astimezone(timezone.utc).isoformat(),
                    }
                    record["reply_metrics"] = stored
                    try:
                        self.store.save_review_record(record)
                        result["metrics_updated"] += 1
                    except Exception as exc:
                        result["errors"].append(f"{review_id}: {exc}")
                        continue

                    if (
                        threshold > 0
                        and engagement >= threshold
                        and metrics_service is not None
                        and (record.get("post_data") or {}).get("content_type") == "reply"
                    ):
                        entry = metrics_service._register_top_performer(project_id, record, stored)
                        if entry:
                            result.setdefault("top_performers", []).append(entry)

        return result

    def _surface_error(self, record: Dict[str, Any], review_id: str, error_text: str) -> None:
        """Surface a Postiz ERROR state on the review record (Pipeline-visible)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        record["status"] = "pending_review"
        record["postiz_error"] = error_text[:500]
        record["scheduling_error"] = f"Postiz reported ERROR: {error_text[:300]}"
        history = record.get("feedback_history") or []
        history.append(
            {
                "timestamp": now_iso,
                "from_status": "scheduled",
                "to_status": "pending_review",
                "feedback": f"Postiz sync: provider reported ERROR: {error_text[:200]}",
                "learning_tags": [],
                "auto_fix_applied": False,
            }
        )
        record["feedback_history"] = history
        self.store.save_review_record(record)


class _PayloadRequest:
    """Minimal PublishRequest stand-in for pure payload building."""

    def __init__(
        self,
        *,
        content: str,
        scheduled_at: Optional[datetime],
        as_draft: bool,
        auto_publish: bool,
        follow_up_items: Optional[List[str]],
        provider_settings: Optional[Dict[str, Any]],
        media_urls: Optional[List[str]],
    ):
        self.content = content
        self.scheduled_at = scheduled_at
        self.as_draft = as_draft
        self.auto_publish = auto_publish
        self.follow_up_items = follow_up_items
        self.provider_settings = provider_settings
        self.media_urls = list(media_urls or [])
        self.platform = ""
        self.reply_to_url = None
        self.reply_to_post_id = None


def _iso_or_none(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


__all__ = [
    "CODE_GUARDRAIL_BLOCKED",
    "CODE_INVALID_ACCOUNT",
    "CODE_INVALID_SETTINGS",
    "CODE_NOT_CONFIGURED",
    "CODE_UNSUPPORTED",
    "DEDICATED_INSTANCE_IS_SHARED",
    "DEDICATED_INSTANCE_REQUIRED",
    "DEDICATED_INSTANCE_SETTING",
    "ENV_API_KEY",
    "ENV_API_KEY_FILE",
    "ENV_ENABLED",
    "ENV_URL",
    "PostizPublishError",
    "PostizService",
    "env_flag_enabled",
    "normalize_channels",
    "postiz_routes_platform",
    "project_flag_enabled",
    "read_api_key_from_env",
    "requires_dedicated_instance",
    "resolve_config",
]
