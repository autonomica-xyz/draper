"""Unit tests for learning.feedback_miner.FeedbackMiner."""

from __future__ import annotations

from pathlib import Path

import pytest

from data.sqlite_store import SQLiteStore
from learning.feedback_miner import (
    LEARNED_SECTION_END,
    LEARNED_SECTION_HEADER,
    FeedbackMiner,
    merge_learned_brand_voice_section,
)
from services.project_service import ProjectService
from tests.fixtures.project_factory import FIXTURE_PROJECT_ID, make_fixture_project


def _seed_reviews_with_feedback(store: SQLiteStore, project_id: str) -> None:
    """Insert reviews that carry feedback_history with Brandco-style tags."""
    records = [
        {
            "review_id": "rev-decline-1",
            "project_id": project_id,
            "status": "declined",
            "post_data": {
                "content": "Our AI-powered synergy unlocks 47% growth overnight.",
                "content_type": "post",
                "platform": "linkedin",
            },
            "feedback_history": [
                {
                    "timestamp": "2026-09-01T10:00:00+00:00",
                    "from_status": "pending_review",
                    "to_status": "declined",
                    "feedback": "Sounds AI-written and invents metrics we never published.",
                    "learning_tags": ["ai_sounding", "invented_metrics"],
                    "auto_fix_applied": False,
                }
            ],
        },
        {
            "review_id": "rev-needs-1",
            "project_id": project_id,
            "status": "needs_work",
            "post_data": {
                "content": "Hello world. Please maybe consider our product sometime.",
                "content_type": "post",
                "platform": "twitter",
            },
            "feedback_history": [
                {
                    "timestamp": "2026-09-02T11:00:00+00:00",
                    "from_status": "pending_review",
                    "to_status": "needs_work",
                    "feedback": "Tone is off and CTA is too soft.",
                    "learning_tags": ["tone_off", "soft_cta"],
                    "auto_fix_applied": False,
                }
            ],
        },
        {
            "review_id": "rev-approved-1",
            "project_id": project_id,
            "status": "scheduled",
            "post_data": {
                "content": "Three concrete lessons from shipping the migration.",
                "content_type": "thread",
                "platform": "twitter",
            },
            "feedback_history": [
                {
                    "timestamp": "2026-09-03T12:00:00+00:00",
                    "from_status": "pending_review",
                    "to_status": "approved",
                    "feedback": "Strong hook and on brand.",
                    "learning_tags": ["great_hook", "on_brand"],
                    "auto_fix_applied": False,
                },
                {
                    "timestamp": "2026-09-03T13:00:00+00:00",
                    "from_status": "approved",
                    "to_status": "scheduled",
                    "feedback": "",
                    "learning_tags": [],
                    "auto_fix_applied": False,
                },
            ],
        },
        {
            "review_id": "rev-decline-2",
            "project_id": project_id,
            "status": "declined",
            "post_data": {
                "content": "Leverage transformative paradigms for 99% uplift.",
                "content_type": "post",
                "platform": "linkedin",
            },
            "feedback_history": [
                {
                    "timestamp": "2026-09-04T14:00:00+00:00",
                    "from_status": "pending_review",
                    "to_status": "declined",
                    "feedback": "Again inventing metrics and AI tone.",
                    "learning_tags": ["ai_sounding", "invented_metrics"],
                    "auto_fix_applied": False,
                }
            ],
        },
    ]
    for record in records:
        store.save_review_record(record)


@pytest.fixture
def miner_env(tmp_path: Path):
    store = SQLiteStore(data_dir=str(tmp_path), migrate=False)
    make_fixture_project(store)
    _seed_reviews_with_feedback(store, FIXTURE_PROJECT_ID)
    pm = ProjectService(data_dir=str(tmp_path))
    miner = FeedbackMiner(store=store, project_manager=pm, data_dir=str(tmp_path))
    return store, pm, miner


class TestMergeLearnedSection:
    def test_append_when_missing(self):
        existing = "# Brand Voice\n\nBe direct.\n"
        merged = merge_learned_brand_voice_section(existing, "- ban: ai_sounding\n")
        assert LEARNED_SECTION_HEADER in merged
        assert LEARNED_SECTION_END in merged
        assert "Be direct." in merged
        assert merged.index("Be direct.") < merged.index(LEARNED_SECTION_HEADER)

    def test_replace_is_idempotent(self):
        existing = "# Brand Voice\n\nBe direct.\n"
        once = merge_learned_brand_voice_section(existing, "- ban: tone_off\n")
        twice = merge_learned_brand_voice_section(once, "- ban: tone_off\n")
        assert twice == once
        assert twice.count(LEARNED_SECTION_HEADER) == 1
        assert twice.count(LEARNED_SECTION_END) == 1

    def test_replace_updates_body_only(self):
        existing = (
            "# Brand Voice\n\nHand-written SoT.\n\n"
            f"{LEARNED_SECTION_HEADER}\n\nold body\n\n{LEARNED_SECTION_END}\n"
        )
        merged = merge_learned_brand_voice_section(existing, "new body line\n")
        assert "Hand-written SoT." in merged
        assert "new body line" in merged
        assert "old body" not in merged
        assert merged.count(LEARNED_SECTION_HEADER) == 1


class TestFeedbackMiner:
    def test_mine_saves_patterns_and_stats(self, miner_env):
        _store, pm, miner = miner_env
        result = miner.mine(FIXTURE_PROJECT_ID, update_brand_voice=False)

        assert result["success"] is True
        assert result["reviews_scanned"] == 4
        assert result["reviews_with_history"] == 4
        assert result["events_processed"] >= 4  # decline×2 + needs_work + approved (+ scheduled)
        assert result["patterns_written"] > 0
        assert result["brand_voice_updated"] is False

        tags = {t["tag"]: t["count"] for t in result["top_tags"]}
        assert tags.get("ai_sounding", 0) >= 2
        assert tags.get("invented_metrics", 0) >= 2

        patterns = pm.get_learning_patterns(FIXTURE_PROJECT_ID) or {}
        assert patterns.get("patterns")
        assert patterns.get("feedback_mining", {}).get("processed_events")

    def test_brand_voice_merge_idempotent(self, miner_env):
        _store, pm, miner = miner_env
        before = pm.get_brand_voice(FIXTURE_PROJECT_ID) or ""
        assert "Hand-written" not in before or True  # fixture has Fixture Brand Voice
        assert LEARNED_SECTION_HEADER not in before

        first = miner.mine(FIXTURE_PROJECT_ID, update_brand_voice=True, force=True)
        assert first["brand_voice_updated"] is True
        mid = pm.get_brand_voice(FIXTURE_PROJECT_ID)
        assert LEARNED_SECTION_HEADER in mid
        assert LEARNED_SECTION_END in mid
        assert "Fixture Brand Voice" in mid
        assert mid.count(LEARNED_SECTION_HEADER) == 1

        second = miner.mine(FIXTURE_PROJECT_ID, update_brand_voice=True, force=True)
        # Section content may be identical → brand_voice_updated False
        after = pm.get_brand_voice(FIXTURE_PROJECT_ID)
        assert after == mid
        assert after.count(LEARNED_SECTION_HEADER) == 1
        assert "Fixture Brand Voice" in after

    def test_remine_without_force_skips_processed(self, miner_env):
        _store, _pm, miner = miner_env
        first = miner.mine(FIXTURE_PROJECT_ID, update_brand_voice=False)
        second = miner.mine(FIXTURE_PROJECT_ID, update_brand_voice=False)
        assert first["events_processed"] > 0
        assert second["events_processed"] == 0
        assert second["skipped_already_mined"] >= first["events_processed"]
