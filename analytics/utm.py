"""Canonical UTM tagging for outbound marketing links.

Link-bearing channels (LinkedIn, newsletters, blog/site) get
``utm_source``, ``utm_medium``, ``utm_campaign=<pillar>``, and
``utm_content=<review_id>``. X/Twitter never receives injected links
when ``allow_links_in_first_post`` is false.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

URL_MATCH_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
TRAILING_PUNCT = ".,;:!?)]}"

LINK_BEARING_PLATFORMS = frozenset(
    {
        "linkedin",
        "email",
        "newsletter",
        "blog",
        "site",
        "long_form",
        "substack",
        "ghost",
        "beehiiv",
    }
)
X_PLATFORMS = frozenset({"twitter", "x"})


def _slug(value: str, fallback: str) -> str:
    text = (value or "").strip().lower()
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in text)
    parts = [part for part in cleaned.split("-") if part]
    return "-".join(parts) or fallback


def canonical_utm_params(
    *,
    platform: str,
    pillar: str = "",
    review_id: str = "",
    source: str = "",
    medium: str = "",
) -> Dict[str, str]:
    plat = (platform or "").strip().lower()
    if plat == "x":
        plat = "twitter"
    default_source = source or (plat if plat else "draper")
    if plat in {"email", "newsletter", "substack", "ghost", "beehiiv"}:
        default_medium = medium or "email"
    elif plat in {"blog", "site", "long_form"}:
        default_medium = medium or "owned"
    elif plat == "linkedin":
        default_medium = medium or "social"
    else:
        default_medium = medium or "social"
    return {
        "utm_source": _slug(default_source, "draper"),
        "utm_medium": _slug(default_medium, "social"),
        "utm_campaign": _slug(pillar, "general"),
        "utm_content": _slug(review_id, "draft"),
    }


def append_utm_params(url: str, params: Dict[str, str]) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return url
    pairs: List[Tuple[str, str]] = list(parse_qsl(parsed.query, keep_blank_values=True))
    existing_keys = {key for key, _value in pairs}
    for key, value in params.items():
        if key not in existing_keys and value:
            pairs.append((key, value))
            existing_keys.add(key)
    query = urlencode(pairs, doseq=True)
    return urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, query, parsed.fragment)
    )


def platform_allows_utm(
    platform: str,
    *,
    allow_links_in_first_post: bool = True,
) -> bool:
    plat = (platform or "").strip().lower()
    if plat in X_PLATFORMS:
        return bool(allow_links_in_first_post)
    if plat in LINK_BEARING_PLATFORMS:
        return True
    return plat not in X_PLATFORMS


def tag_outbound_links(
    content: str,
    *,
    platform: str,
    pillar: str = "",
    review_id: str = "",
    allow_links_in_first_post: bool = True,
) -> str:
    """Append canonical UTMs to existing outbound links.

    Never injects new URLs. On X, when links in the first post are
    disallowed, the original copy is returned unchanged.
    """
    text = content or ""
    plat = (platform or "").strip().lower()
    if plat in X_PLATFORMS and not allow_links_in_first_post:
        return text
    if not platform_allows_utm(plat, allow_links_in_first_post=allow_links_in_first_post):
        return text
    params = canonical_utm_params(platform=plat, pillar=pillar, review_id=review_id)

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        trimmed = raw.rstrip(TRAILING_PUNCT)
        suffix = raw[len(trimmed) :]
        return append_utm_params(trimmed, params) + suffix

    return URL_MATCH_RE.sub(_replace, text)


def tag_record_content(
    record: Dict[str, Any],
    *,
    allow_links_in_first_post: bool = True,
) -> Dict[str, Any]:
    """Return a shallow-copied record whose post content has UTM-tagged links."""
    updated = dict(record)
    post_data = dict(updated.get("post_data") or {})
    platform = str(post_data.get("platform") or updated.get("platform") or "")
    tagged = tag_outbound_links(
        str(post_data.get("content") or ""),
        platform=platform,
        pillar=str(post_data.get("pillar") or updated.get("pillar") or ""),
        review_id=str(updated.get("review_id") or post_data.get("review_id") or ""),
        allow_links_in_first_post=allow_links_in_first_post,
    )
    post_data["content"] = tagged
    updated["post_data"] = post_data
    return updated
