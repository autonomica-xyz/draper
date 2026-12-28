"""X (Twitter) API v2 client for reply-target ingestion.

Thin, read-only wrapper over:

* ``GET /2/tweets/search/recent`` -- recent search
* ``GET /2/users/{id}/mentions`` -- user mentions timeline
* ``GET /2/tweets/search/recent?query=conversation_id:...`` -- conversation
  fetch

The bearer token is read from the ``X_API_BEARER_TOKEN`` environment
variable only (never from project files or arguments).

This module performs no feature-flag checks and makes no HTTP calls at
import time; gating lives in ``services.reply_targeting`` which refuses
to construct or call this client unless BOTH the
``DRAPER_X_SEARCH_ENABLED`` env flag and the per-project
``x_search_enabled`` setting are enabled.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import requests

BASE_URL = "https://api.x.com/2"

_TWEET_FIELDS = (
    "id,text,created_at,author_id,conversation_id,reply_settings,public_metrics,"
    "referenced_tweets,in_reply_to_user_id"
)
_USER_FIELDS = "id,username,name,description,public_metrics"
_EXPANSIONS = "author_id"
_TIMELINE_EXPANSIONS = (
    "author_id,in_reply_to_user_id,referenced_tweets.id,referenced_tweets.id.author_id"
)
_MEDIA_FIELDS = "url"


class XApiError(Exception):
    """X API request failed (network or non-2xx)."""


def _normalize_tweets(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten an X v2 payload (tweets + expanded users) into target dicts."""
    includes = payload.get("includes") or {}
    users = {str(user.get("id")): user for user in (includes.get("users") or [])}
    referenced = {
        str(item.get("id")): item for item in (includes.get("tweets") or []) if item.get("id")
    }
    tweets = []
    for tweet in payload.get("data") or []:
        author = users.get(str(tweet.get("author_id")), {})
        author_metrics = author.get("public_metrics") or {}
        replied_to_id = ""
        quoted_id = ""
        for ref in tweet.get("referenced_tweets") or []:
            ref_type = str(ref.get("type") or "")
            ref_id = str(ref.get("id") or "")
            if ref_type == "replied_to" and ref_id:
                replied_to_id = ref_id
            elif ref_type == "quoted" and ref_id:
                quoted_id = ref_id
        target_id = replied_to_id or quoted_id
        target_tweet = referenced.get(target_id) or {}
        target_author = users.get(str(target_tweet.get("author_id") or ""), {})
        in_reply_to_user = users.get(str(tweet.get("in_reply_to_user_id") or ""), {})
        target_handle = (
            target_author.get("username")
            or in_reply_to_user.get("username")
            or ""
        )
        tweets.append(
            {
                "id": str(tweet.get("id", "")),
                "text": tweet.get("text", ""),
                "created_at": tweet.get("created_at", ""),
                "author_id": str(tweet.get("author_id", "")),
                "author_username": author.get("username", ""),
                "author_name": author.get("name", ""),
                "author_followers": int(author_metrics.get("followers_count", 0) or 0),
                "author_following": int(author_metrics.get("following_count", 0) or 0),
                "author_bio": author.get("description", ""),
                "reply_count": int((tweet.get("public_metrics") or {}).get("reply_count", 0) or 0),
                "conversation_id": str(tweet.get("conversation_id", "")),
                "reply_settings": tweet.get("reply_settings", ""),
                "url": (
                    f"https://x.com/{author.get('username', 'i')}/status/{tweet.get('id', '')}"
                ),
                "metrics": tweet.get("public_metrics") or {},
                "referenced_tweets": tweet.get("referenced_tweets") or [],
                "in_reply_to_user_id": str(tweet.get("in_reply_to_user_id") or ""),
                "in_reply_to_username": in_reply_to_user.get("username") or "",
                "replied_to_id": replied_to_id,
                "quoted_id": quoted_id,
                "target_post_id": target_id,
                "target_author_handle": target_handle,
                "target_url": (
                    f"https://x.com/{target_handle or 'i'}/status/{target_id}"
                    if target_id
                    else ""
                ),
            }
        )
    return tweets


class XSearchClient:
    """Read-only X API v2 client (recent search, mentions, conversations)."""

    def __init__(self, bearer_token: Optional[str] = None, session=None):
        self.bearer_token = bearer_token or os.getenv("X_API_BEARER_TOKEN", "")
        self._session = session or requests.Session()

    def is_configured(self) -> bool:
        return bool(self.bearer_token)

    def _get(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self.bearer_token:
            raise XApiError("X_API_BEARER_TOKEN is not set")
        try:
            response = self._session.get(
                f"{BASE_URL}{path}",
                params=params,
                headers={"Authorization": f"Bearer {self.bearer_token}"},
                timeout=15,
            )
        except requests.RequestException as exc:
            raise XApiError(f"X API request failed: {exc}") from exc
        if response.status_code >= 400:
            raise XApiError(f"X API returned HTTP {response.status_code}: {response.text[:200]}")
        return response.json()

    @staticmethod
    def _common_params(max_results: int) -> Dict[str, Any]:
        return {
            "max_results": max(10, min(int(max_results), 100)),
            "tweet.fields": _TWEET_FIELDS,
            "user.fields": _USER_FIELDS,
            "expansions": _EXPANSIONS,
        }

    def search_recent(self, query: str, max_results: int = 25) -> List[Dict[str, Any]]:
        """Recent search (last ~7 days) for an X v2 query string."""
        params = self._common_params(max_results)
        params["query"] = query
        return _normalize_tweets(self._get("/tweets/search/recent", params))

    def get_mentions(self, user_id: str, max_results: int = 25) -> List[Dict[str, Any]]:
        """User mentions timeline for ``user_id``."""
        params = self._common_params(max_results)
        return _normalize_tweets(self._get(f"/users/{user_id}/mentions", params))

    def get_user_tweets(self, user_id: str, max_results: int = 25) -> List[Dict[str, Any]]:
        """Recent tweets from ``user_id`` (used for 48h live timeline dedupe)."""
        params = self._common_params(max_results)
        params["expansions"] = _TIMELINE_EXPANSIONS
        return _normalize_tweets(self._get(f"/users/{user_id}/tweets", params))

    def get_conversation(self, conversation_id: str, max_results: int = 25) -> List[Dict[str, Any]]:
        """Fetch the recent tweets of one conversation (thread)."""
        query = f"conversation_id:{conversation_id}"
        params = self._common_params(max_results)
        params["query"] = query
        return _normalize_tweets(self._get("/tweets/search/recent", params))


__all__ = ["XApiError", "XSearchClient", "BASE_URL"]
