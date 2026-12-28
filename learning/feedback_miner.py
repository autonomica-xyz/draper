#!/usr/bin/env python3
"""Mine review feedback_history into learning_patterns (+ optional brand_voice section).

Separate from Idea Lab ``mine_ideas`` / ``run_mining`` (materials → ideas).
This job backfills PatternExtractor from historical approve / needs_work /
decline transitions and optionally merges a clearly marked auto section into
brand_voice.md without wiping hand-written source-of-truth content.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from learning.pattern_extractor import PatternExtractor

LEARNED_SECTION_HEADER = "## Learned from review feedback (auto)"
LEARNED_SECTION_END = "<!-- /learned-from-review-feedback -->"

# Map feedback_history to_status → PatternExtractor status arg
_STATUS_MAP = {
    "approved": "approved",
    "scheduled": "approved",
    "published": "approved",
    "needs_work": "needs_work",
    "declined": "declined",
}

_NEGATIVE_STATUSES = frozenset({"needs_work", "declined"})
_POSITIVE_STATUSES = frozenset({"approved"})

# Human-readable ban lines for high-frequency negative review tags
_TAG_BAN_LINES = {
    "ai_sounding": "Avoid AI-sounding / robotic phrasing",
    "tone_off": "Keep tone on-brand; do not drift off-voice",
    "formatting": "Respect platform formatting and structure",
    "weak_hook": "Do not open with a weak or generic hook",
    "too_generic": "Be specific; avoid vague generic claims",
    "too_long": "Keep length appropriate for the format",
    "no_value": "Every post must deliver clear value or insight",
    "unclear": "Make the message unambiguous",
    "personal_voice": "Write with authentic personal voice (not corporate bland)",
    "invented_metrics": "Never invent metrics; only use grounded numbers",
    "brand_voice": "Stay inside brand voice guidelines",
    "soft_cta": "Use a clear, appropriately strong CTA when one is needed",
    "language": "Fix language / wording issues called out in review",
    "off_theme": "Stay on theme with brand pillars and strategy",
}

_DEFAULT_MIN_TAG_FREQ = 2
_MAX_EXAMPLE_CHARS = 160
_MAX_EXAMPLES_PER_TAG = 3
_MAX_TOP_TAGS = 15


def _event_key(review_id: str, event: Dict[str, Any]) -> str:
    ts = event.get("timestamp") or ""
    to_status = event.get("to_status") or ""
    return f"{review_id}|{ts}|{to_status}"


def _map_status(to_status: str) -> Optional[str]:
    if not to_status:
        return None
    return _STATUS_MAP.get(str(to_status).strip().lower())


def _shorten(text: str, limit: int = _MAX_EXAMPLE_CHARS) -> str:
    text = (text or "").strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _post_data_from_record(record: Dict[str, Any]) -> Dict[str, Any]:
    post = record.get("post_data")
    if isinstance(post, dict) and post:
        return post
    # Fallback shape some older records use
    content = record.get("content")
    if isinstance(content, str):
        return {
            "content": content,
            "content_type": record.get("content_type") or "",
            "platform": record.get("platform") or "",
        }
    if isinstance(content, dict):
        text = content.get("text") or ""
        return {
            "content": text,
            "content_type": record.get("content_type") or "",
            "platform": record.get("platform") or "",
        }
    return {
        "content": "",
        "content_type": record.get("content_type") or "",
        "platform": record.get("platform") or "",
    }


def merge_learned_brand_voice_section(existing: str, section_body: str) -> str:
    """Replace or append the auto-learned section; leave hand-written SoT intact.

    Idempotent: re-running with the same body yields the same markdown.
    """
    existing = existing or ""
    block = f"{LEARNED_SECTION_HEADER}\n\n{section_body.rstrip()}\n\n{LEARNED_SECTION_END}\n"
    pattern = re.compile(
        re.escape(LEARNED_SECTION_HEADER) + r".*?" + re.escape(LEARNED_SECTION_END),
        re.DOTALL,
    )
    if pattern.search(existing):
        return pattern.sub(block.rstrip(), existing).rstrip() + "\n"
    if existing.strip():
        return existing.rstrip() + "\n\n" + block
    return block


def build_learned_section_markdown(
    tag_counts: Counter,
    failure_examples: Dict[str, List[str]],
    success_examples: Dict[str, List[str]],
    min_tag_freq: int = _DEFAULT_MIN_TAG_FREQ,
) -> str:
    """Build markdown bans / few-shots from aggregated feedback."""
    lines: List[str] = [
        "_Auto-generated from review feedback_history. Do not edit by hand; "
        "re-run ``mine_feedback_learning`` to refresh._",
        "",
    ]

    neg_tags = [
        (tag, n)
        for tag, n in tag_counts.most_common()
        if n >= min_tag_freq and tag in _TAG_BAN_LINES
    ]
    # Also include high-freq tags not in the map
    for tag, n in tag_counts.most_common():
        if n >= min_tag_freq and tag not in _TAG_BAN_LINES:
            neg_tags.append((tag, n))

    if neg_tags:
        lines.append("### Learned bans (high-frequency negative tags)")
        lines.append("")
        for tag, n in neg_tags[:_MAX_TOP_TAGS]:
            ban = _TAG_BAN_LINES.get(tag, f"Avoid recurring issue: `{tag}`")
            lines.append(f"- **{tag}** (×{n}): {ban}")
            for ex in (failure_examples.get(tag) or [])[:_MAX_EXAMPLES_PER_TAG]:
                lines.append(f"  - Failure example: {ex}")
        lines.append("")

    # Success few-shots from positive tags if any
    pos_with_examples = [
        (tag, exs)
        for tag, exs in success_examples.items()
        if exs and tag_counts.get(tag, 0) >= min_tag_freq
    ]
    if pos_with_examples:
        lines.append("### Success few-shots")
        lines.append("")
        for tag, exs in pos_with_examples[:_MAX_TOP_TAGS]:
            lines.append(f"- **{tag}** (×{tag_counts.get(tag, 0)}):")
            for ex in exs[:_MAX_EXAMPLES_PER_TAG]:
                lines.append(f"  - {ex}")
        lines.append("")

    if len(lines) <= 3:
        lines.append("_No high-frequency tags yet; keep reviewing with learning_tags._")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


class FeedbackMiner:
    """Scan project reviews and extract learning from feedback_history."""

    def __init__(
        self,
        data_dir: Optional[str] = None,
        store=None,
        project_manager=None,
        pattern_extractor: Optional[PatternExtractor] = None,
    ):
        if data_dir is None and store is not None:
            data_dir = str(getattr(store, "data_dir", None) or "")
        if not data_dir:
            import os

            env_dir = os.environ.get("DRAPER_DATA_DIR")
            if env_dir:
                data_dir = env_dir
            else:
                data_dir = str(Path(__file__).resolve().parent.parent / "data")

        self.data_dir = Path(data_dir)
        if store is not None:
            self.store = store
        else:
            from data.sqlite_store import SQLiteStore

            self.store = SQLiteStore(data_dir=str(self.data_dir))

        if project_manager is not None:
            self.project_manager = project_manager
        else:
            from projects.manager import ProjectManager

            self.project_manager = ProjectManager(data_dir=str(self.data_dir))

        if pattern_extractor is not None:
            self.extractor = pattern_extractor
        else:
            # PatternExtractor treats base_dir as repo root and data as base/data.
            # When callers pass the data dir directly, parent is the logical root.
            base = self.data_dir.parent if self.data_dir.name == "data" else self.data_dir
            self.extractor = PatternExtractor(
                base_dir=str(base),
                data_dir=str(self.data_dir),
            )

    def mine(
        self,
        project_id: str,
        update_brand_voice: bool = False,
        min_tag_freq: int = _DEFAULT_MIN_TAG_FREQ,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Mine feedback_history for ``project_id``.

        Args:
            project_id: Target project.
            update_brand_voice: If True, merge the auto-learned markdown section
                into brand_voice (idempotent replace of that section only).
            min_tag_freq: Minimum tag count to include in the learned bans block.
            force: If True, re-process events already recorded as mined.

        Returns:
            Stats dict: reviews_scanned, events_processed, patterns_written,
            top_tags, brand_voice_updated, skipped_already_mined.
        """
        if not project_id or not self.project_manager.get_project(project_id):
            raise ValueError(f"project_id is required and must exist: {project_id!r}")

        reviews = self.store.list_review_records(project_id=project_id) or []
        learning = self.project_manager.get_learning_patterns(project_id) or {}
        if not isinstance(learning, dict):
            learning = {"patterns": {}}
        learning.setdefault("patterns", {})
        mining_meta = learning.setdefault("feedback_mining", {})
        processed: set = set(mining_meta.get("processed_events") or [])

        tag_counts: Counter = Counter()
        failure_examples: Dict[str, List[str]] = {}
        success_examples: Dict[str, List[str]] = {}

        events_processed = 0
        patterns_written = 0
        skipped_already_mined = 0
        reviews_with_history = 0
        reply_events = 0

        for record in reviews:
            history = record.get("feedback_history") or []
            if not history:
                continue
            reviews_with_history += 1
            review_id = str(record.get("review_id") or "")
            post_data = _post_data_from_record(record)
            is_reply = (
                post_data.get("content_type") == "reply"
                or post_data.get("kind") == "reply"
                or bool(post_data.get("reply_to_url"))
            )

            for event in history:
                if not isinstance(event, dict):
                    continue
                mapped = _map_status(event.get("to_status") or "")
                if not mapped:
                    continue
                if is_reply or "kind=reply" in (event.get("learning_tags") or []):
                    reply_events += 1

                key = _event_key(review_id, event)
                if not force and key in processed:
                    skipped_already_mined += 1
                    # Still aggregate tags for brand_voice section from all events
                    self._aggregate_event(
                        event, mapped, tag_counts, failure_examples, success_examples
                    )
                    continue

                feedback = event.get("feedback") or ""
                tags = list(event.get("learning_tags") or [])
                saved = self.extractor.extract_and_save_patterns(
                    post_data,
                    mapped,
                    project_id,
                    feedback=feedback,
                    tags=tags,
                )
                patterns_written += len(saved or [])
                events_processed += 1
                processed.add(key)

                self._aggregate_event(event, mapped, tag_counts, failure_examples, success_examples)

        # Persist mining cursor (reload patterns after extractor writes)
        learning = self.project_manager.get_learning_patterns(project_id) or learning
        if not isinstance(learning, dict):
            learning = {"patterns": {}}
        learning.setdefault("patterns", {})
        # Cap processed list growth
        processed_list = sorted(processed)
        if len(processed_list) > 5000:
            processed_list = processed_list[-5000:]
        learning["feedback_mining"] = {
            "processed_events": processed_list,
            "last_mine_events": events_processed,
            "last_mine_patterns": patterns_written,
        }
        self.project_manager.save_learning_patterns(project_id, learning)

        brand_voice_updated = False
        learned_markdown = build_learned_section_markdown(
            tag_counts,
            failure_examples,
            success_examples,
            min_tag_freq=min_tag_freq,
        )
        if update_brand_voice:
            existing = self.project_manager.get_brand_voice(project_id) or ""
            merged = merge_learned_brand_voice_section(existing, learned_markdown)
            if merged != existing:
                self.project_manager.save_brand_voice(project_id, merged)
                brand_voice_updated = True
            elif LEARNED_SECTION_HEADER in existing:
                # Section already identical — still counts as present/current
                brand_voice_updated = False
            # Mirror file so MCP get_brand_voice (legacy file path) stays in sync
            # with KV (canonical for generators / ProjectService).
            voice_path = self.data_dir / "projects" / project_id / "brand_voice.md"
            try:
                voice_path.parent.mkdir(parents=True, exist_ok=True)
                current = voice_path.read_text() if voice_path.exists() else ""
                if current != merged:
                    voice_path.write_text(merged)
            except OSError:
                pass

        top_tags = [{"tag": t, "count": c} for t, c in tag_counts.most_common(_MAX_TOP_TAGS)]

        return {
            "success": True,
            "project_id": project_id,
            "reviews_scanned": len(reviews),
            "reviews_with_history": reviews_with_history,
            "events_processed": events_processed,
            "reply_events": reply_events,
            "patterns_written": patterns_written,
            "skipped_already_mined": skipped_already_mined,
            "top_tags": top_tags,
            "brand_voice_updated": brand_voice_updated,
            "update_brand_voice": bool(update_brand_voice),
            "learned_section_preview": learned_markdown[:500],
        }

    @staticmethod
    def _aggregate_event(
        event: Dict[str, Any],
        mapped_status: str,
        tag_counts: Counter,
        failure_examples: Dict[str, List[str]],
        success_examples: Dict[str, List[str]],
    ) -> None:
        tags = list(event.get("learning_tags") or [])
        feedback = _shorten(event.get("feedback") or "")
        for tag in tags:
            if not tag:
                continue
            tag_counts[tag] += 1
            if mapped_status in _NEGATIVE_STATUSES and feedback:
                bucket = failure_examples.setdefault(tag, [])
                if feedback not in bucket and len(bucket) < _MAX_EXAMPLES_PER_TAG:
                    bucket.append(feedback)
            elif mapped_status in _POSITIVE_STATUSES and feedback:
                bucket = success_examples.setdefault(tag, [])
                if feedback not in bucket and len(bucket) < _MAX_EXAMPLES_PER_TAG:
                    bucket.append(feedback)


__all__ = [
    "FeedbackMiner",
    "LEARNED_SECTION_HEADER",
    "LEARNED_SECTION_END",
    "build_learned_section_markdown",
    "merge_learned_brand_voice_section",
]
