"""Injectable live-timeline provider for 48h reply-target dedupe.

When a live client is configured, candidates are checked against recent
timeline activity. When no client is available the caller falls back to
DB-only dedupe against stored reply records and targets.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Protocol, Sequence


class TimelineProvider(Protocol):
    def recent_activity(
        self,
        *,
        hours: int = 48,
        now: Optional[datetime] = None,
    ) -> Sequence[Dict[str, Any]]:
        """Return recent timeline items with author_handle / target_url / id."""


class NullTimelineProvider:
    """No live client: callers must degrade to DB-only dedupe."""

    def recent_activity(
        self,
        *,
        hours: int = 48,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        return []

    def is_configured(self) -> bool:
        return False


class StaticTimelineProvider:
    """Test/mocked provider backed by an in-memory activity list."""

    def __init__(self, items: Optional[List[Dict[str, Any]]] = None):
        self.items = list(items or [])

    def is_configured(self) -> bool:
        return True

    def recent_activity(
        self,
        *,
        hours: int = 48,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=hours)
        out = []
        for item in self.items:
            stamp = item.get("created_at")
            if stamp:
                try:
                    when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    if when < cutoff:
                        continue
                except ValueError:
                    pass
            out.append(item)
        return out


class XTimelineProvider:
    """Live X timeline using the project's own user id when configured."""

    def __init__(self, client: Any = None, user_id: str = ""):
        self.client = client
        self.user_id = user_id

    def is_configured(self) -> bool:
        if self.client is None or not self.user_id:
            return False
        checker = getattr(self.client, "is_configured", None)
        if callable(checker):
            return checker() is True
        return True

    def recent_activity(
        self,
        *,
        hours: int = 48,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        if not self.is_configured():
            return []
        getter = getattr(self.client, "get_user_tweets", None) or getattr(
            self.client, "get_mentions", None
        )
        if not callable(getter):
            return []
        try:
            tweets = getter(self.user_id, max_results=100) or []
        except Exception:
            return []
        if not isinstance(tweets, list):
            return []
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=hours)
        activity = []
        for tweet in tweets:
            stamp = tweet.get("created_at")
            if stamp:
                try:
                    when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    if when < cutoff:
                        continue
                except ValueError:
                    pass
            target_id = str(
                tweet.get("target_post_id")
                or tweet.get("replied_to_id")
                or tweet.get("quoted_id")
                or ""
            )
            # Own original posts are not reply targets; only map replies/quotes
            # onto the tweet we actually engaged with.
            if not target_id:
                continue
            target_handle = str(
                tweet.get("target_author_handle")
                or tweet.get("in_reply_to_username")
                or ""
            )
            target_url = str(tweet.get("target_url") or "")
            if not target_url and target_id:
                target_url = f"https://x.com/{target_handle or 'i'}/status/{target_id}"
            activity.append(
                {
                    "id": target_id,
                    "target_post_id": target_id,
                    "target_url": target_url,
                    "author_handle": target_handle,
                    "created_at": tweet.get("created_at"),
                    "text": tweet.get("text") or "",
                    "own_tweet_id": tweet.get("id"),
                }
            )
        return activity


def activity_keys(items: Sequence[Dict[str, Any]]) -> Dict[str, set]:
    urls = set()
    authors = set()
    ids = set()
    for item in items or []:
        url = str(item.get("target_url") or item.get("url") or "").strip()
        if url:
            urls.add(url)
        author = str(
            item.get("author_handle") or item.get("author_username") or ""
        ).strip().lstrip("@").lower()
        if author:
            authors.add(author)
        post_id = str(item.get("target_post_id") or item.get("id") or "").strip()
        if post_id:
            ids.add(post_id)
        reply_to = str(item.get("reply_to_url") or "").strip()
        if reply_to:
            urls.add(reply_to)
    return {"urls": urls, "authors": authors, "ids": ids}


__all__ = [
    "NullTimelineProvider",
    "StaticTimelineProvider",
    "TimelineProvider",
    "XTimelineProvider",
    "activity_keys",
]
