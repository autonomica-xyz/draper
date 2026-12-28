"""Universal deterministic pre-publish gate.

Hard-fails drafts that are empty, contain LLM/cron failure markers,
unfilled placeholders, raw JSON, overly short LinkedIn copy, X weighted
length over the free-tier limit, platform-constraint violations, or
near-duplicates of recently published opening posts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence

from services.platform_constraints import load_platform_constraints
from services.url_verifier import extract_http_urls

EMPTY_TEXT = "empty_text"
LLM_FAILURE_MARKER = "llm_failure_marker"
UNFILLED_PLACEHOLDER = "unfilled_placeholder"
RAW_JSON_PAYLOAD = "raw_json_payload"
LINKEDIN_TOO_SHORT = "linkedin_too_short"
NEAR_DUPLICATE = "near_duplicate"
X_WEIGHTED_LENGTH = "x_weighted_length"
LINK_IN_FIRST_POST = "link_in_first_post"
MENTION_IN_QUOTES = "mention_in_quotes"

LINKEDIN_MIN_CHARS = 40
X_FREE_WEIGHTED_LIMIT = 280
X_URL_WEIGHT = 23
DUPLICATE_WINDOW_DAYS = 14
NEAR_DUPLICATE_THRESHOLD = 0.92

FAILURE_MARKERS = (
    "generation failed",
    "chat request failed",
    "session_id:",
    "traceback",
    "[error",
    "as an ai",
)

PLACEHOLDER_RES = (
    re.compile(r"\bTODO\b"),
    re.compile(r"\{\{[^}]+\}\}"),
    re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}"),
    re.compile(r"<insert\b", re.IGNORECASE),
)

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
MENTION_RE = re.compile(r"(^|[^A-Za-z0-9_])@([A-Za-z0-9_]{1,15})\b")
QUOTE_SPAN_RE = re.compile(r"[\"“”']([^\"“”']+)[\"“”']")
THREAD_SPLIT_RE = re.compile(r"\n\s*---\s*\n")


@dataclass
class GateViolation:
    code: str
    reason: str
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload = {"code": self.code, "reason": self.reason}
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass
class GateResult:
    ok: bool
    violations: List[GateViolation] = field(default_factory=list)
    opening_post: str = ""
    posts: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "violations": [item.to_dict() for item in self.violations],
            "opening_post": self.opening_post,
            "posts": list(self.posts),
        }

    def summary(self) -> str:
        if self.ok:
            return "pre-publish gate passed"
        return "; ".join(f"{v.code}: {v.reason}" for v in self.violations)


def split_posts(content: str, content_type: str = "") -> List[str]:
    """Split thread copy into posts; a non-thread is a single opening post."""
    text = content or ""
    kind = (content_type or "").strip().lower()
    if kind == "thread" or THREAD_SPLIT_RE.search(text):
        parts = [part.strip() for part in THREAD_SPLIT_RE.split(text) if part.strip()]
        if len(parts) > 1:
            return parts
        parts = [part.strip() for part in re.split(r"\n\n+", text) if part.strip()]
        if len(parts) > 1:
            return parts
    stripped = text.strip()
    return [stripped] if stripped else []


def twitter_weighted_length(text: str) -> int:
    """X weighted length: URLs count as 23, non-BMP/emoji as 2, else 1."""
    if not text:
        return 0
    weighted = 0
    cursor = 0
    for match in URL_RE.finditer(text):
        weighted += _weighted_chars(text[cursor : match.start()])
        weighted += X_URL_WEIGHT
        cursor = match.end()
    weighted += _weighted_chars(text[cursor:])
    return weighted


def _weighted_chars(text: str) -> int:
    total = 0
    for char in text:
        total += 2 if ord(char) > 0xFFFF else 1
    return total


def normalize_for_duplicate(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def is_near_duplicate(left: str, right: str, threshold: float = NEAR_DUPLICATE_THRESHOLD) -> bool:
    a = normalize_for_duplicate(left)
    b = normalize_for_duplicate(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return SequenceMatcher(None, a, b).ratio() >= threshold


def _looks_like_raw_json(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return isinstance(parsed, (dict, list))


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class PrePublishGate:
    """Evaluate a draft against universal and per-project publish rules."""

    def __init__(self, store: Any = None, now: Optional[datetime] = None):
        self.store = store
        self.now = now

    def evaluate(
        self,
        content: str,
        *,
        platform: str = "",
        content_type: str = "",
        project_id: str = "",
        review_id: str = "",
        constraints: Optional[Dict[str, bool]] = None,
        recent_published: Optional[Sequence[Dict[str, Any]]] = None,
        social_set: str = "",
    ) -> GateResult:
        violations: List[GateViolation] = []
        text = content if isinstance(content, str) else str(content or "")
        posts = split_posts(text, content_type)
        opening = posts[0] if posts else ""
        platform_l = (platform or "").strip().lower()
        if platform_l == "x":
            platform_l = "twitter"
        kind = (content_type or "").strip().lower()
        is_reply = kind == "reply"

        if not text.strip():
            violations.append(GateViolation(EMPTY_TEXT, "Draft text is empty or whitespace-only"))
            return GateResult(ok=False, violations=violations, opening_post=opening, posts=posts)

        lowered = text.lower()
        for marker in FAILURE_MARKERS:
            if marker in lowered:
                violations.append(
                    GateViolation(
                        LLM_FAILURE_MARKER,
                        f"Draft contains LLM/cron failure marker {marker!r}",
                        {"marker": marker},
                    )
                )
                break

        for pattern in PLACEHOLDER_RES:
            match = pattern.search(text)
            if match:
                violations.append(
                    GateViolation(
                        UNFILLED_PLACEHOLDER,
                        f"Draft contains unfilled placeholder {match.group(0)!r}",
                        {"placeholder": match.group(0)},
                    )
                )
                break

        if _looks_like_raw_json(text):
            violations.append(
                GateViolation(RAW_JSON_PAYLOAD, "Draft copy is a raw JSON payload, not post text")
            )

        if platform_l == "linkedin" and not is_reply and len(text.strip()) < LINKEDIN_MIN_CHARS:
            violations.append(
                GateViolation(
                    LINKEDIN_TOO_SHORT,
                    f"LinkedIn posts must be at least {LINKEDIN_MIN_CHARS} characters",
                    {"length": len(text.strip()), "minimum": LINKEDIN_MIN_CHARS},
                )
            )

        resolved = constraints or load_platform_constraints(self.store, project_id)

        if platform_l == "twitter" and not resolved.get("x_premium", True):
            targets = posts if (kind == "thread" or len(posts) > 1) else [text.strip()]
            # Single posts hard-fail; threads are checked per tweet.
            if kind != "thread" and len(posts) <= 1:
                weighted = twitter_weighted_length(text.strip())
                if weighted > X_FREE_WEIGHTED_LIMIT:
                    violations.append(
                        GateViolation(
                            X_WEIGHTED_LENGTH,
                            (
                                f"Single X post is {weighted} weighted characters; "
                                f"free-tier limit is {X_FREE_WEIGHTED_LIMIT}"
                            ),
                            {"weighted_length": weighted, "limit": X_FREE_WEIGHTED_LIMIT},
                        )
                    )
            else:
                for idx, tweet in enumerate(targets):
                    weighted = twitter_weighted_length(tweet)
                    if weighted > X_FREE_WEIGHTED_LIMIT:
                        violations.append(
                            GateViolation(
                                X_WEIGHTED_LENGTH,
                                (
                                    f"X thread post {idx + 1} is {weighted} weighted "
                                    f"characters; free-tier limit is {X_FREE_WEIGHTED_LIMIT}"
                                ),
                                {
                                    "weighted_length": weighted,
                                    "limit": X_FREE_WEIGHTED_LIMIT,
                                    "idx": idx,
                                },
                            )
                        )
                        break

        first_post = opening or text.strip()
        if not resolved.get("allow_links_in_first_post", True) and extract_http_urls(first_post):
            violations.append(
                GateViolation(
                    LINK_IN_FIRST_POST,
                    "Links are not allowed in the first post for this project",
                )
            )

        if not resolved.get("allow_mentions_in_quotes", True):
            for span in QUOTE_SPAN_RE.findall(text):
                if MENTION_RE.search(span):
                    violations.append(
                        GateViolation(
                            MENTION_IN_QUOTES,
                            "Mentions inside quoted text are not allowed for this project",
                        )
                    )
                    break

        published = list(recent_published) if recent_published is not None else self._recent_published(
            project_id=project_id,
            social_set=social_set,
            exclude_review_id=review_id,
        )
        for prior in published:
            prior_posts = split_posts(
                str((prior.get("post_data") or {}).get("content") or prior.get("content") or ""),
                str((prior.get("post_data") or {}).get("content_type") or prior.get("content_type") or ""),
            )
            prior_opening = prior_posts[0] if prior_posts else ""
            if is_near_duplicate(opening, prior_opening):
                violations.append(
                    GateViolation(
                        NEAR_DUPLICATE,
                        "Opening post duplicates a post published or scheduled in the last 14 days",
                        {"matched_review_id": prior.get("review_id")},
                    )
                )
                break

        return GateResult(
            ok=not violations,
            violations=violations,
            opening_post=opening,
            posts=posts,
        )

    def evaluate_record(self, record: Dict[str, Any], **kwargs: Any) -> GateResult:
        post_data = record.get("post_data") or {}
        return self.evaluate(
            str(post_data.get("content") or ""),
            platform=str(kwargs.get("platform") or post_data.get("platform") or ""),
            content_type=str(post_data.get("content_type") or ""),
            project_id=str(record.get("project_id") or post_data.get("project_id") or ""),
            review_id=str(record.get("review_id") or ""),
            constraints=kwargs.get("constraints"),
            recent_published=kwargs.get("recent_published"),
            social_set=str(
                kwargs.get("social_set")
                or post_data.get("social_set")
                or post_data.get("account_id")
                or ""
            ),
        )

    def _recent_published(
        self,
        *,
        project_id: str,
        social_set: str,
        exclude_review_id: str,
    ) -> List[Dict[str, Any]]:
        if self.store is None or not project_id:
            return []
        now = self.now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=DUPLICATE_WINDOW_DAYS)
        try:
            records = self.store.list_review_records(project_id=project_id) or []
        except Exception:
            return []
        recent: List[Dict[str, Any]] = []
        for record in records:
            if exclude_review_id and record.get("review_id") == exclude_review_id:
                continue
            if record.get("status") not in {"published", "scheduled"}:
                continue
            stamp = _parse_iso(
                record.get("published_at") or record.get("scheduled_at") or record.get("created_at")
            )
            if stamp is None or stamp < cutoff:
                continue
            post_data = record.get("post_data") or {}
            if social_set:
                other = str(post_data.get("social_set") or post_data.get("account_id") or "")
                if other and other != social_set:
                    continue
            recent.append(record)
        return recent
