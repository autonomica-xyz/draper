#!/usr/bin/env python3
"""
Publishing Provider Abstraction
Allows swapping between Typefully, Late API, or other platforms
"""

from abc import ABC, abstractmethod
from enum import Enum
from typing import Dict, List, Optional
from dataclasses import dataclass
from datetime import datetime


@dataclass
class SocialAccount:
    """Represents a connected social media account"""

    account_id: str
    platform: str  # "twitter", "linkedin", "instagram", etc.
    handle: str
    display_name: str
    provider: str  # "typefully", "late", etc.
    enabled: bool = True


@dataclass
class PublishRequest:
    """Request to publish content"""

    content: str
    platform: str
    account_id: Optional[str] = None
    content_type: str = ""  # "thread", "story_post", etc.
    scheduled_at: Optional[datetime] = None
    media_urls: List[str] = None
    as_draft: bool = True
    auto_publish: bool = False
    schedule_next_slot: bool = False
    # Origin context (used by nostr sign-now-publish-later to link the
    # signing request back to the review record).
    review_id: Optional[str] = None
    project_id: Optional[str] = None
    # Reply context (content_type == "reply"): Typefully v2 accepts a
    # platform-level ``settings.reply_to_url`` / ``settings.reply_to_id``
    # that pins the draft to the target post's conversation.
    # Postiz cannot reply to third-party posts at all; requests carrying
    # these fields are refused by the Postiz provider before any HTTP call.
    reply_to_url: Optional[str] = None
    reply_to_post_id: Optional[str] = None
    # Quote context (content_type == "quote"): Typefully v2 accepts
    # ``posts[].quote_post_url`` on the X platform payload.
    quote_post_url: Optional[str] = None
    # Postiz extras: follow-up comments / thread parts on our OWN post are
    # sent as extra ``value`` items; ``provider_settings`` carries optional
    # per-request overrides merged over the channel-mapping defaults
    # (e.g. subreddit/title for reddit, board for pinterest).
    follow_up_items: Optional[List[str]] = None
    provider_settings: Optional[Dict] = None


class PublishStatus(str, Enum):
    """Stable result states for publishing operations."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


class PublishErrorCode(str, Enum):
    """Machine-readable publish failure categories."""

    NOT_CONFIGURED = "not_configured"
    INVALID_ACCOUNT = "invalid_account"
    ACCOUNT_NOT_FOUND = "account_not_found"
    PROVIDER_ERROR = "provider_error"
    RATE_LIMITED = "rate_limited"
    AUTH_FAILED = "auth_failed"
    SIGNING_REQUIRED = "signing_required"
    # Policy refusal (guardrails / cross-brand channel reuse) -- the request
    # was well formed but blocked before any provider call.
    GUARDRAIL_BLOCKED = "guardrail_blocked"
    GATE_BLOCKED = "gate_blocked"
    # Typefully/X policy: reply drafts can be created, but scheduling or
    # publishing replies via the API is blocked.
    REPLY_PUBLISH_BLOCKED = "reply_publish_blocked"
    # Feature cannot handle this request shape at all (e.g. Postiz has no
    # third-party reply support).
    UNSUPPORTED = "unsupported"
    # Per-post provider settings are incomplete (e.g. reddit subreddit/title,
    # pinterest board) -- fail before the API call instead of inventing
    # required fields.
    INVALID_SETTINGS = "invalid_settings"
    UNKNOWN = "unknown"


@dataclass
class PublishResult:
    """Result of publish operation"""

    success: bool
    post_id: Optional[str] = None
    draft_id: Optional[str] = None
    url: Optional[str] = None
    error: Optional[str] = None
    provider: str = "unknown"
    scheduled: bool = False
    status: Optional[PublishStatus] = None
    error_code: Optional[PublishErrorCode] = None

    def __post_init__(self) -> None:
        if self.status is None:
            self.status = PublishStatus.SUCCEEDED if self.success else PublishStatus.FAILED
        elif isinstance(self.status, str):
            self.status = PublishStatus(self.status)
        if self.error_code is not None and isinstance(self.error_code, str):
            self.error_code = PublishErrorCode(self.error_code)


class PublishingProvider(ABC):
    """Abstract base for publishing providers"""

    @abstractmethod
    def get_name(self) -> str:
        """Provider name (e.g., 'typefully', 'late')"""
        pass

    @abstractmethod
    def is_configured(self) -> bool:
        """Check if provider has valid credentials"""
        pass

    @abstractmethod
    def get_accounts(self) -> List[SocialAccount]:
        """Fetch connected social accounts"""
        pass

    @abstractmethod
    def publish(self, request: PublishRequest) -> PublishResult:
        """Publish content to a platform"""
        pass

    @abstractmethod
    def get_analytics(self, account_id: Optional[str] = None) -> Dict:
        """Fetch analytics data"""
        pass


class PublishingManager:
    """Manages multiple publishing providers"""

    def __init__(self):
        self.providers: Dict[str, PublishingProvider] = {}
        self._primary_provider: Optional[str] = None

    def register_provider(self, provider: PublishingProvider, primary: bool = False):
        """Register a publishing provider"""
        name = provider.get_name()
        self.providers[name] = provider

        if primary or not self._primary_provider:
            self._primary_provider = name

    def get_provider(self, name: Optional[str] = None) -> Optional[PublishingProvider]:
        """Get provider by name, or primary if not specified"""
        if name:
            return self.providers.get(name)

        if self._primary_provider:
            provider = self.providers.get(self._primary_provider)
            if provider and provider.is_configured():
                return provider

        # Return first configured provider
        for provider in self.providers.values():
            if provider.is_configured():
                return provider

        return None

    def get_all_accounts(self) -> List[SocialAccount]:
        """Get accounts from all configured providers"""
        accounts = []
        for provider in self.providers.values():
            if provider.is_configured():
                try:
                    accounts.extend(provider.get_accounts())
                except Exception as e:
                    print(f"⚠️  Error fetching accounts from {provider.get_name()}: {e}")
        return accounts

    def publish(
        self, request: PublishRequest, provider_name: Optional[str] = None
    ) -> PublishResult:
        """Publish using specified or primary provider"""
        provider = self.get_provider(provider_name)

        if not provider:
            return PublishResult(
                success=False,
                error="No configured publishing provider available",
                error_code=PublishErrorCode.NOT_CONFIGURED,
            )

        if not provider.is_configured():
            return PublishResult(
                success=False,
                error=f"Provider {provider.get_name()} is not configured",
                provider=provider.get_name(),
                error_code=PublishErrorCode.NOT_CONFIGURED,
            )

        return provider.publish(request)
