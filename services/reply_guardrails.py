"""Per-account reply pacing and safety guardrails.

Replies are a growth lever, but they are also the easiest way to get an
account rate-limited, flagged as spam, or off-brand. This service enforces
one project's reply policy before a reply is created or scheduled:

* daily cap (default 12 replies per project per day)
* minimum spacing between scheduled replies (default 20 minutes) plus
  random jitter (0-10 minutes) when a schedule time is computed
* max replies per target author per day (default 1)
* no links by default
* near-duplicate check against the last ~50 replies (difflib/shingle
  similarity above the threshold blocks)
* brand-safety check against project hard bans / banned claims (shares
  its regexes with ``services.content_quality``)
* cross-brand mention block (configurable per-project list of other
  brands/handles that must never be mentioned)

All knobs live in project settings under ``reply_guardrails`` and default
to the values above; violations are returned as clear, coded errors.

Guardrails are strictly per project (project isolation): one project's
pacing window and reply history is never shared with another project.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional

from services.content_quality import BAN_PHRASE_RE, INVENTED_PCT_RE

REPLY_CONTENT_TYPE = "reply"

DEFAULT_REPLY_GUARDRAILS: Dict[str, Any] = {
    "daily_cap": 12,
    "min_spacing_minutes": 20,
    "jitter_minutes": 10,
    "max_per_author_per_day": 1,
    "allow_links": False,
    "duplicate_similarity_threshold": 0.8,
    "duplicate_check_window": 50,
    "banned_phrases": [],
    "cross_brand_mentions": [],
    "top_performer_threshold": 10,
    "max_target_age_hours": 3,
    "max_target_replies": 100,
    "max_per_author_per_week": 3,
    "author_week_window_days": 7,
    "timeline_dedupe_hours": 48,
    "bot_heuristics": None,
}

# Violation codes (machine-stable; surfaced in errors and tests)
DAILY_CAP_EXCEEDED = "daily_cap_exceeded"
MIN_SPACING_VIOLATION = "min_spacing_violation"
AUTHOR_CAP_EXCEEDED = "author_cap_exceeded"
AUTHOR_WEEK_CAP_EXCEEDED = "author_week_cap_exceeded"
TARGET_TOO_OLD = "target_too_old"
TARGET_OVERCROWDED = "target_overcrowded"
BOT_ACCOUNT = "bot_account"
TIMELINE_DUPLICATE = "timeline_duplicate"
LINK_NOT_ALLOWED = "link_not_allowed"
NEAR_DUPLICATE = "near_duplicate"
BRAND_BAN_VIOLATION = "brand_ban_violation"
CROSS_BRAND_MENTION = "cross_brand_mention"
EMPTY_REPLY = "empty_reply"

_URL_RE = re.compile(r"https?://\S+|\bwww\.\S+", re.IGNORECASE)


@dataclass
class GuardrailViolation:
    """One guardrail failure with a machine-stable code and a clear message."""

    code: str
    message: str
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class ReplyGuardrailsError(Exception):
    """Raised when a reply violates one or more guardrails.

    ``violations`` carries the full list; the exception message joins all
    codes so callers see every problem at once.
    """

    def __init__(self, violations: List[GuardrailViolation]):
        self.violations = list(violations)
        message = "; ".join(str(v) for v in self.violations)
        super().__init__(message)
        self.code = self.violations[0].code if self.violations else "guardrail_violation"


def normalize_reply_content(content: str) -> str:
    """Lowercase, collapse whitespace, and strip mentions/URLs for compare."""
    text = (content or "").lower()
    text = _URL_RE.sub(" ", text)
    text = re.sub(r"@\w+", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return " ".join(text.split())


def shingle_set(text: str, size: int = 3) -> set:
    words = text.split()
    if len(words) < size:
        return {tuple(words)} if words else set()
    return {tuple(words[i : i + size]) for i in range(len(words) - size + 1)}


def similarity(a: str, b: str) -> float:
    """Combined difflib + word-shingle/overlap similarity in [0, 1]."""
    na, nb = normalize_reply_content(a), normalize_reply_content(b)
    if not na or not nb:
        return 0.0
    # Character-level difflib is noisy on very short strings; only use it
    # once both sides have some substance.
    seq = SequenceMatcher(None, na, nb).ratio() if min(len(na), len(nb)) >= 20 else 0.0
    sa, sb = shingle_set(na), shingle_set(nb)
    jaccard = (len(sa & sb) / len(sa | sb)) if (sa | sb) else 0.0
    wa, wb = set(na.split()), set(nb.split())
    overlap = (len(wa & wb) / len(wa | wb)) if (wa | wb) else 0.0
    return max(seq, jaccard, overlap)


def find_links(content: str) -> List[str]:
    return _URL_RE.findall(content or "")


class ReplyGuardrailsService:
    """Enforces a project's reply policy against its own history.

    Composes the same collaborators as the review services:
    ``feedback_manager`` (review-record reads/writes via SQLiteStore) and
    ``project_manager`` (project settings).
    """

    def __init__(self, feedback_manager=None, project_manager=None, store=None):
        self.feedback_manager = feedback_manager
        self.project_manager = project_manager
        self.store = (
            store
            or getattr(feedback_manager, "store", None)
            or getattr(project_manager, "store", None)
        )

    # -- Configuration -------------------------------------------------------

    def resolve_config(self, project_id: str) -> Dict[str, Any]:
        """Merge project ``reply_guardrails`` settings over the defaults."""
        config = dict(DEFAULT_REPLY_GUARDRAILS)
        settings = self._project_settings(project_id)
        overrides = settings.get("reply_guardrails")
        if isinstance(overrides, dict):
            for key in DEFAULT_REPLY_GUARDRAILS:
                if key in overrides and overrides[key] is not None:
                    config[key] = overrides[key]
            if "bot_heuristics" in overrides:
                config["bot_heuristics"] = overrides.get("bot_heuristics")
        return config

    def _project_settings(self, project_id: str) -> Dict[str, Any]:
        if self.project_manager is None:
            return {}
        try:
            settings = self.project_manager.get_project_settings(project_id)
        except Exception:
            return {}
        return settings if isinstance(settings, dict) else {}

    # -- Reply history -------------------------------------------------------

    def list_replies(
        self,
        project_id: str,
        status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """List reply review records for one project, newest first."""
        if self.store is None:
            return []
        records = self.store.list_review_records(project_id=project_id) or []
        replies = [r for r in records if self.is_reply_record(r)]
        if status:
            replies = [r for r in replies if r.get("status") == status]
        replies.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        if limit is not None:
            replies = replies[:limit]
        return replies

    @staticmethod
    def is_reply_record(record: Dict[str, Any]) -> bool:
        post_data = record.get("post_data") or {}
        if post_data.get("content_type") == REPLY_CONTENT_TYPE:
            return True
        return bool(
            record.get("reply_to_url")
            or post_data.get("reply_to_url")
            or post_data.get("reply_to_post_id")
        )

    def _scheduled_replies_on(self, project_id: str, day: datetime) -> List[Dict[str, Any]]:
        day_start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        out = []
        for record in self.list_replies(project_id):
            scheduled_at = record.get("scheduled_at") or ""
            if not scheduled_at:
                continue
            try:
                when = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if day_start <= when < day_end:
                out.append(record)
        return out

    def _last_scheduled_reply_at(self, project_id: str) -> Optional[datetime]:
        latest = None
        for record in self.list_replies(project_id, limit=200):
            scheduled_at = record.get("scheduled_at") or ""
            if not scheduled_at:
                continue
            try:
                when = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if latest is None or when > latest:
                latest = when
        return latest

    # -- Validation ----------------------------------------------------------

    def validate_reply(
        self,
        project_id: str,
        content: str,
        reply_target_author: str = "",
        *,
        check_pacing: bool = False,
        scheduled_at: Optional[datetime] = None,
        now: Optional[datetime] = None,
        exclude_review_id: Optional[str] = None,
    ) -> List[GuardrailViolation]:
        """Return every guardrail violation for a proposed reply (empty = OK).

        Content checks (links, brand bans, cross-brand mentions, duplicates)
        always run. Pacing checks (daily cap, spacing, per-author cap) run
        when ``check_pacing`` is true -- callers that create drafts skip
        them, callers that schedule enforce them. ``exclude_review_id``
        keeps the duplicate scan from matching a stored reply against
        itself (e.g. when re-validating before scheduling).
        """
        config = self.resolve_config(project_id)
        violations: List[GuardrailViolation] = []

        if not (content or "").strip():
            violations.append(GuardrailViolation(EMPTY_REPLY, "Reply content is empty"))
            return violations

        violations.extend(
            self.check_content(
                project_id, content, config=config, exclude_review_id=exclude_review_id
            )
        )

        if check_pacing:
            violations.extend(
                self.check_pacing(
                    project_id,
                    reply_target_author=reply_target_author,
                    scheduled_at=scheduled_at,
                    now=now,
                    config=config,
                )
            )
        return violations

    def ensure_reply_allowed(self, *args, **kwargs) -> None:
        """Raise ``ReplyGuardrailsError`` when any guardrail is violated."""
        violations = self.validate_reply(*args, **kwargs)
        if violations:
            raise ReplyGuardrailsError(violations)

    def check_content(
        self,
        project_id: str,
        content: str,
        config: Optional[Dict[str, Any]] = None,
        *,
        exclude_review_id: Optional[str] = None,
    ) -> List[GuardrailViolation]:
        """Content-only checks: links, brand bans, cross-brand, duplicates."""
        config = config or self.resolve_config(project_id)
        violations: List[GuardrailViolation] = []

        if not config.get("allow_links", False):
            links = find_links(content)
            if links:
                violations.append(
                    GuardrailViolation(
                        LINK_NOT_ALLOWED,
                        "Replies must not contain links (set reply_guardrails.allow_links "
                        "to allow them)",
                        detail={"links": links[:5]},
                    )
                )

        violations.extend(self.check_brand_safety(project_id, content, config=config))

        threshold = float(config.get("duplicate_similarity_threshold", 0.8) or 0)
        window = int(config.get("duplicate_check_window", 50) or 0)
        if threshold > 0 and window > 0:
            for record in self.list_replies(project_id, limit=window):
                if exclude_review_id and record.get("review_id") == exclude_review_id:
                    continue
                previous = (record.get("post_data") or {}).get("content", "")
                if not previous:
                    continue
                score = similarity(content, previous)
                if score > threshold:
                    violations.append(
                        GuardrailViolation(
                            NEAR_DUPLICATE,
                            f"Reply is too similar ({score:.2f}) to a recent reply "
                            f"({record.get('review_id')}); threshold {threshold}",
                            detail={
                                "similarity": round(score, 3),
                                "previous_review_id": record.get("review_id"),
                                "previous_preview": previous[:120],
                            },
                        )
                    )
                    break
        return violations

    def check_brand_safety(
        self,
        project_id: str,
        content: str,
        config: Optional[Dict[str, Any]] = None,
    ) -> List[GuardrailViolation]:
        """Banned claims/phrases and cross-brand mention checks."""
        config = config or self.resolve_config(project_id)
        violations: List[GuardrailViolation] = []
        lowered = (content or "").lower()

        for phrase in config.get("banned_phrases") or []:
            phrase = str(phrase).strip().lower()
            if phrase and phrase in lowered:
                violations.append(
                    GuardrailViolation(
                        BRAND_BAN_VIOLATION,
                        f"Reply uses banned phrase/claim: '{phrase}'",
                        detail={"phrase": phrase},
                    )
                )

        ban_re = BAN_PHRASE_RE
        match = ban_re.search(content or "")
        if match:
            violations.append(
                GuardrailViolation(
                    BRAND_BAN_VIOLATION,
                    f"Reply uses banned claim wording: '{match.group(0)}'",
                    detail={"phrase": match.group(0).lower()},
                )
            )

        pct_re = INVENTED_PCT_RE
        pct = pct_re.search(content or "")
        if pct:
            violations.append(
                GuardrailViolation(
                    BRAND_BAN_VIOLATION,
                    f"Reply invents a metric percentage: '{pct.group(0)}' "
                    "(percentages are banned in replies)",
                    detail={"phrase": pct.group(0)},
                )
            )

        for mention in config.get("cross_brand_mentions") or []:
            mention = str(mention).strip().lower()
            if mention and mention in lowered:
                violations.append(
                    GuardrailViolation(
                        CROSS_BRAND_MENTION,
                        f"Reply mentions another brand/handle that must never be "
                        f"mentioned: '{mention}'",
                        detail={"mention": mention},
                    )
                )
        return violations

    def check_pacing(
        self,
        project_id: str,
        reply_target_author: str = "",
        *,
        scheduled_at: Optional[datetime] = None,
        now: Optional[datetime] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> List[GuardrailViolation]:
        """Pacing checks: daily cap, min spacing, per-author cap."""
        config = config or self.resolve_config(project_id)
        now = _aware(now or datetime.now(timezone.utc))
        when = _aware(scheduled_at) if scheduled_at else now
        violations: List[GuardrailViolation] = []

        scheduled_today = self._scheduled_replies_on(project_id, when)
        daily_cap = int(config.get("daily_cap", 12) or 0)
        if daily_cap > 0 and len(scheduled_today) >= daily_cap:
            violations.append(
                GuardrailViolation(
                    DAILY_CAP_EXCEEDED,
                    f"Daily reply cap reached ({len(scheduled_today)}/{daily_cap} already "
                    f"scheduled on {when.date().isoformat()})",
                    detail={"scheduled_today": len(scheduled_today), "daily_cap": daily_cap},
                )
            )

        author = (reply_target_author or "").strip().lstrip("@").lower()
        max_per_author = int(config.get("max_per_author_per_day", 1) or 0)
        if author and max_per_author > 0:
            author_today = 0
            previous_id = None
            for record in scheduled_today:
                existing = str(
                    (record.get("post_data") or {}).get("reply_target_author") or ""
                ).strip()
                if existing.lstrip("@").lower() == author:
                    author_today += 1
                    previous_id = record.get("review_id")
            if author_today >= max_per_author:
                violations.append(
                    GuardrailViolation(
                        AUTHOR_CAP_EXCEEDED,
                        f"Already replied to @{author} today "
                        f"(max {max_per_author} per author per day)",
                        detail={
                            "author": author,
                            "previous_review_id": previous_id,
                            "count": author_today,
                        },
                    )
                )

        week_cap = int(config.get("max_per_author_per_week", 3) or 0)
        window_days = int(config.get("author_week_window_days", 7) or 7)
        if author and week_cap > 0:
            week_count = 0
            window_start = when - timedelta(days=window_days)
            for record in self.list_replies(project_id, limit=400):
                if str(record.get("status") or "") in {
                    "declined",
                    "rejected",
                    "expired",
                    "quarantined",
                }:
                    continue
                if str(record.get("handoff_status") or "") == "expired":
                    continue
                existing = str(
                    (record.get("post_data") or {}).get("reply_target_author") or ""
                ).strip()
                if existing.lstrip("@").lower() != author:
                    continue
                stamp = record.get("scheduled_at") or record.get("created_at") or ""
                try:
                    seen = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                if seen >= window_start:
                    week_count += 1
            if week_count >= week_cap:
                violations.append(
                    GuardrailViolation(
                        AUTHOR_WEEK_CAP_EXCEEDED,
                        f"Already replied to @{author} {week_count} times in the last "
                        f"{window_days} days (max {week_cap})",
                        detail={
                            "author": author,
                            "count": week_count,
                            "window_days": window_days,
                            "cap": week_cap,
                        },
                    )
                )

        min_spacing = int(config.get("min_spacing_minutes", 20) or 0)
        if min_spacing > 0:
            last = self._last_scheduled_reply_at(project_id)
            if last is not None:
                earliest = last + timedelta(minutes=min_spacing)
                if when < earliest:
                    violations.append(
                        GuardrailViolation(
                            MIN_SPACING_VIOLATION,
                            f"Too soon after the last reply (last at "
                            f"{last.isoformat()}; minimum spacing {min_spacing} minutes)",
                            detail={
                                "last_scheduled_at": last.isoformat(),
                                "min_spacing_minutes": min_spacing,
                            },
                        )
                    )
        return violations

    # -- Scheduling ----------------------------------------------------------

    def compute_schedule_time(
        self,
        project_id: str,
        preferred_at: Optional[datetime] = None,
        *,
        now: Optional[datetime] = None,
        rng: Optional[random.Random] = None,
    ) -> datetime:
        """Earliest reply slot honoring min spacing, plus random jitter.

        Base time is ``preferred_at`` (or now) pushed forward so it never
        lands inside the min-spacing window of the project's last scheduled
        reply; a random 0..``jitter_minutes`` delay is then added so
        scheduled replies do not fire at exactly round intervals.
        """
        config = self.resolve_config(project_id)
        now = _aware(now or datetime.now(timezone.utc))
        base = _aware(preferred_at) if preferred_at else now
        if base < now:
            base = now

        min_spacing = int(config.get("min_spacing_minutes", 20) or 0)
        if min_spacing > 0:
            last = self._last_scheduled_reply_at(project_id)
            if last is not None:
                earliest = last + timedelta(minutes=min_spacing)
                if base < earliest:
                    base = earliest

        jitter_minutes = int(config.get("jitter_minutes", 10) or 0)
        if jitter_minutes > 0:
            rng = rng or random
            base = base + timedelta(minutes=rng.uniform(0, jitter_minutes))
        return base


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def describe_violations(violations: Iterable[GuardrailViolation]) -> str:
    return "; ".join(str(v) for v in violations)


__all__ = [
    "AUTHOR_CAP_EXCEEDED",
    "AUTHOR_WEEK_CAP_EXCEEDED",
    "BOT_ACCOUNT",
    "BRAND_BAN_VIOLATION",
    "CROSS_BRAND_MENTION",
    "DEFAULT_REPLY_GUARDRAILS",
    "DAILY_CAP_EXCEEDED",
    "EMPTY_REPLY",
    "GuardrailViolation",
    "LINK_NOT_ALLOWED",
    "MIN_SPACING_VIOLATION",
    "NEAR_DUPLICATE",
    "REPLY_CONTENT_TYPE",
    "TARGET_OVERCROWDED",
    "TARGET_TOO_OLD",
    "TIMELINE_DUPLICATE",
    "ReplyGuardrailsError",
    "ReplyGuardrailsService",
    "describe_violations",
    "find_links",
    "similarity",
]
