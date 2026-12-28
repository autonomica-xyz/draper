"""Reply-target discovery and scoring on X (feature-flagged).

Targeting rules (Phase 1 "replies as growth lever"):

* mentions of the project's X account come first,
* target posts younger than 2 hours are preferred,
* authors with 1k-200k followers score best (big enough to matter, small
  enough to notice a reply),
* topic keyword match from project config adds score,
* open threads (``reply_settings: everyone``) score higher.

The feature is double-gated and defaults to OFF:

* env ``DRAPER_X_SEARCH_ENABLED`` must be truthy, AND
* the per-project settings key ``x_search_enabled`` must be truthy.

When either gate is closed the service makes NO HTTP calls at all -- it
does not even construct the X client -- and callers get a clear
"disabled" message.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from integrations.x_api import XSearchClient
from services.bot_heuristics import is_bot_account
from services.reply_guardrails import ReplyGuardrailsService
from services.timeline_provider import (
    NullTimelineProvider,
    XTimelineProvider,
    activity_keys,
)

ENV_FLAG = "DRAPER_X_SEARCH_ENABLED"

SCORE_MENTION = 30.0
SCORE_FRESH_2H = 25.0
SCORE_AUTHOR_FOLLOWERS = 20.0
SCORE_KEYWORD_MATCH = 15.0
SCORE_OPEN_THREAD = 10.0

MIN_AUTHOR_FOLLOWERS = 1_000
MAX_AUTHOR_FOLLOWERS = 200_000

DISABLED_MESSAGE = (
    "X reply-target search is disabled: DRAPER_X_SEARCH_ENABLED={env} and "
    "project x_search_enabled={project}. No HTTP calls were made."
)


def env_flag_enabled(environ=None) -> bool:
    environ = os.environ if environ is None else environ
    return str(environ.get(ENV_FLAG, "")).strip().lower() in ("1", "true", "yes", "on")


def project_flag_enabled(project_manager, project_id: str) -> bool:
    try:
        settings = project_manager.get_project_settings(project_id) or {}
    except Exception:
        return False
    if not isinstance(settings, dict):
        return False
    nested = settings.get("x_search")
    if isinstance(nested, dict) and "enabled" in nested:
        return bool(nested.get("enabled"))
    return bool(settings.get("x_search_enabled", False))


def targeting_enabled(project_manager, project_id: str, environ=None) -> Tuple[bool, str]:
    """Return (enabled, reason). Both gates must be open."""
    env_on = env_flag_enabled(environ)
    project_on = project_flag_enabled(project_manager, project_id)
    if env_on and project_on:
        return True, "enabled"
    return False, DISABLED_MESSAGE.format(
        env="on" if env_on else "off", project="on" if project_on else "off"
    )


def _project_setting(project_manager, project_id: str, key: str, default: Any = None) -> Any:
    try:
        settings = project_manager.get_project_settings(project_id) or {}
    except Exception:
        return default
    if not isinstance(settings, dict):
        return default
    nested = settings.get("x_search")
    if isinstance(nested, dict) and key in nested and nested[key] is not None:
        return nested[key]
    return settings.get(key, default)


def _parse_iso(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def score_target(
    tweet: Dict[str, Any],
    *,
    is_mention: bool = False,
    keywords: Optional[List[str]] = None,
    now: Optional[datetime] = None,
) -> Tuple[float, List[str]]:
    """Score one candidate target; returns (score, human reasons)."""
    score = 0.0
    reasons: List[str] = []

    if is_mention:
        score += SCORE_MENTION
        reasons.append("mention (+30)")

    now = now or datetime.now(timezone.utc)
    created = _parse_iso(tweet.get("created_at", ""))
    if created is not None:
        age = now - created
        if age.total_seconds() <= 0 or age.total_seconds() < 2 * 3600:
            score += SCORE_FRESH_2H
            reasons.append("posted <2h ago (+25)")

    followers = int(tweet.get("author_followers", 0) or 0)
    if MIN_AUTHOR_FOLLOWERS <= followers <= MAX_AUTHOR_FOLLOWERS:
        score += SCORE_AUTHOR_FOLLOWERS
        reasons.append(f"author followers {followers} in 1k-200k (+20)")

    text = (tweet.get("text") or "").lower()
    for keyword in keywords or []:
        keyword = str(keyword).strip().lower()
        if keyword and keyword in text:
            score += SCORE_KEYWORD_MATCH
            reasons.append(f"keyword '{keyword}' (+15)")
            break

    if str(tweet.get("reply_settings", "")).lower() == "everyone":
        score += SCORE_OPEN_THREAD
        reasons.append("open thread (+10)")

    return score, reasons


class ReplyTargetingService:
    """Finds, scores, and stores X reply targets for one project."""

    def __init__(
        self,
        project_manager=None,
        store=None,
        client: Optional[XSearchClient] = None,
        timeline_provider=None,
        guardrails: Optional[ReplyGuardrailsService] = None,
    ):
        self.project_manager = project_manager
        self.store = store or getattr(project_manager, "store", None)
        self._client = client
        self.timeline_provider = timeline_provider
        self.guardrails = guardrails or ReplyGuardrailsService(
            project_manager=project_manager, store=self.store
        )

    def is_enabled(self, project_id: str) -> Tuple[bool, str]:
        return targeting_enabled(self.project_manager, project_id)

    def _client_or_raise(self) -> XSearchClient:
        if self._client is None:
            self._client = XSearchClient()
        if not self._client.is_configured():
            raise ValueError(
                "X search is enabled but X_API_BEARER_TOKEN is not set; no targets can be fetched"
            )
        return self._client

    def find_targets(
        self,
        project_id: str,
        *,
        max_results: int = 25,
        query: Optional[str] = None,
        persist: bool = True,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Search mentions + recent topic search, score, and store targets.

        Returns ``{"enabled": False, ...}`` with a clear message when the
        feature flag or project setting is off -- with zero HTTP calls.
        """
        enabled, reason = self.is_enabled(project_id)
        if not enabled:
            return {
                "enabled": False,
                "message": reason,
                "targets": [],
                "stored": 0,
            }

        now = now or datetime.now(timezone.utc)
        keywords = [
            str(k).strip()
            for k in (
                _project_setting(self.project_manager, project_id, "x_search_keywords")
                or _project_setting(self.project_manager, project_id, "topic_keywords")
                or []
            )
            if str(k).strip()
        ]
        own_handle = (
            str(_project_setting(self.project_manager, project_id, "x_search_own_handle", "") or "")
            .lstrip("@")
            .lower()
        )
        if not own_handle:
            try:
                settings = self.project_manager.get_project_settings(project_id) or {}
                platform = settings.get("platforms", {}).get("twitter", {})
                own_handle = str(platform.get("account_handle", "")).lstrip("@").lower()
            except Exception:
                own_handle = ""

        client = self._client_or_raise()
        candidates: List[Tuple[Dict[str, Any], bool]] = []
        notes: List[str] = []

        user_id = str(
            _project_setting(self.project_manager, project_id, "x_search_user_id", "") or ""
        )
        if user_id:
            mentions = client.get_mentions(user_id, max_results=max_results)
            candidates.extend((tweet, True) for tweet in mentions)
            notes.append(f"mentions: {len(mentions)} fetched")
        else:
            notes.append("mentions skipped: x_search_user_id not configured")

        search_query = query or (" OR ".join(keywords) if keywords else "")
        if search_query:
            results = client.search_recent(search_query, max_results=max_results)
            seen_ids = {tweet["id"] for tweet, _ in candidates}
            candidates.extend((tweet, False) for tweet in results if tweet["id"] not in seen_ids)
            notes.append(f"search: {len(results)} fetched")
        else:
            notes.append("search skipped: no x_search_keywords configured")

        config = self.guardrails.resolve_config(project_id)
        skipped: List[Dict[str, Any]] = []
        live_keys = self._live_activity_keys(project_id, now=now, config=config)
        db_keys = self._db_activity_keys(project_id, now=now, config=config)

        targets: List[Dict[str, Any]] = []
        for tweet, is_mention in candidates:
            handle = str(tweet.get("author_username", "")).lower()
            if own_handle and handle == own_handle:
                continue  # never target our own posts
            skip_reason = self._guardrail_skip_reason(
                tweet,
                config=config,
                now=now,
                live_keys=live_keys,
                db_keys=db_keys,
            )
            if skip_reason:
                skipped.append(
                    {
                        "target_url": tweet.get("url", ""),
                        "author_handle": tweet.get("author_username", ""),
                        "reason": skip_reason,
                    }
                )
                continue
            score, reasons = score_target(tweet, is_mention=is_mention, keywords=keywords, now=now)
            metrics = tweet.get("metrics") or {}
            reply_count = tweet.get("reply_count")
            if reply_count is None:
                reply_count = metrics.get("reply_count", 0)
            targets.append(
                {
                    "target_url": tweet.get("url", ""),
                    "target_post_id": tweet.get("id", ""),
                    "platform": "twitter",
                    "author_handle": tweet.get("author_username", ""),
                    "author_followers": tweet.get("author_followers", 0),
                    "author_following": tweet.get("author_following", 0),
                    "author_bio": tweet.get("author_bio") or tweet.get("author_description") or "",
                    "target_text": (tweet.get("text") or "")[:280],
                    "created_at": tweet.get("created_at", ""),
                    "reply_count": int(reply_count or 0),
                    "score": score,
                    "score_reasons": reasons,
                    "is_mention": is_mention,
                    "reply_settings": tweet.get("reply_settings", ""),
                }
            )
        targets.sort(key=lambda t: t["score"], reverse=True)

        stored = 0
        if persist and self.store is not None:
            for target in targets:
                if not target["target_url"]:
                    continue
                if self.store.find_reply_target_by_url(project_id, target["target_url"]):
                    continue
                self.store.save_reply_target_record(
                    {
                        "project_id": project_id,
                        "source": "x_search" if not target["is_mention"] else "x_mentions",
                        "platform": "twitter",
                        "target_url": target["target_url"],
                        "target_post_id": target["target_post_id"],
                        "author_handle": target["author_handle"],
                        "status": "new",
                        "score": target["score"],
                        "target_text": target["target_text"],
                        "score_reasons": target["score_reasons"],
                        "created_at_target": target.get("created_at"),
                        "reply_count": target.get("reply_count"),
                    }
                )
                stored += 1

        return {
            "enabled": True,
            "project_id": project_id,
            "targets": targets,
            "stored": stored,
            "skipped": skipped,
            "notes": notes,
        }

    def _guardrail_skip_reason(
        self,
        tweet: Dict[str, Any],
        *,
        config: Dict[str, Any],
        now: datetime,
        live_keys: Dict[str, set],
        db_keys: Dict[str, set],
    ) -> str:
        created = _parse_iso(tweet.get("created_at", ""))
        max_age = float(config.get("max_target_age_hours", 3) or 0)
        if created is not None and max_age > 0:
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age_hours = (now - created).total_seconds() / 3600.0
            if age_hours > max_age:
                return f"target_too_old:{age_hours:.1f}h>{max_age}h"

        metrics = tweet.get("metrics") or {}
        reply_count = tweet.get("reply_count")
        if reply_count is None:
            reply_count = metrics.get("reply_count", 0)
        max_replies = int(config.get("max_target_replies", 100) or 0)
        if max_replies > 0 and int(reply_count or 0) > max_replies:
            return f"target_overcrowded:{reply_count}>{max_replies}"

        bot_cfg = config.get("bot_heuristics")
        flagged, signals = is_bot_account(tweet, bot_cfg if isinstance(bot_cfg, dict) else None)
        if flagged:
            return "bot_account:" + ",".join(signals[:3])

        url = str(tweet.get("url") or "")
        post_id = str(tweet.get("id") or "")
        # 48h timeline dedupe is per target tweet (URL/id). Per-author pacing
        # stays on the rolling daily/weekly caps so multi-day conversations
        # are not starved by a blanket author skip.
        for source, keys in (("live", live_keys), ("db", db_keys)):
            if url and url in keys.get("urls", set()):
                return f"timeline_duplicate:{source}:url"
            if post_id and post_id in keys.get("ids", set()):
                return f"timeline_duplicate:{source}:id"
        return ""

    def _live_activity_keys(
        self, project_id: str, *, now: datetime, config: Dict[str, Any]
    ) -> Dict[str, set]:
        hours = int(config.get("timeline_dedupe_hours", 48) or 48)
        provider = self.timeline_provider
        if provider is None:
            user_id = str(
                _project_setting(self.project_manager, project_id, "x_search_user_id", "") or ""
            )
            client = self._client
            configured = False
            checker = getattr(client, "is_configured", None) if client is not None else None
            if callable(checker):
                configured = checker() is True
            if client is not None and user_id and configured:
                provider = XTimelineProvider(client=client, user_id=user_id)
            else:
                provider = NullTimelineProvider()
        configured = True
        checker = getattr(provider, "is_configured", None)
        if callable(checker):
            configured = bool(checker())
        if not configured:
            return {"urls": set(), "authors": set(), "ids": set()}
        try:
            items = provider.recent_activity(hours=hours, now=now) or []
        except Exception:
            items = []
        return activity_keys(items)

    def _db_activity_keys(
        self, project_id: str, *, now: datetime, config: Dict[str, Any]
    ) -> Dict[str, set]:
        hours = int(config.get("timeline_dedupe_hours", 48) or 48)
        cutoff = now - timedelta(hours=hours)
        items: List[Dict[str, Any]] = []
        if self.store is None:
            return activity_keys(items)
        try:
            for record in self.store.list_review_records(project_id=project_id) or []:
                post = record.get("post_data") or {}
                stamp = record.get("created_at") or record.get("scheduled_at")
                parsed = _parse_iso(str(stamp or ""))
                if parsed is not None:
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    if parsed < cutoff:
                        continue
                items.append(
                    {
                        "target_url": post.get("reply_to_url") or "",
                        "author_handle": post.get("reply_target_author") or "",
                        "id": post.get("reply_to_post_id") or "",
                    }
                )
        except Exception:
            pass
        try:
            for target in self.store.list_reply_target_records(project_id=project_id) or []:
                stamp = target.get("created_at")
                parsed = _parse_iso(str(stamp or ""))
                if parsed is not None:
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    if parsed < cutoff:
                        continue
                if str(target.get("status") or "") in {"replied", "used", "skipped"}:
                    items.append(target)
        except Exception:
            pass
        return activity_keys(items)


__all__ = [
    "ReplyTargetingService",
    "env_flag_enabled",
    "project_flag_enabled",
    "score_target",
    "targeting_enabled",
    "ENV_FLAG",
]
