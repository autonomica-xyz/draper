"""Shared content-quality bans for Idea Lab mining and content generation.

Voice bans (first-person founder voice, brand drift) are on by default and can
be relaxed per project through settings:

* ``ban_founder_voice: false`` -- allow first-person copy,
* ``ban_brand_drift: false`` -- drop the "stay on this brand" line,
* ``founder_first_person: true`` -- additionally ask for first-person copy
  (only effective when ``ban_founder_voice`` is off).

Invented-percentage and generic ban-phrase gates always apply.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

INVENTED_PCT_RE = re.compile(r"\d+(?:\.\d+)?%")
BAN_PHRASE_RE = re.compile(
    r"\b("
    r"risk[- ]?free|guaranteed|free\s+money|easy\s+money|"
    r"sure\s+thing|secret\s+alpha"
    r")\b",
    re.IGNORECASE,
)
FOUNDER_VOICE_RE = re.compile(
    r"\b(I\s+found|I\s+discovered|my\s+story|I\s+made)\b",
    re.IGNORECASE,
)

# Soft prompt bans that are not regex-gated but appear in HARD BANS text for
# generation (common reasons drafts are declined in review).
GENERATION_EXTRA_BAN_LINES = (
    "- Do NOT open with a privacy-policy, terms-of-service, or legal disclaimer hook.",
    "- Do NOT use engagement bait (\"comment if\", \"like if you agree\", "
    "\"tag someone who\", empty rhetorical questions with no insight).",
)

DEFAULT_VOICE_POLICY = {
    "ban_founder_voice": True,
    "ban_brand_drift": True,
    "founder_first_person": False,
}


def resolve_voice_ban_policy(
    settings: Optional[Mapping[str, Any]] = None,
) -> Dict[str, bool]:
    """Resolve per-project voice bans; explicit bool settings win over defaults."""
    settings = settings if isinstance(settings, Mapping) else {}
    return {
        key: settings[key] if isinstance(settings.get(key), bool) else default
        for key, default in DEFAULT_VOICE_POLICY.items()
    }


def resolve_voice_ban_policy_from_store(store: Any, project_id: str) -> Dict[str, bool]:
    """Load ``settings`` from a SQLiteStore-like object, then resolve policy."""
    try:
        settings = store.get_project_value(project_id, "settings", {})
    except Exception:
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    return resolve_voice_ban_policy(settings)


def hard_ban_lines(
    policy: Mapping[str, bool],
    *,
    include_generation_extras: bool = False,
) -> list[str]:
    """Return HARD BAN bullet lines (without the section header)."""
    lines = [
        "- Do NOT invent percentages, counts, dollar amounts, or other "
        "metrics. Only use a number if that EXACT figure appears in the source material "
        "or brand guidelines you were given.",
        "- Do NOT use: risk-free, guaranteed, free money, easy money, "
        "sure thing, secret alpha (or close variants).",
    ]
    if policy.get("ban_founder_voice"):
        lines.append(
            "- Do NOT use founder / personal voice (no first-person I/my personal story, "
            "no founder byline). Company brand voice only."
        )
    if policy.get("ban_brand_drift"):
        lines.append(
            "- Do NOT drift to a wrong brand (stay on this project's brand_voice; "
            "never promote other brands or products)."
        )
    if include_generation_extras:
        lines.extend(GENERATION_EXTRA_BAN_LINES)
    return lines


def hard_ban_section(
    policy: Mapping[str, bool],
    *,
    include_generation_extras: bool = False,
) -> str:
    """Format a HARD BANS prompt section."""
    bullets = "\n".join(
        hard_ban_lines(policy, include_generation_extras=include_generation_extras)
    )
    return f"HARD BANS (must obey — reject any draft that violates these):\n{bullets}"


def founder_voice_guidance(policy: Mapping[str, bool]) -> str:
    """Positive first-person guidance for projects that opted in."""
    if policy.get("ban_founder_voice") or not policy.get("founder_first_person"):
        return ""
    return "Use founder first-person voice (I/my/we) as required by brand_voice."


def content_fails_quality_gate(
    *parts: str,
    source_text: str = "",
    ban_founder_voice: bool = True,
) -> Optional[str]:
    """Return a short rejection reason, or None if the text may ship.

    Light gate: invented %, hard ban phrases, and (when ``ban_founder_voice``)
    founder I/my openers. Percentages are allowed only when the exact substring
    appears in ``source_text``.
    """
    blob = "\n".join(str(p or "") for p in parts)
    if not blob.strip():
        return "empty_content"

    for match in INVENTED_PCT_RE.finditer(blob):
        token = match.group(0)
        if token not in (source_text or ""):
            return f"invented_metrics:{token}"

    ban = BAN_PHRASE_RE.search(blob)
    if ban:
        return f"ban_phrase:{ban.group(0).lower()}"

    if ban_founder_voice:
        founder = FOUNDER_VOICE_RE.search(blob)
        if founder:
            return f"founder_voice:{founder.group(0).lower()}"

    return None
