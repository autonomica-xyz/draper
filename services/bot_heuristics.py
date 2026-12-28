"""Configurable bot-account heuristics for reply targeting."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BOT_HEURISTICS: Dict[str, Any] = {
    "enabled": True,
    "handle_patterns": [
        r"bot$",
        r"^bot",
        r"airdrop",
        r"giveaway",
        r"free.?nft",
        r"claim.?now",
    ],
    "bio_keywords": [
        "follow back",
        "followback",
        "dm for promo",
        "crypto signals",
        "100x gem",
        "giveaway",
    ],
    "min_follower_ratio": 0.05,
    "max_following_without_followers": 2000,
    "spam_phrases_in_post": [
        "follow me",
        "check my bio",
        "dm me for",
    ],
}


def resolve_bot_config(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = dict(DEFAULT_BOT_HEURISTICS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            if value is not None:
                config[key] = value
    return config


def bot_signals(candidate: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> List[str]:
    """Return human-readable bot/spam signals for one candidate target."""
    cfg = resolve_bot_config(config)
    if not cfg.get("enabled", True):
        return []
    signals: List[str] = []
    handle = str(
        candidate.get("author_handle") or candidate.get("author_username") or ""
    ).strip().lstrip("@").lower()
    bio = str(candidate.get("author_bio") or candidate.get("author_description") or "").lower()
    text = str(candidate.get("target_text") or candidate.get("text") or "").lower()
    followers = int(candidate.get("author_followers") or 0)
    following = int(candidate.get("author_following") or 0)

    for pattern in cfg.get("handle_patterns") or []:
        try:
            if handle and re.search(str(pattern), handle, re.IGNORECASE):
                signals.append(f"handle matches {pattern}")
                break
        except re.error:
            if handle and str(pattern).lower() in handle:
                signals.append(f"handle contains {pattern}")
                break

    for keyword in cfg.get("bio_keywords") or []:
        needle = str(keyword).strip().lower()
        if needle and needle in bio:
            signals.append(f"bio contains {needle!r}")
            break

    min_ratio = float(cfg.get("min_follower_ratio") or 0)
    if following > 0 and min_ratio > 0:
        ratio = followers / float(following)
        if ratio < min_ratio and following >= 500:
            signals.append(f"follower/following ratio {ratio:.3f} below {min_ratio}")

    max_following = int(cfg.get("max_following_without_followers") or 0)
    if max_following > 0 and following >= max_following and followers < 50:
        signals.append("mass-following account with almost no followers")

    for phrase in cfg.get("spam_phrases_in_post") or []:
        needle = str(phrase).strip().lower()
        if needle and needle in text:
            signals.append(f"post contains spam phrase {needle!r}")
            break

    if candidate.get("author_is_bot") is True:
        signals.append("provider flagged author as bot")
    return signals


def is_bot_account(
    candidate: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, List[str]]:
    signals = bot_signals(candidate, config)
    return bool(signals), signals


__all__ = [
    "DEFAULT_BOT_HEURISTICS",
    "bot_signals",
    "is_bot_account",
    "resolve_bot_config",
]
