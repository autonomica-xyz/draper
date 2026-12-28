"""Owned-channel co-writing: sourced briefs, human slots, paste-ready HTML."""

from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Optional, Sequence

from services.generation_pipeline import extract_fact_pack
from services.platform_constraints import load_platform_constraints
from services.url_verifier import UrlVerifier

HUMAN_INTRO = "[HUMAN INTRO / TAKE]"
HUMAN_TAKE = "[HUMAN INTRO / TAKE]"


def _source_fields(item: Any) -> Dict[str, str]:
    if isinstance(item, dict):
        getter = item.get
    else:
        def getter(key, default=""):
            return getattr(item, key, default)
    return {
        "text": str(
            getter("text_content")
            or getter("note")
            or getter("content")
            or getter("text")
            or getter("title")
            or ""
        ),
        "note": str(getter("note") or ""),
        "url": str(getter("url") or ""),
        "title": str(getter("title") or ""),
        "source_id": str(getter("material_id") or getter("id") or ""),
        "source_type": str(
            getter("source_type")
            or (getter("metadata_json") or {}).get("source_type")
            or getter("material_type")
            or ""
        ),
    }


def mine_verified_sources(
    materials: Sequence[Any],
    *,
    verifier: Optional[UrlVerifier] = None,
) -> Dict[str, Any]:
    checker = verifier or UrlVerifier()
    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    citations: List[Dict[str, str]] = []
    for item in materials or []:
        fields = _source_fields(item)
        url = fields["url"].strip()
        verified = True
        reason = ""
        if url:
            result = checker.check_url(url)
            verified = bool(result.ok)
            reason = result.reason
            if not verified:
                dropped.append({"url": url, "reason": reason, "source_id": fields["source_id"]})
                continue
        snippet = (fields["text"] or fields["note"] or fields["title"]).strip()
        if not snippet and not url:
            continue
        entry = {
            **fields,
            "text_content": snippet,
            "verified": verified,
            "snippet": snippet[:500],
        }
        kept.append(entry)
        citations.append(
            {
                "id": fields["source_id"],
                "url": url,
                "snippet": snippet[:240],
                "title": fields["title"],
            }
        )
    fact_pack = extract_fact_pack(kept)
    return {
        "sources": kept,
        "dropped": dropped,
        "citations": citations,
        "fact_pack": fact_pack,
    }


def build_cowrite_brief(
    *,
    topic: str = "",
    format: str = "newsletter",
    mined: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    mined = mined or {"sources": [], "citations": [], "dropped": [], "fact_pack": {}}
    bullets = []
    for source in mined.get("sources") or []:
        snippet = source.get("snippet") or source.get("text") or ""
        url = source.get("url") or ""
        bullets.append(
            {
                "text": snippet,
                "url": url,
                "citation": source.get("title") or source.get("source_id") or url,
            }
        )
    heading = topic.strip() or "Owned-channel brief"
    markdown_lines = [
        f"# {heading}",
        "",
        HUMAN_INTRO,
        "",
        "## Sourced points",
    ]
    for bullet in bullets:
        if bullet["url"]:
            markdown_lines.append(f"- {bullet['text']} ([source]({bullet['url']}))")
        else:
            markdown_lines.append(f"- {bullet['text']}")
    markdown_lines.extend(["", HUMAN_TAKE, ""])
    return {
        "format": format,
        "topic": heading,
        "human_slots": [HUMAN_INTRO],
        "bullets": bullets,
        "citations": mined.get("citations") or [],
        "dropped_urls": mined.get("dropped") or [],
        "fact_pack": mined.get("fact_pack") or {},
        "markdown": "\n".join(markdown_lines),
    }


def _escape(value: str) -> str:
    return html.escape(value or "", quote=True)


def compile_cowrite_html(
    brief: Dict[str, Any],
    *,
    human_intro: str = "",
    human_take: str = "",
) -> str:
    """Compile a brief into semantic HTML safe for Substack/Ghost/Beehiiv."""
    title = _escape(str(brief.get("topic") or "Untitled"))
    intro = human_intro.strip() or HUMAN_INTRO
    take = human_take.strip() or HUMAN_TAKE
    parts = [
        "<article>",
        f"<h1>{title}</h1>",
        f"<p class=\"human-intro\">{_escape(intro)}</p>",
        "<h2>Sourced points</h2>",
        "<ul>",
    ]
    for bullet in brief.get("bullets") or []:
        text = _escape(str(bullet.get("text") or ""))
        url = str(bullet.get("url") or "").strip()
        if url and re.match(r"^https?://", url, flags=re.IGNORECASE):
            parts.append(
                f'<li>{text} <a href="{_escape(url)}" rel="noopener noreferrer">source</a></li>'
            )
        else:
            parts.append(f"<li>{text}</li>")
    parts.extend(
        [
            "</ul>",
            f"<p class=\"human-take\">{_escape(take)}</p>",
            "</article>",
        ]
    )
    return "\n".join(parts)


def promo_atoms_from_fact_pack(
    brief: Dict[str, Any],
    *,
    allow_links_in_first_post: bool = True,
) -> Dict[str, Any]:
    """X quote/thread promo atoms from the same frozen fact-pack."""
    pack = brief.get("fact_pack") or {}
    claims = pack.get("claims") or []
    citations = brief.get("citations") or []
    snippets = []
    for claim in claims[:5]:
        if isinstance(claim, dict):
            snippets.append(str(claim.get("text") or claim.get("claim") or ""))
        else:
            snippets.append(str(claim))
    if not snippets:
        snippets = [str(b.get("text") or "") for b in (brief.get("bullets") or [])[:5]]
    snippets = [s.strip() for s in snippets if s and s.strip()]
    quote = snippets[0] if snippets else str(brief.get("topic") or "")
    thread = []
    for idx, snippet in enumerate(snippets, start=1):
        thread.append(f"{idx}/ {snippet}")
    urls = []
    if allow_links_in_first_post:
        for citation in citations:
            url = str(citation.get("url") or "")
            if url:
                urls.append(url)
        if urls and thread:
            thread[-1] = f"{thread[-1]} {urls[0]}"
    else:
        # Never inject links into X promo atoms when the project forbids them.
        quote = URL_STRIP_RE.sub("", quote).strip()
        thread = [URL_STRIP_RE.sub("", item).strip() for item in thread]
    return {
        "quote": quote,
        "thread": thread,
        "citations": citations,
        "links_included": bool(urls) and allow_links_in_first_post,
    }


URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)


class CoWriteService:
    def __init__(
        self,
        store: Any,
        *,
        verifier: Optional[UrlVerifier] = None,
        project_manager: Any = None,
    ):
        self.store = store
        self.verifier = verifier or UrlVerifier()
        self.project_manager = project_manager

    def generate(
        self,
        project_id: str,
        *,
        topic: str = "",
        format: str = "newsletter",
        human_intro: str = "",
        human_take: str = "",
        include_promo: bool = True,
        materials: Optional[Sequence[Any]] = None,
    ) -> Dict[str, Any]:
        records = list(materials) if materials is not None else (
            self.store.list_source_material_records(project_id=project_id) or []
        )
        mined = mine_verified_sources(records, verifier=self.verifier)
        brief = build_cowrite_brief(topic=topic, format=format, mined=mined)
        html_body = compile_cowrite_html(
            brief, human_intro=human_intro, human_take=human_take
        )
        constraints = {}
        try:
            constraints = load_platform_constraints(self.store, project_id)
        except Exception:
            constraints = {"allow_links_in_first_post": True}
        promo = None
        if include_promo:
            promo = promo_atoms_from_fact_pack(
                brief,
                allow_links_in_first_post=bool(
                    constraints.get("allow_links_in_first_post", True)
                ),
            )
        rationale = (
            f"Co-write {format} from {len(mined.get('sources') or [])} verified sources"
        )
        return {
            "success": True,
            "project_id": project_id,
            "mode": "co_write",
            "format": format,
            "brief": brief,
            "html": html_body,
            "promo_atoms": promo,
            "rationale": rationale,
            "source_citations": brief.get("citations") or [],
            "dropped_urls": mined.get("dropped") or [],
            "content": html_body,
        }
