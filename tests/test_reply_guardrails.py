"""Unit tests for services/reply_guardrails.py (reply pacing + safety)."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from data.sqlite_store import SQLiteStore
from services.reply_guardrails import (
    AUTHOR_CAP_EXCEEDED,
    BRAND_BAN_VIOLATION,
    CROSS_BRAND_MENTION,
    DAILY_CAP_EXCEEDED,
    DEFAULT_REPLY_GUARDRAILS,
    LINK_NOT_ALLOWED,
    MIN_SPACING_VIOLATION,
    NEAR_DUPLICATE,
    ReplyGuardrailsError,
    ReplyGuardrailsService,
    find_links,
    similarity,
)
from services.project_service import ProjectService


@pytest.fixture
def store(project_data_dir):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    return pm.create_project("Guardrails Test", platforms=["twitter"])


def _make_reply(
    store,
    project_id,
    *,
    content="great point!",
    author="target",
    scheduled_at=None,
    created_at=None,
    review_id=None,
):
    record = {
        "review_id": review_id,
        "project_id": project_id,
        "status": "scheduled" if scheduled_at else "pending_review",
        "post_data": {
            "project_id": project_id,
            "platform": "twitter",
            "content_type": "reply",
            "content": content,
            "reply_to_url": f"https://x.com/{author}/status/1{abs(hash(content)) % 100000}",
            "reply_target_author": author,
        },
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
    }
    if scheduled_at:
        record["scheduled_at"] = scheduled_at
    store.save_review_record(record)
    return record


class TestDefaultsAndConfig:
    def test_defaults_match_spec(self):
        assert DEFAULT_REPLY_GUARDRAILS["daily_cap"] == 12
        assert DEFAULT_REPLY_GUARDRAILS["min_spacing_minutes"] == 20
        assert DEFAULT_REPLY_GUARDRAILS["jitter_minutes"] == 10
        assert DEFAULT_REPLY_GUARDRAILS["max_per_author_per_day"] == 1
        assert DEFAULT_REPLY_GUARDRAILS["allow_links"] is False
        assert DEFAULT_REPLY_GUARDRAILS["duplicate_similarity_threshold"] == 0.8
        assert DEFAULT_REPLY_GUARDRAILS["duplicate_check_window"] == 50

    def test_project_settings_override_defaults(self, pm, store, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"daily_cap": 3, "allow_links": True}
        pm.save_project_settings(project.project_id, settings)

        service = ReplyGuardrailsService(project_manager=pm, store=store)
        config = service.resolve_config(project.project_id)
        assert config["daily_cap"] == 3
        assert config["allow_links"] is True
        assert config["min_spacing_minutes"] == 20  # untouched default


class TestContentChecks:
    def test_links_blocked_by_default(self, pm, store, project):
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id, "check this https://example.com out"
        )
        codes = [v.code for v in violations]
        assert LINK_NOT_ALLOWED in codes

    def test_links_allowed_when_configured(self, pm, store, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"allow_links": True}
        pm.save_project_settings(project.project_id, settings)
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id, "check this https://example.com out"
        )
        assert LINK_NOT_ALLOWED not in [v.code for v in violations]

    def test_banned_phrase_and_claim(self, pm, store, project):
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        codes = [
            v.code
            for v in service.validate_reply(
                project.project_id, "totally risk-free gains, 100% guaranteed"
            )
        ]
        assert BRAND_BAN_VIOLATION in codes

    def test_configured_banned_phrase(self, pm, store, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"banned_phrases": ["moonboi"]}
        pm.save_project_settings(project.project_id, settings)
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(project.project_id, "nice moonboi take")
        assert any(v.detail.get("phrase") == "moonboi" for v in violations)

    def test_cross_brand_mention_block(self, pm, store, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"cross_brand_mentions": ["@competitor", "EvilCorp"]}
        pm.save_project_settings(project.project_id, settings)
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        codes = [
            v.code
            for v in service.validate_reply(project.project_id, "unlike @competitor this works")
        ]
        assert CROSS_BRAND_MENTION in codes
        codes2 = [
            v.code
            for v in service.validate_reply(project.project_id, "agreed, EvilCorp misses this")
        ]
        assert CROSS_BRAND_MENTION in codes2

    def test_near_duplicate_blocked_vs_recent_reply(self, pm, store, project):
        _make_reply(store, project.project_id, content="keyboard-first editors in the browser are neat")
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id, "keyboard-first editors in the browser are neat!"
        )
        assert any(v.code == NEAR_DUPLICATE for v in violations)

    def test_different_reply_passes_duplicate_check(self, pm, store, project):
        _make_reply(store, project.project_id, content="keyboard-first editors in the browser are neat")
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id, "the caching argument cuts the other way here"
        )
        assert not any(v.code == NEAR_DUPLICATE for v in violations)

    def test_duplicate_window_respects_config(self, pm, store, project):
        _make_reply(store, project.project_id, content="the exact same take as before")
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"duplicate_check_window": 0}
        pm.save_project_settings(project.project_id, settings)
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(project.project_id, "the exact same take as before")
        assert not any(v.code == NEAR_DUPLICATE for v in violations)


class TestPacingChecks:
    def test_daily_cap_enforced(self, pm, store, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"daily_cap": 2}
        pm.save_project_settings(project.project_id, settings)
        when = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        _make_reply(store, project.project_id, scheduled_at=when.isoformat(), author="a")
        _make_reply(
            store,
            project.project_id,
            scheduled_at=(when + timedelta(hours=1)).isoformat(),
            author="b",
        )
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id,
            "another reply",
            "c",
            check_pacing=True,
            scheduled_at=when + timedelta(hours=2),
        )
        assert any(v.code == DAILY_CAP_EXCEEDED for v in violations)

    def test_min_spacing_enforced(self, pm, store, project):
        when = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        _make_reply(store, project.project_id, scheduled_at=when.isoformat(), author="a")
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id,
            "spaced reply",
            "b",
            check_pacing=True,
            scheduled_at=when + timedelta(minutes=10),
        )
        assert any(v.code == MIN_SPACING_VIOLATION for v in violations)
        ok = service.validate_reply(
            project.project_id,
            "spaced reply",
            "b",
            check_pacing=True,
            scheduled_at=when + timedelta(minutes=25),
        )
        assert not any(v.code == MIN_SPACING_VIOLATION for v in ok)

    def test_max_one_reply_per_author_per_day(self, pm, store, project):
        when = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        _make_reply(store, project.project_id, scheduled_at=when.isoformat(), author="repeat")
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        violations = service.validate_reply(
            project.project_id,
            "same author again",
            "@repeat",  # handle normalization
            check_pacing=True,
            scheduled_at=when + timedelta(hours=3),
        )
        assert any(v.code == AUTHOR_CAP_EXCEEDED for v in violations)

    def test_other_projects_history_is_isolated(self, pm, store, project):
        other = pm.create_project("Other Project", platforms=["twitter"])
        when = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        _make_reply(
            store,
            other.project_id,
            scheduled_at=when.isoformat(),
            author="a",
            content="same text exactly here",
        )
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        # Same content, same author, different project: no violation.
        violations = service.validate_reply(
            project.project_id,
            "same text exactly here",
            "a",
            check_pacing=True,
            scheduled_at=when + timedelta(minutes=5),
        )
        assert violations == []


class TestScheduleComputation:
    def test_compute_time_honors_spacing_and_jitter(self, pm, store, project):
        when = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        _make_reply(store, project.project_id, scheduled_at=when.isoformat(), author="a")
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        rng = random.Random(42)
        slot = service.compute_schedule_time(
            project.project_id, now=when + timedelta(minutes=5), rng=rng
        )
        earliest = when + timedelta(minutes=20)
        latest = earliest + timedelta(minutes=10)
        assert earliest <= slot <= latest

    def test_compute_time_keeps_preferred_future_time(self, pm, store, project):
        now = datetime(2026, 10, 16, 8, 0, tzinfo=timezone.utc)
        preferred = now + timedelta(hours=3)
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        slot = service.compute_schedule_time(
            project.project_id, preferred, now=now, rng=random.Random(1)
        )
        assert preferred <= slot <= preferred + timedelta(minutes=10)


class TestHelpers:
    def test_similarity_identical(self):
        assert similarity("same words", "same words") == 1.0

    def test_similarity_disjoint(self):
        assert similarity("alpha beta", "omega delta") < 0.4

    def test_similarity_ignores_mentions_and_urls(self):
        assert similarity("@bob check https://x.com/post", "@alice see https://example.com") < 0.4

    def test_find_links(self):
        assert find_links("see https://x.com/a and www.foo.bar") == [
            "https://x.com/a",
            "www.foo.bar",
        ]

    def test_ensure_reply_allowed_raises_with_all_codes(self, pm, store, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"cross_brand_mentions": ["@competitor"]}
        pm.save_project_settings(project.project_id, settings)
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        with pytest.raises(ReplyGuardrailsError) as excinfo:
            service.ensure_reply_allowed(
                project.project_id,
                "buy now https://spam.example risk-free @competitor",
            )
        assert LINK_NOT_ALLOWED in str(excinfo.value)
        assert BRAND_BAN_VIOLATION in str(excinfo.value)
        assert CROSS_BRAND_MENTION in str(excinfo.value)
