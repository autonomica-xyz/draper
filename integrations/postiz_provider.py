#!/usr/bin/env python3
"""
Postiz Publishing Provider
Implements PublishingProvider for the Postiz public API (self-hosted).

Postiz (https://docs.postiz.com) is a self-hosted social scheduler. This
module contains only the HTTP client and the payload/status/analytics
mapping; configuration resolution (env flags, per-project settings,
dedicated-instance isolation, cross-brand channel checks) lives in
``services/postiz_service.py``.

API facts this implementation relies on (public API v1):

* Base URL: ``{POSTIZ_URL}/api/public/v1``
* Auth header: ``Authorization: <api-key>`` -- the RAW key, no ``Bearer``
  prefix.
* ``GET /is-connected`` -> ``{"connected": true}``
* ``GET /integrations[?group=<customerId>]`` -> channel list
* ``POST /posts`` -> create a scheduled/draft/now post (rate limited per
  hour by the instance's API_LIMIT setting).
* ``GET /posts?startDate=&endDate=[&customer=]`` -> posts with
  ``state`` QUEUE|PUBLISHED|ERROR|DRAFT and ``releaseURL``.
* ``DELETE /posts/{id}`` (404 = already deleted)
* ``GET /analytics/post/{postId}?date=<days>`` -> per-label series
  (Likes / Comments / Impressions / ...).
* Postiz CANNOT reply to third-party posts. Follow-up comments on our own
  post are expressed as extra ``value`` items on the SAME post.
"""

from __future__ import annotations

import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .publishing_provider import (
    PublishErrorCode,
    PublishRequest,
    PublishResult,
    PublishingProvider,
    SocialAccount,
)

# Postiz provider identifier -> Draper platform name.
POSTIZ_IDENTIFIER_TO_PLATFORM = {
    "x": "twitter",
    "twitter": "twitter",
    "linkedin": "linkedin",
    "linkedin-page": "linkedin",
    "facebook": "facebook",
    "instagram": "instagram",
    "instagram-standalone": "instagram",
    "threads": "threads",
    "bluesky": "bluesky",
    "mastodon": "mastodon",
    "youtube": "youtube",
    "tiktok": "tiktok",
    "reddit": "reddit",
    "lemmy": "lemmy",
    "discord": "discord",
    "slack": "slack",
    "telegram": "telegram",
    "pinterest": "pinterest",
    "gmb": "gmb",
}

# Draper platform -> canonical Postiz identifier used in settings.__type.
PLATFORM_TO_POSTIZ_IDENTIFIER = {
    "twitter": "x",
    "linkedin": "linkedin",
    "facebook": "facebook",
    "instagram": "instagram",
    "threads": "threads",
    "bluesky": "bluesky",
    "mastodon": "mastodon",
    "youtube": "youtube",
    "tiktok": "tiktok",
    "reddit": "reddit",
    "lemmy": "lemmy",
    "discord": "discord",
    "slack": "slack",
    "telegram": "telegram",
    "pinterest": "pinterest",
    "gmb": "gmb",
}

# Provider identifiers whose posts REQUIRE extra settings beyond __type.
# Values are the missing-setting descriptions used in clear errors; we
# never invent required fields on the caller's behalf. (Reddit's title
# lives inside subreddit[0].value and is checked by the shape validator.)
REQUIRED_PROVIDER_SETTINGS: Dict[str, Tuple[str, ...]] = {
    "reddit": ("subreddit",),
    "youtube": ("title", "type"),
    "pinterest": ("board",),
    "discord": ("channel",),
}

DISABLED_MESSAGE = "Postiz publisher disabled (DRAPER_POSTIZ_ENABLED / project postiz_enabled)"

# Postiz post states (GET /posts -> state).
STATE_QUEUE = "QUEUE"
STATE_PUBLISHED = "PUBLISHED"
STATE_ERROR = "ERROR"
STATE_DRAFT = "DRAFT"

# Analytics labels -> normalized metric names. Unknown labels are kept
# (lowercased) so new Postiz labels still surface in metrics.
ANALYTICS_LABEL_MAP = {
    "likes": "likes",
    "comments": "comments",
    "shares": "shares",
    "retweets": "shares",
    "impressions": "impressions",
    "views": "views",
}


class PostizAPIError(Exception):
    """HTTP-level failure talking to the Postiz public API.

    ``status`` carries the HTTP status code when available. Error messages
    never include the API key.
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def normalize_base_url(base_url: str) -> str:
    """Normalize a Postiz instance URL to the public API base.

    Accepts either the instance root (``https://postiz.example.com``) or a
    URL that already includes the API prefix.
    """
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/api/public/v1"):
        return url
    return f"{url}/api/public/v1"


def read_api_key_from_env(environ=None) -> str:
    """Resolve the Postiz API key from POSTIZ_API_KEY / POSTIZ_API_KEY_FILE.

    Never logs or returns anything but the key itself; file contents are
    stripped. Returns "" when unconfigured.
    """
    environ = os.environ if environ is None else environ
    key = str(environ.get("POSTIZ_API_KEY", "") or "").strip()
    if key:
        return key
    key_file = str(environ.get("POSTIZ_API_KEY_FILE", "") or "").strip()
    if key_file:
        try:
            return Path(key_file).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


def validate_provider_settings(identifier: str, settings: Dict[str, Any]) -> List[str]:
    """Return human-readable missing-setting errors for a provider type.

    Never mutates or fills in settings: if a provider requires fields that
    are missing, the caller must fail before calling the API.
    """
    settings = settings if isinstance(settings, dict) else {}
    missing: List[str] = []
    required = REQUIRED_PROVIDER_SETTINGS.get(identifier or "", ())
    for field in required:
        value = settings.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(field)
    if identifier == "reddit" and not missing:
        # Full shape check: subreddit must be a non-empty list of
        # {"value": {"subreddit": ..., "title": ...}} entries.
        subreddits = settings.get("subreddit")
        value = None
        if isinstance(subreddits, list) and subreddits:
            first = subreddits[0]
            value = first.get("value") if isinstance(first, dict) else None
        if not (isinstance(value, dict) and str(value.get("subreddit") or "").strip()):
            missing.append(
                "subreddit (expected list: "
                '[{"value": {"subreddit": "name", "title": "...", '
                '"type": "self", "url": "", "is_flair_required": false, '
                '"flair": null}}])'
            )
        elif not str(value.get("title") or "").strip():
            missing.append("subreddit[0].value.title")
    return missing


class PostizClient:
    """Thin HTTP client for the Postiz public API.

    - Raw-key auth header (NO Bearer prefix).
    - Timeouts on every request.
    - Retries with exponential backoff on 5xx / 429 / connection errors.
    - Never logs or embeds the API key in error messages.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
    ):
        self.base_url = normalize_base_url(base_url)
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = backoff_base

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self) -> Dict[str, str]:
        # Postiz public API expects the RAW key: "Authorization: <key>".
        return {
            "Authorization": self.api_key,
            "Content-Type": "application/json",
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Any]:
        """Perform one (retried) API call. Returns (status, decoded body).

        Raises :class:`PostizAPIError` after the final retry on connection
        errors or when the server keeps returning 5xx.
        """
        if not self.configured:
            raise PostizAPIError("Postiz client is not configured (base_url/api_key)")
        url = f"{self.base_url}{path}"
        last_error: Optional[str] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = requests.request(
                    method,
                    url,
                    headers=self._headers(),
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                )
            except requests.exceptions.RequestException as exc:
                last_error = f"Postiz request failed: {exc.__class__.__name__}"
                if attempt < self.max_retries:
                    time.sleep(self._backoff(attempt))
                    continue
                raise PostizAPIError(last_error) from exc

            status = response.status_code
            if status < 400:
                try:
                    return status, response.json()
                except ValueError:
                    return status, response.text

            if status == 429 or 500 <= status < 600:
                last_error = f"Postiz API error: HTTP {status}"
                if attempt < self.max_retries:
                    time.sleep(self._backoff(attempt))
                    continue
                raise PostizAPIError(last_error, status=status)

            # Non-retryable client error: include a trimmed body for context.
            detail = ""
            try:
                detail = str(response.json())[:300]
            except ValueError:
                detail = (response.text or "")[:300]
            raise PostizAPIError(f"Postiz API error: HTTP {status} - {detail}", status=status)
        raise PostizAPIError(last_error or "Postiz API error: retries exhausted")

    def _backoff(self, attempt: int) -> float:
        return self.backoff_base * (2**attempt) + random.uniform(0, 0.1)

    # -- Endpoint helpers ----------------------------------------------------

    def ping(self) -> bool:
        """GET /is-connected -> True when the instance reports connected."""
        _, data = self.request("GET", "/is-connected")
        if isinstance(data, dict):
            return bool(data.get("connected"))
        return False

    def list_integrations(self, customer_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """GET /integrations (optionally filtered to a customer group)."""
        params: Dict[str, Any] = {}
        if customer_id:
            params["group"] = customer_id
        _, data = self.request("GET", "/integrations", params=params or None)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("integrations", "items", "results"):
                if isinstance(data.get(key), list):
                    return data[key]
        return []

    def create_post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POST /posts. Returns the decoded response body."""
        _, data = self.request("POST", "/posts", json_body=payload)
        return data

    def list_posts(
        self,
        *,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        customer_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """GET /posts within a UTC window (defaults: -45d .. +7d)."""
        now = datetime.now(timezone.utc)
        start = start or (now - timedelta(days=45))
        end = end or (now + timedelta(days=7))
        params: Dict[str, Any] = {
            "startDate": _iso(start),
            "endDate": _iso(end),
        }
        if customer_id:
            params["customer"] = customer_id
        _, data = self.request("GET", "/posts", params=params)
        if isinstance(data, dict) and isinstance(data.get("posts"), list):
            return data["posts"]
        if isinstance(data, list):
            return data
        return []

    def delete_post(self, post_id: str) -> bool:
        """DELETE /posts/{id}. A 404 counts as success (already deleted)."""
        try:
            self.request("DELETE", f"/posts/{post_id}")
            return True
        except PostizAPIError as exc:
            if exc.status == 404:
                return True
            raise

    def post_analytics(self, post_id: str, days: int = 14) -> List[Dict[str, Any]]:
        """GET /analytics/post/{postId}?date=<days> -> raw label series."""
        _, data = self.request("GET", f"/analytics/post/{post_id}", params={"date": int(days)})
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("analytics"), list):
            return data["analytics"]
        return []

    def integration_analytics(self, integration_id: str, days: int = 14) -> List[Dict[str, Any]]:
        """GET /analytics/{integrationId}?date=<days> -> channel series."""
        _, data = self.request("GET", f"/analytics/{integration_id}", params={"date": int(days)})
        if isinstance(data, list):
            return data
        return []


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def normalize_post_metrics(series: List[Dict[str, Any]]) -> Dict[str, int]:
    """Map the /analytics label series into flat metric totals.

    Labels are matched case-insensitively (Likes/Comments/Shares/
    Impressions/Views); totals are the sum of each series' data points.
    """
    metrics: Dict[str, int] = {}
    for entry in series or []:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip().lower()
        if not label:
            continue
        total = 0
        for point in entry.get("data") or []:
            if isinstance(point, dict):
                try:
                    total += int(point.get("total") or 0)
                except (TypeError, ValueError):
                    continue
        name = ANALYTICS_LABEL_MAP.get(label, label)
        metrics[name] = metrics.get(name, 0) + total
    return metrics


def build_post_payload(
    *,
    integration_id: str,
    content: str,
    settings: Dict[str, Any],
    post_type: str,
    date: Optional[str] = None,
    follow_up_items: Optional[List[str]] = None,
    media_urls: Optional[List[str]] = None,
    short_link: bool = False,
    tags: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build the POST /posts body.

    ``value`` carries one item per thread part: the first is the post
    itself, each extra item is a follow-up comment / thread part on our
    OWN post (Postiz has no third-party reply support).
    """
    value: List[Dict[str, Any]] = [
        {"content": content, "image": [str(url) for url in (media_urls or [])]}
    ]
    for extra in follow_up_items or []:
        extra = str(extra or "").strip()
        if extra:
            value.append({"content": extra, "image": []})

    payload: Dict[str, Any] = {
        "type": post_type,
        "shortLink": bool(short_link),
        "tags": list(tags or []),
        "posts": [
            {
                "integration": {"id": integration_id},
                "value": value,
                "settings": settings,
            }
        ],
    }
    if post_type == "schedule":
        if not date:
            raise PostizAPIError("Postiz schedule posts require a UTC date")
        payload["date"] = date
    return payload


def extract_post_ids(response: Any) -> List[str]:
    """Best-effort extraction of created post ids from a POST /posts body.

    The public API response shape has varied across releases; handle the
    known shapes: {"id": ...}, {"posts": [{"id": ...}]}, {"group": ...}.
    """
    ids: List[str] = []
    if not isinstance(response, dict):
        return ids
    if response.get("id"):
        ids.append(str(response["id"]))
    for entry in response.get("posts") or []:
        if isinstance(entry, dict) and entry.get("id"):
            ids.append(str(entry["id"]))
    return ids


class PostizProvider(PublishingProvider):
    """Postiz implementation of the PublishingProvider interface.

    The provider is configuration-driven: the base URL, key, and the
    per-project channel mapping are injected by
    ``services.postiz_service`` (or tests). It is OFF unless ``enabled``
    is True -- every publish on a disabled provider returns a clean
    ``NOT_CONFIGURED`` result and makes NO HTTP call.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        channels: Optional[Dict[str, Dict[str, Any]]] = None,
        customer_id: Optional[str] = None,
        enabled: Optional[bool] = None,
        client: Optional[PostizClient] = None,
    ):
        self.base_url = base_url or os.environ.get("POSTIZ_URL", "")
        self.api_key = api_key if api_key is not None else read_api_key_from_env()
        self.channels = dict(channels or {})
        self.customer_id = customer_id or ""
        # Off by default: explicit opt-in via the resolved config (which
        # already ANDs the global env flag and the per-project flag).
        self.enabled = bool(env_flag_enabled()) if enabled is None else bool(enabled)
        self._client = client
        self._integrations_cache: Optional[List[Dict[str, Any]]] = None

    @property
    def client(self) -> PostizClient:
        if self._client is None:
            self._client = PostizClient(self.base_url, self.api_key)
        return self._client

    def get_name(self) -> str:
        return "postiz"

    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url and self.api_key)

    # -- Accounts ------------------------------------------------------------

    def list_integrations(self, *, refresh: bool = False) -> List[Dict[str, Any]]:
        if self._integrations_cache is None or refresh:
            self._integrations_cache = self.client.list_integrations(self.customer_id or None)
        return self._integrations_cache

    def get_accounts(self) -> List[SocialAccount]:
        """Map Postiz integrations to SocialAccount records."""
        accounts: List[SocialAccount] = []
        for integration in self.list_integrations():
            identifier = str(integration.get("identifier") or "").lower()
            platform = POSTIZ_IDENTIFIER_TO_PLATFORM.get(identifier, identifier or "unknown")
            integration_id = str(integration.get("id") or "")
            name = integration.get("name") or platform
            accounts.append(
                SocialAccount(
                    account_id=f"postiz_{integration_id}",
                    platform=platform,
                    handle=identifier,
                    display_name=str(name),
                    provider="postiz",
                    enabled=not bool(integration.get("disabled")),
                )
            )
        return accounts

    def _identifier_for(self, integration_id: str, mapping: Dict[str, Any]) -> str:
        """Resolve the provider identifier used for settings.__type."""
        identifier = str(mapping.get("identifier") or "").strip()
        if identifier:
            return identifier
        for integration in self.list_integrations():
            if str(integration.get("id")) == str(integration_id):
                return str(integration.get("identifier") or "").lower()
        return ""

    # -- Payload building ----------------------------------------------------

    def resolve_channel(self, platform: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Return (mapping, error) for a Draper platform name."""
        mapping = self.channels.get((platform or "").lower())
        if not isinstance(mapping, dict) or not mapping.get("integration_id"):
            return None, (
                f"No Postiz channel mapping for platform '{platform}' "
                "(configure postiz_channels via MCP postiz_set_channel_mapping)"
            )
        if mapping.get("enabled") is False:
            return None, f"Postiz channel mapping for platform '{platform}' is disabled"
        return mapping, None

    def build_payload(
        self,
        request: PublishRequest,
        mapping: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build the exact POST /posts body for a request (pure, no HTTP
        except identifier resolution via the integrations cache)."""
        integration_id = str(mapping.get("integration_id") or "")
        identifier = self._identifier_for(integration_id, mapping)
        if not identifier:
            raise PostizAPIError(
                f"Cannot determine the Postiz provider identifier for integration "
                f"{integration_id}; add 'identifier' to the channel mapping or "
                "check the integration still exists"
            )

        merged: Dict[str, Any] = dict(mapping.get("settings") or {})
        if isinstance(request.provider_settings, dict):
            merged.update(request.provider_settings)
        # __type always pins to the channel's provider identifier.
        merged["__type"] = identifier

        missing = validate_provider_settings(identifier, merged)
        if missing:
            raise PostizAPIError(
                f"Postiz '{identifier}' post is missing required settings: " + ", ".join(missing)
            )

        if request.scheduled_at:
            post_type = "schedule"
            date = _iso(request.scheduled_at)
        elif request.as_draft:
            post_type = "draft"
            date = None
        elif request.auto_publish:
            # "now" is only ever used on explicit request (auto_publish=True
            # with as_draft=False); the default path is draft/schedule.
            post_type = "now"
            date = None
        else:
            post_type = "draft"
            date = None

        return build_post_payload(
            integration_id=integration_id,
            content=request.content,
            settings=merged,
            post_type=post_type,
            date=date,
            follow_up_items=request.follow_up_items,
            media_urls=request.media_urls,
        )

    # -- Publish -------------------------------------------------------------

    def publish(self, request: PublishRequest) -> PublishResult:
        """Schedule/draft a post via POST /posts.

        Refuses (before ANY HTTP call):
        - disabled provider (clean NOT_CONFIGURED result),
        - third-party replies (Postiz cannot reply outside our own posts),
        - unmapped/disabled channels,
        - incomplete provider settings.
        """
        if not self.enabled:
            return PublishResult(
                success=False,
                error=DISABLED_MESSAGE,
                provider=self.get_name(),
                error_code=PublishErrorCode.NOT_CONFIGURED,
            )
        if not self.base_url or not self.api_key:
            return PublishResult(
                success=False,
                error="Postiz is not configured (POSTIZ_URL / API key)",
                provider=self.get_name(),
                error_code=PublishErrorCode.NOT_CONFIGURED,
            )
        if request.reply_to_url or request.reply_to_post_id:
            return PublishResult(
                success=False,
                error=(
                    "Postiz cannot reply to third-party posts; only follow-up "
                    "comments on our own posts (extra thread items) are supported"
                ),
                provider=self.get_name(),
                error_code=PublishErrorCode.UNSUPPORTED,
            )

        mapping, error = self.resolve_channel(request.platform)
        if mapping is None:
            return PublishResult(
                success=False,
                error=error,
                provider=self.get_name(),
                error_code=PublishErrorCode.INVALID_ACCOUNT,
            )

        try:
            payload = self.build_payload(request, mapping)
        except PostizAPIError as exc:
            return PublishResult(
                success=False,
                error=str(exc),
                provider=self.get_name(),
                error_code=PublishErrorCode.INVALID_SETTINGS,
            )

        try:
            data = self.client.create_post(payload)
        except PostizAPIError as exc:
            return self._http_error_result(exc)

        post_ids = extract_post_ids(data)
        post_id = post_ids[0] if post_ids else None
        scheduled = payload["type"] == "schedule"
        return PublishResult(
            success=True,
            post_id=post_id,
            # draft_id mirrors post_id so the review workflow's existing
            # provider-id field stores the Postiz post id unchanged.
            draft_id=post_id,
            url=_release_url(data) if scheduled else None,
            provider=self.get_name(),
            scheduled=scheduled,
        )

    def _http_error_result(self, exc: PostizAPIError) -> PublishResult:
        error_code = PublishErrorCode.PROVIDER_ERROR
        if exc.status == 429:
            error_code = PublishErrorCode.RATE_LIMITED
        elif exc.status in (401, 403):
            error_code = PublishErrorCode.AUTH_FAILED
        return PublishResult(
            success=False,
            error=str(exc),
            provider=self.get_name(),
            error_code=error_code,
        )

    # -- Status / delete / analytics ------------------------------------------

    def fetch_post(
        self,
        post_id: str,
        *,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find one Postiz post by id within a UTC window (or None)."""
        for post in self.client.list_posts(start=start, end=end):
            if str(post.get("id")) == str(post_id):
                return post
        return None

    def delete_post(self, post_id: str) -> bool:
        """Delete a Postiz post; 404 counts as already deleted."""
        return self.client.delete_post(post_id)

    def fetch_post_metrics(self, post_id: str, days: int = 14) -> Dict[str, int]:
        """Normalized per-post metrics (likes/comments/shares/impressions)."""
        return normalize_post_metrics(self.client.post_analytics(post_id, days=days))

    def ping(self) -> bool:
        return self.client.ping()

    # -- PublishingProvider analytics ------------------------------------------

    def get_analytics(self, account_id: Optional[str] = None) -> Dict:
        """Aggregate per-post metrics for one integration account."""
        integration_id = (account_id or "").replace("postiz_", "")
        posts = self.client.list_posts()
        if integration_id:
            posts = [
                p
                for p in posts
                if str((p.get("integration") or {}).get("id", "")) == integration_id
            ]
        totals = {"likes": 0, "comments": 0, "shares": 0, "impressions": 0}
        for post in posts:
            if not post.get("id"):
                continue
            try:
                metrics = self.fetch_post_metrics(str(post["id"]))
            except PostizAPIError:
                continue
            for key in totals:
                totals[key] += int(metrics.get(key, 0) or 0)
        engagement = totals["likes"] + totals["comments"] + totals["shares"]
        return {
            "provider": "postiz",
            "total_posts": len(posts),
            **totals,
            "total_engagement": engagement,
            "posts": posts,
        }


def _release_url(data: Any) -> Optional[str]:
    if isinstance(data, dict):
        url = data.get("releaseURL") or data.get("release_url")
        if url:
            return str(url)
        for entry in data.get("posts") or []:
            if isinstance(entry, dict) and entry.get("releaseURL"):
                return str(entry["releaseURL"])
    return None


def env_flag_enabled(environ=None) -> bool:
    """DRAPER_POSTIZ_ENABLED gate (default off)."""
    environ = os.environ if environ is None else environ
    return str(environ.get("DRAPER_POSTIZ_ENABLED", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


__all__ = [
    "ANALYTICS_LABEL_MAP",
    "DISABLED_MESSAGE",
    "POSTIZ_IDENTIFIER_TO_PLATFORM",
    "PLATFORM_TO_POSTIZ_IDENTIFIER",
    "REQUIRED_PROVIDER_SETTINGS",
    "PostizAPIError",
    "PostizClient",
    "PostizProvider",
    "build_post_payload",
    "env_flag_enabled",
    "extract_post_ids",
    "normalize_base_url",
    "normalize_post_metrics",
    "read_api_key_from_env",
    "validate_provider_settings",
]
