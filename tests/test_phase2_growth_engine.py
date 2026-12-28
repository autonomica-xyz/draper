"""Phase 2: quotes, handoff queue, reply targeting, two-pass generation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from data.review_models import ReviewAction
from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from integrations.publishing_provider import PublishErrorCode, PublishRequest
from integrations.typefully_provider import TypefullyProvider
from services.approval_digest import ApprovalDigestService
from services.bot_heuristics import is_bot_account
from services.generation_pipeline import (
    GenerationPipeline,
    cross_provider_warning,
    extract_fact_pack,
    invented_numbers,
)
from services.platform_constraints import save_platform_constraints
from services.pre_publish_gate import MENTION_IN_QUOTES, X_WEIGHTED_LENGTH, PrePublishGate
from services.project_context import ProjectContextService
from services.project_service import ProjectService
from services.publishing_service import ProjectPublishingService
from services.quote_service import QuoteService
from services.reply_guardrails import (
    AUTHOR_WEEK_CAP_EXCEEDED,
    ReplyGuardrailsService,
)
from services.reply_handoff import (
    HANDOFF_EXPIRED,
    HANDOFF_READY,
    ReplyHandoffService,
    compute_best_before,
    is_reply_publish_blocked,
)
from services.reply_service import ReplyService
from services.reply_targeting import ReplyTargetingService
from services.review_workflow_service import ReviewWorkflowService
from services.timeline_provider import NullTimelineProvider, StaticTimelineProvider
from services.truth_lint import TruthLintEngine
from dashboard.middleware.auth import draft_only_blocks_request


CLEAN_QUOTE = "The retention curve is the story, not the signup spike."
QUOTE_URL = "https://x.com/analyst/status/1234567890"


@pytest.fixture
def store(tmp_path):
    return SQLiteStore(data_dir=str(tmp_path), migrate=True)


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    project = pm.create_project("Phase Two", slug="phase-two", platforms=["twitter"])
    settings = pm.get_project_settings(project.project_id)
    settings["social_profiles"] = [
        {
            "platform": "twitter",
            "provider": "typefully",
            "account_id": "typefully_100001_twitter",
            "enabled": True,
        }
    ]
    pm.save_project_settings(project.project_id, settings)
    pm.save_project_secrets(
        project.project_id,
        {"typefully": {"api_key": "test-key", "drafts_enabled": True}},
    )
    return project


def _fake_response(json_data=None, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = json_data or {"id": "draft-123"}
    response.raise_for_status.return_value = None
    response.text = str(json_data or "")
    return response


def _http_error(status, payload):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload
    response.text = str(payload)
    error = requests.exceptions.HTTPError(response=response)
    error.response = response
    return error


class TestQuotePosts:
    def test_typefully_quote_payload_uses_quote_post_url(self):
        provider = TypefullyProvider(api_key="test-key")
        request = PublishRequest(
            content=CLEAN_QUOTE,
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="quote",
            quote_post_url=QUOTE_URL,
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-q1"})
            result = provider.publish(request)
        assert result.success is True
        payload = post.call_args.kwargs["json"]
        assert payload["platforms"]["x"]["posts"] == [
            {"text": CLEAN_QUOTE, "quote_post_url": QUOTE_URL}
        ]
        assert "publish_at" not in payload

    def test_quote_is_never_thread_split(self):
        provider = TypefullyProvider(api_key="test-key")
        request = PublishRequest(
            content="beat one\n\n\n\nbeat two",
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="quote",
            quote_post_url=QUOTE_URL,
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-q2"})
            provider.publish(request)
        payload = post.call_args.kwargs["json"]
        assert len(payload["platforms"]["x"]["posts"]) == 1

    def test_create_quote_runs_gate_and_quote_lint(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        service = QuoteService(fm, project_manager=pm, store=store)
        result = service.create_quote(
            project.project_id,
            CLEAN_QUOTE,
            QUOTE_URL,
            quote_angle="data",
        )
        assert result["success"] is True
        record = fm._load_review_record(result["review_id"])
        assert record["post_data"]["content_type"] == "quote"
        assert record["post_data"]["quote_post_url"] == QUOTE_URL
        assert record["post_data"]["lint_mode"] == "quote"
        lint = TruthLintEngine(store=store).evaluate_record(record)
        assert lint.mode == "quote"

    def test_angle_cooldown_blocks_repeat(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        service = QuoteService(fm, project_manager=pm, store=store)
        first = service.create_quote(
            project.project_id, CLEAN_QUOTE, QUOTE_URL, quote_angle="wit"
        )
        assert first["success"] is True
        second = service.create_quote(
            project.project_id,
            "Another sharp quote about the same tape.",
            "https://x.com/analyst/status/999",
            quote_angle="wit",
        )
        assert second["success"] is False
        assert second["code"] == "quote_angle_cooldown"
        rotated = service.create_quote(
            project.project_id,
            "A different angle on the same print.",
            "https://x.com/analyst/status/1000",
            quote_angle="wit",
            rotate_if_blocked=True,
        )
        assert rotated["success"] is True
        assert rotated["quote"]["quote_angle"] != "wit"

    def test_quote_gate_mentions_and_weighted_length(self, store, project):
        save_platform_constraints(
            store,
            project.project_id,
            {"x_premium": False, "allow_mentions_in_quotes": False},
        )
        gate = PrePublishGate(store=store)
        mentioned = gate.evaluate(
            'They said "ask @rival for the real number" and moved on.',
            platform="twitter",
            content_type="quote",
            project_id=project.project_id,
        )
        assert any(v.code == MENTION_IN_QUOTES for v in mentioned.violations)
        long_quote = gate.evaluate(
            "a" * 281,
            platform="twitter",
            content_type="quote",
            project_id=project.project_id,
        )
        assert any(v.code == X_WEIGHTED_LENGTH for v in long_quote.violations)

    def test_publishing_service_passes_quote_url(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        ctx = ProjectContextService(pm)
        pub = ProjectPublishingService(pm, data_dir=str(store.data_dir), project_context=ctx)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "quote",
                "content": CLEAN_QUOTE,
                "quote_post_url": QUOTE_URL,
                "lint_mode": "quote",
            },
            "TEST",
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-q3"})
            attempt = pub.publish_record(
                record,
                scheduled_at="2030-01-01T12:00:00+00:00",
            )
        assert attempt.result.success is True
        payload = post.call_args.kwargs["json"]
        assert payload["platforms"]["x"]["posts"][0]["quote_post_url"] == QUOTE_URL
        assert payload["publish_at"] == "2030-01-01T12:00:00+00:00"


class TestHandoffQueue:
    def test_detects_policy_block_markers(self):
        assert is_reply_publish_blocked(
            "Typefully API error: 403 - x_policy_reply_publish_blocked"
        )
        assert is_reply_publish_blocked(
            "You can create reply drafts, but publishing or scheduling replies via the API is blocked."
        )
        assert is_reply_publish_blocked("", PublishErrorCode.REPLY_PUBLISH_BLOCKED)

    def test_typefully_403_maps_to_reply_publish_blocked(self):
        provider = TypefullyProvider(api_key="test-key")
        request = PublishRequest(
            content="nice thread",
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="reply",
            reply_to_url="https://x.com/a/status/1",
            scheduled_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )
        error = _http_error(
            403,
            {
                "error": {
                    "code": "x_policy_reply_publish_blocked",
                    "message": (
                        "This is not allowed by X policy. You can create reply drafts, "
                        "but publishing or scheduling replies via the API is blocked."
                    ),
                }
            },
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            response = MagicMock()
            response.status_code = 403
            response.json.return_value = error.response.json.return_value
            response.text = error.response.text
            response.raise_for_status.side_effect = error
            post.return_value = response
            result = provider.publish(request)
        assert result.success is False
        assert result.error_code == PublishErrorCode.REPLY_PUBLISH_BLOCKED

    def test_schedule_falls_back_to_handoff_without_marking_scheduled(
        self, store, pm, project
    ):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        ctx = ProjectContextService(pm)
        pub = ProjectPublishingService(pm, data_dir=str(store.data_dir), project_context=ctx)
        workflow = ReviewWorkflowService(fm, ctx, pub)
        replies = ReplyService(
            fm,
            review_workflow=workflow,
            project_manager=pm,
            store=store,
            publishing_service=pub,
        )
        created = replies.create_reply(
            project.project_id,
            "this is the useful part of the thread",
            "https://x.com/fan/status/55",
            reply_target_author="fan",
        )
        error = _http_error(
            403,
            {
                "error": {
                    "code": "FORBIDDEN",
                    "message": (
                        "This is not allowed by X policy. You can create reply drafts, "
                        "but publishing or scheduling replies via the API is blocked."
                    ),
                }
            },
        )

        def _post(url, *args, **kwargs):
            payload = kwargs.get("json") or {}
            if payload.get("publish_at"):
                response = MagicMock()
                response.status_code = 403
                response.json.return_value = error.response.json.return_value
                response.text = error.response.text
                response.raise_for_status.side_effect = error
                return response
            return _fake_response({"id": "draft-unscheduled"})

        with patch("integrations.typefully_provider.requests.post", side_effect=_post):
            result = replies.schedule_reply(
                created["review_id"],
                scheduled_date="2030-01-02T15:00:00+00:00",
            )
        assert result["success"] is True
        assert result.get("handoff") is True
        record = fm._load_review_record(created["review_id"])
        assert record["status"] != "scheduled"
        assert record.get("scheduled_at") in (None, "")
        queue = ReplyHandoffService(store=store, project_manager=pm, feedback_manager=fm)
        listed = queue.list_queue(project.project_id)
        assert listed["count"] == 1
        card = listed["items"][0]
        assert card["target_url"] == "https://x.com/fan/status/55"
        assert card["reply_text"]
        assert card["why"]
        assert card["best_before"]

    def test_reply_mode_handoff_skips_schedule(self, store, pm, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_mode"] = "handoff"
        pm.save_project_settings(project.project_id, settings)
        fm = FeedbackManager(data_dir=str(store.data_dir))
        ctx = ProjectContextService(pm)
        pub = ProjectPublishingService(pm, data_dir=str(store.data_dir), project_context=ctx)
        workflow = ReviewWorkflowService(fm, ctx, pub)
        replies = ReplyService(
            fm,
            review_workflow=workflow,
            project_manager=pm,
            store=store,
            publishing_service=pub,
        )
        created = replies.create_reply(
            project.project_id,
            "handoff this reply",
            "https://x.com/fan/status/77",
            reply_target_author="fan",
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-h1"})
            result = replies.schedule_reply(created["review_id"])
        assert result["success"] is True
        assert result.get("scheduled") is False
        payload = post.call_args.kwargs["json"]
        assert "publish_at" not in payload
        record = fm._load_review_record(created["review_id"])
        assert record["status"] != "scheduled"

    def test_handoff_ttl_expires_stale_cards(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        service = ReplyHandoffService(store=store, project_manager=pm, feedback_manager=fm)
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "reply",
                "content": "stale reply",
                "reply_to_url": "https://x.com/old/status/1",
                "reply_target_author": "old",
            },
            "TEST",
        )
        service.enqueue_from_review(
            record,
            now=now - timedelta(hours=5),
            target_meta={"created_at": (now - timedelta(hours=6)).isoformat()},
        )
        expired = service.expire_stale(project.project_id, now=now)
        assert expired == 1
        listed = service.list_queue(project.project_id, status=HANDOFF_READY, now=now)
        assert listed["count"] == 0
        archived = service.list_queue(project.project_id, status=HANDOFF_EXPIRED, expire=False)
        assert archived["count"] == 1

    def test_hot_thread_ttl_is_three_hours(self):
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        best = compute_best_before(
            now=now,
            target_created_at=(now - timedelta(minutes=20)).isoformat(),
        )
        assert best == now + timedelta(hours=3)

    def test_digest_includes_handoff_cards_and_gate_rate(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        handoff = ReplyHandoffService(store=store, project_manager=pm, feedback_manager=fm)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "reply",
                "content": "ready for a human click",
                "reply_to_url": "https://x.com/fan/status/88",
                "reply_target_author": "fan",
            },
            "TEST",
        )
        handoff.enqueue_from_review(record, why="hot mention")
        store.save_gate_event(
            {"project_id": project.project_id, "passed": True, "rejection_tags": []}
        )
        store.save_gate_event(
            {
                "project_id": project.project_id,
                "passed": False,
                "rejection_tags": ["invented_number"],
            }
        )
        digest = ApprovalDigestService(
            project_manager=pm, store=store, feedback_manager=fm
        ).build_digest(project_ids=[project.project_id])
        bucket = digest["projects"][0]
        assert bucket["handoff"]
        assert bucket["handoff"][0]["why"] == "hot mention"
        assert bucket["gate"]["total"] == 2
        assert bucket["gate"]["pass_rate"] == 0.5
        assert bucket["gate"]["top_rejection_tags"][0]["tag"] == "invented_number"


class TestReplyTargetingGuardrails:
    def _enable(self, pm, project, **extra):
        settings = pm.get_project_settings(project.project_id)
        settings["x_search_enabled"] = True
        settings["x_search_user_id"] = "111"
        settings["x_search_keywords"] = ["changelog"]
        settings.update(extra)
        pm.save_project_settings(project.project_id, settings)

    def test_skips_old_overcrowded_and_bot_targets(self, store, pm, project, monkeypatch):
        self._enable(pm, project)
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        now = datetime.now(timezone.utc)
        client = MagicMock()
        client.is_configured.return_value = True
        client.get_mentions.return_value = []
        client.search_recent.return_value = [
            {
                "id": "old",
                "text": "changelog thoughts",
                "created_at": (now - timedelta(hours=5)).isoformat(),
                "author_username": "slow",
                "author_followers": 5000,
                "url": "https://x.com/slow/status/old",
                "reply_count": 2,
            },
            {
                "id": "crowd",
                "text": "changelog thoughts",
                "created_at": (now - timedelta(minutes=10)).isoformat(),
                "author_username": "busy",
                "author_followers": 5000,
                "url": "https://x.com/busy/status/crowd",
                "reply_count": 140,
            },
            {
                "id": "bot",
                "text": "changelog thoughts",
                "created_at": (now - timedelta(minutes=10)).isoformat(),
                "author_username": "airdropbot",
                "author_followers": 12,
                "author_following": 4000,
                "author_bio": "follow back for crypto signals",
                "url": "https://x.com/airdropbot/status/bot",
                "reply_count": 1,
            },
            {
                "id": "ok",
                "text": "changelog thoughts",
                "created_at": (now - timedelta(minutes=10)).isoformat(),
                "author_username": "builder",
                "author_followers": 5000,
                "url": "https://x.com/builder/status/ok",
                "reply_count": 4,
            },
        ]
        service = ReplyTargetingService(
            project_manager=pm,
            store=store,
            client=client,
            timeline_provider=NullTimelineProvider(),
        )
        result = service.find_targets(project.project_id, now=now)
        ids = {item["target_post_id"] for item in result["targets"]}
        assert ids == {"ok"}
        reasons = {item["reason"].split(":")[0] for item in result["skipped"]}
        assert "target_too_old" in reasons
        assert "target_overcrowded" in reasons
        assert "bot_account" in reasons

    def test_live_timeline_dedupe_and_db_fallback(self, store, pm, project, monkeypatch):
        self._enable(pm, project)
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        now = datetime.now(timezone.utc)
        client = MagicMock()
        client.is_configured.return_value = True
        client.get_mentions.return_value = []
        client.search_recent.return_value = [
            {
                "id": "dup",
                "text": "changelog thoughts",
                "created_at": now.isoformat(),
                "author_username": "seen",
                "author_followers": 5000,
                "url": "https://x.com/seen/status/dup",
                "reply_count": 1,
            }
        ]
        live = StaticTimelineProvider(
            [
                {
                    "target_url": "https://x.com/seen/status/dup",
                    "author_handle": "seen",
                    "created_at": now.isoformat(),
                }
            ]
        )
        service = ReplyTargetingService(
            project_manager=pm, store=store, client=client, timeline_provider=live
        )
        result = service.find_targets(project.project_id, now=now)
        assert result["targets"] == []
        assert any("timeline_duplicate:live" in item["reason"] for item in result["skipped"])

        store.save_review_record(
            {
                "review_id": "prior-reply",
                "project_id": project.project_id,
                "status": "published",
                "created_at": now.isoformat(),
                "post_data": {
                    "project_id": project.project_id,
                    "content_type": "reply",
                    "content": "already replied",
                    "reply_to_url": "https://x.com/seen/status/dup",
                    "reply_target_author": "seen",
                },
            }
        )
        fallback = ReplyTargetingService(
            project_manager=pm,
            store=store,
            client=client,
            timeline_provider=NullTimelineProvider(),
        )
        db_result = fallback.find_targets(project.project_id, now=now)
        assert db_result["targets"] == []
        assert any("timeline_duplicate:db" in item["reason"] for item in db_result["skipped"])

    def test_rolling_seven_day_author_cap(self, store, pm, project):
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        now = datetime.now(timezone.utc)
        for idx in range(3):
            store.save_review_record(
                {
                    "review_id": f"week-{idx}",
                    "project_id": project.project_id,
                    "status": "scheduled",
                    "scheduled_at": (now - timedelta(days=idx + 1)).isoformat(),
                    "created_at": (now - timedelta(days=idx + 1)).isoformat(),
                    "post_data": {
                        "project_id": project.project_id,
                        "content_type": "reply",
                        "content": f"prior {idx}",
                        "reply_target_author": "repeat",
                        "reply_to_url": f"https://x.com/repeat/status/{idx}",
                    },
                }
            )
        violations = service.check_pacing(
            project.project_id,
            reply_target_author="repeat",
            scheduled_at=now,
            now=now,
        )
        assert any(v.code == AUTHOR_WEEK_CAP_EXCEEDED for v in violations)

    def test_bot_heuristics_are_configurable(self):
        candidate = {
            "author_username": "helper",
            "author_bio": "gm",
            "author_followers": 10,
            "author_following": 10,
            "text": "hello",
        }
        flagged, _ = is_bot_account(candidate, {"enabled": True, "handle_patterns": ["helper"]})
        assert flagged is True
        flagged, _ = is_bot_account(candidate, {"enabled": False})
        assert flagged is False


class TestTwoPassGeneration:
    def test_frozen_claims_block_invented_numbers(self):
        pack = extract_fact_pack(
            [{"content": "ARR is $12.4M according to the dashboard.", "material_id": "sm1"}]
        )
        assert "$12.4M" in pack["numbers"] or "12.4M" in "".join(pack["numbers"])
        invented = invented_numbers("ARR just hit $99M overnight.", pack)
        assert invented

    def test_critic_rewrite_then_pass(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        drafts = iter(
            [
                "ARR hit $99M and that changes everything.",
                "ARR is $12.4M on the dashboard, and the retention curve is the story.",
            ]
        )

        def writer(prompt: str) -> str:
            return next(drafts)

        def critic(prompt: str) -> str:
            return (
                '{"scores": {"factual_grounding": 9, "non_ai_voice": 8, "brand_fit": 8, '
                '"originality": 8, "hook_strength": 8}, "overall": 8.2, '
                '"rejection_tags": [], "feedback": "ok"}'
            )

        pipeline = GenerationPipeline(
            store=store,
            project_manager=pm,
            feedback_manager=fm,
            writer=writer,
            critic=critic,
        )
        result = pipeline.run(
            project.project_id,
            source_material=[{"content": "ARR is $12.4M according to the dashboard."}],
        )
        assert result["success"] is True
        assert result["rounds"] == 1
        record = fm._load_review_record(result["review_id"])
        assert record["status"] == "pending_review"
        assert "$12.4M" in record["post_data"]["content"]

    def test_still_failing_draft_is_quarantined(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))

        def writer(prompt: str) -> str:
            return "As an AI language model I cannot help with $99M ARR."

        def critic(prompt: str) -> str:
            return (
                '{"scores": {"factual_grounding": 1, "non_ai_voice": 1, "brand_fit": 1, '
                '"originality": 1, "hook_strength": 1}, "overall": 1, '
                '"rejection_tags": ["invented_number", "sounds_like_ai"], "feedback": "no"}'
            )

        pipeline = GenerationPipeline(
            store=store,
            project_manager=pm,
            feedback_manager=fm,
            writer=writer,
            critic=critic,
        )
        result = pipeline.run(
            project.project_id,
            source_material=[{"content": "ARR is $12.4M according to the dashboard."}],
        )
        assert result["success"] is False
        assert result["quarantined"] is True
        record = fm._load_review_record(result["review_id"])
        assert record["status"] == "quarantined"
        digest = ApprovalDigestService(
            project_manager=pm, store=store, feedback_manager=fm
        ).build_digest(project_ids=[project.project_id])
        pending_ids = []
        for bucket in digest["projects"]:
            pending_ids.extend(item["review_id"] for item in bucket.get("posts") or [])
        assert result["review_id"] not in pending_ids

    def test_cross_provider_warning(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "gpt-4o")
        monkeypatch.setenv("REVIEWER_LLM_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("REVIEWER_LLM_PROVIDER", "openai")
        warning = cross_provider_warning({"cross_provider": True})
        assert warning is not None
        monkeypatch.setenv("REVIEWER_LLM_PROVIDER", "anthropic")
        monkeypatch.setenv("REVIEWER_LLM_MODEL", "claude-3-5-sonnet-20241022")
        assert cross_provider_warning({"cross_provider": True}) is None


class TestPhase2Safety:
    def test_draft_only_blocks_quote_schedule(self):
        assert draft_only_blocks_request("/api/quotes/rev-1/schedule", "POST") is True
        assert draft_only_blocks_request("/api/quotes", "POST") is False
        assert draft_only_blocks_request("/api/handoff", "GET") is False

    def test_draft_only_allowlist_includes_quote_and_handoff_reads(self):
        from mcp_server.server import DRAFT_ONLY_MCP_TOOLS

        assert "create_quote_draft" in DRAFT_ONLY_MCP_TOOLS
        assert "list_quotes" in DRAFT_ONLY_MCP_TOOLS
        assert "list_handoff_queue" in DRAFT_ONLY_MCP_TOOLS
        assert "mark_handoff" not in DRAFT_ONLY_MCP_TOOLS
        assert "schedule_reply" not in DRAFT_ONLY_MCP_TOOLS

    def test_phase2_tables_are_additive(self, store):
        store.save_handoff_record(
            {
                "project_id": "p1",
                "review_id": "r1",
                "status": "ready",
                "reply_text": "hi",
            }
        )
        store.save_quote_angle_event({"project_id": "p1", "angle": "data"})
        store.save_gate_event({"project_id": "p1", "passed": True})
        assert store.list_handoff_records(project_id="p1")
        assert store.list_quote_angle_events(project_id="p1", angle="data")
        assert store.list_gate_events(project_id="p1")
        assert store.get_meta("schema_phase2_growth_v1") == "1"

    def test_mcp_create_quote_and_list_handoff(self, store, pm, project, monkeypatch):
        import mcp_server.server as mcp_module

        fm = FeedbackManager(data_dir=str(store.data_dir))
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "PROJECT_MANAGER", pm)
        monkeypatch.setattr(mcp_module, "FEEDBACK_MANAGER", fm)
        monkeypatch.setattr(
            mcp_module,
            "QUOTE_SERVICE",
            QuoteService(fm, project_manager=pm, store=store),
        )
        monkeypatch.setattr(
            mcp_module,
            "HANDOFF_SERVICE",
            ReplyHandoffService(store=store, project_manager=pm, feedback_manager=fm),
        )
        monkeypatch.setattr(mcp_module, "_require_project", lambda pid, role, tool: project.project_id)
        created = mcp_module.create_quote_draft(
            project_id=project.project_id,
            content=CLEAN_QUOTE,
            quote_post_url=QUOTE_URL,
            quote_angle="contrarian",
        )
        assert created["success"] is True
        listed = mcp_module.list_quotes(project_id=project.project_id)
        assert listed["count"] == 1


class TestReviewFixes:
    def test_fact_pack_reads_source_material_to_dict(self):
        from data.models import SourceMaterial

        material = SourceMaterial(
            material_id="sm-real",
            title="Dashboard note",
            url="https://example.com/metrics",
            text_content="ARR is $12.4M according to the dashboard.",
            note="Cite the retention curve.",
            source_attribution="internal dashboard",
        )
        pack = extract_fact_pack([material.to_dict()])
        assert any("12.4" in str(n) for n in pack["numbers"])
        assert "https://example.com/metrics" in pack["urls"]
        assert "ARR is $12.4M" in pack["source_text"]
        assert "Cite the retention curve." in pack["source_text"]
        assert "internal dashboard" in pack["citations"]

    def test_pass2_prompts_include_source_text(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        seen = []

        def writer(prompt: str) -> str:
            seen.append(prompt)
            return "ARR is $12.4M on the dashboard, and the retention curve is the story."

        def critic(prompt: str) -> str:
            return (
                '{"scores": {"factual_grounding": 9, "non_ai_voice": 8, "brand_fit": 8, '
                '"originality": 8, "hook_strength": 8}, "overall": 8.2, '
                '"rejection_tags": [], "feedback": "ok"}'
            )

        source = "ARR is $12.4M according to the dashboard."
        pipeline = GenerationPipeline(
            store=store,
            project_manager=pm,
            feedback_manager=fm,
            writer=writer,
            critic=critic,
        )
        result = pipeline.run(
            project.project_id,
            source_material=[{"text_content": source, "source_attribution": "desk note"}],
        )
        assert result["success"] is True
        assert seen
        assert source in seen[0]
        assert "FROZEN SOURCE TEXT" in seen[0]
        assert "desk note" in seen[0]

    def test_timeline_maps_replied_to_target_from_x_payload(self, monkeypatch):
        from integrations.x_api import XSearchClient
        from services.timeline_provider import XTimelineProvider

        monkeypatch.setenv("X_API_BEARER_TOKEN", "test-bearer")
        session = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "data": [
                {
                    "id": "our-reply-1",
                    "text": "agree with this take",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "author_id": "our-user",
                    "in_reply_to_user_id": "target-user",
                    "referenced_tweets": [{"type": "replied_to", "id": "target-tweet-9"}],
                    "conversation_id": "target-tweet-9",
                    "public_metrics": {"reply_count": 0},
                }
            ],
            "includes": {
                "users": [
                    {"id": "our-user", "username": "us", "name": "Us"},
                    {"id": "target-user", "username": "builder", "name": "Builder"},
                ],
                "tweets": [
                    {
                        "id": "target-tweet-9",
                        "author_id": "target-user",
                        "text": "original target",
                    }
                ],
            },
        }
        session.get.return_value = response
        client = XSearchClient(session=session)
        provider = XTimelineProvider(client=client, user_id="our-user")
        activity = provider.recent_activity()
        assert len(activity) == 1
        assert activity[0]["id"] == "target-tweet-9"
        assert activity[0]["target_post_id"] == "target-tweet-9"
        assert activity[0]["author_handle"] == "builder"
        assert activity[0]["target_url"] == "https://x.com/builder/status/target-tweet-9"
        assert activity[0]["own_tweet_id"] == "our-reply-1"
        params = session.get.call_args.kwargs["params"]
        assert "referenced_tweets" in params["tweet.fields"]
        assert "in_reply_to_user_id" in params["tweet.fields"]
        assert "referenced_tweets.id" in params["expansions"]

    def test_handoff_card_uses_stored_target_age_and_hot_ttl(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        now = datetime.now(timezone.utc)
        target_url = "https://x.com/fan/status/hot1"
        store.save_reply_target_record(
            {
                "project_id": project.project_id,
                "target_url": target_url,
                "target_post_id": "hot1",
                "author_handle": "fan",
                "status": "new",
                "created_at_target": (now - timedelta(minutes=25)).isoformat(),
                "reply_count": 7,
            }
        )
        replies = ReplyService(fm, project_manager=pm, store=store)
        created = replies.create_reply(
            project.project_id,
            "useful reply for a hot thread",
            target_url,
            reply_target_author="fan",
        )
        assert created["success"] is True
        record = fm._load_review_record(created["review_id"])
        assert record["post_data"]["target_created_at"]
        assert record["post_data"]["target_reply_count"] == 7
        handoff = ReplyHandoffService(store=store, project_manager=pm, feedback_manager=fm)
        card = handoff.enqueue_from_review(record, now=now)
        assert card["reply_count"] == 7
        assert card["target_age_hours"] is not None
        assert card["target_age_hours"] < 1
        best = datetime.fromisoformat(card["best_before"])
        assert best <= now + timedelta(hours=3, minutes=1)
        assert best >= now + timedelta(hours=2, minutes=50)

    def test_create_review_enforces_quote_angle_cooldown(self, store, pm, project, monkeypatch):
        import mcp_server.server as mcp_module

        fm = FeedbackManager(data_dir=str(store.data_dir))
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "PROJECT_MANAGER", pm)
        monkeypatch.setattr(mcp_module, "FEEDBACK_MANAGER", fm)
        monkeypatch.setattr(
            mcp_module,
            "QUOTE_SERVICE",
            QuoteService(fm, project_manager=pm, store=store),
        )
        monkeypatch.setattr(mcp_module, "_require_project", lambda pid, role, tool: project.project_id)
        monkeypatch.setattr(mcp_module, "_enforce_draft_only_no_schedule", lambda **kwargs: None)
        first = mcp_module.create_review(
            content=CLEAN_QUOTE,
            project_id=project.project_id,
            content_type="quote",
            quote_post_url=QUOTE_URL,
            quote_angle="data",
        )
        assert first["success"] is True
        second = mcp_module.create_review(
            content="A second data quote that should cool down.",
            project_id=project.project_id,
            content_type="quote",
            quote_post_url="https://x.com/analyst/status/222",
            quote_angle="data",
        )
        assert second["success"] is False
        assert second["code"] == "quote_angle_cooldown"

    def test_quarantined_hidden_from_list_and_cannot_approve(
        self, store, pm, project, monkeypatch
    ):
        import mcp_server.server as mcp_module
        from services.review_workflow_service import (
            INVALID_TRANSITION,
            ReviewTransitionError,
            ReviewWorkflowService,
        )

        fm = FeedbackManager(data_dir=str(store.data_dir))
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "post",
                "content": CLEAN_QUOTE,
            },
            "TEST",
        )
        record["status"] = "quarantined"
        store.save_review_record(record)
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "FEEDBACK_MANAGER", fm)
        monkeypatch.setattr(mcp_module, "_require_project", lambda pid, role, tool: project.project_id)
        listed = mcp_module.list_content(project_id=project.project_id)
        assert all(item["review_id"] != record["review_id"] for item in listed["items"])
        explicit = mcp_module.list_content(project_id=project.project_id, status="quarantined")
        assert any(item["review_id"] == record["review_id"] for item in explicit["items"])

        workflow = ReviewWorkflowService(
            fm, ProjectContextService(pm), MagicMock()
        )
        with pytest.raises(ReviewTransitionError) as exc:
            workflow.transition(record["review_id"], ReviewAction.APPROVE)
        assert exc.value.code == INVALID_TRANSITION
        restored = workflow.transition(record["review_id"], ReviewAction.UNQUARANTINE)
        assert restored.raw["status"] == "pending_review"

    def test_declined_drafts_do_not_consume_week_cap(self, store, pm, project):
        service = ReplyGuardrailsService(project_manager=pm, store=store)
        now = datetime.now(timezone.utc)
        for idx in range(3):
            store.save_review_record(
                {
                    "review_id": f"declined-{idx}",
                    "project_id": project.project_id,
                    "status": "declined",
                    "created_at": (now - timedelta(days=idx + 1)).isoformat(),
                    "post_data": {
                        "project_id": project.project_id,
                        "content_type": "reply",
                        "content": f"declined {idx}",
                        "reply_target_author": "repeat",
                        "reply_to_url": f"https://x.com/repeat/status/d{idx}",
                    },
                }
            )
        violations = service.check_pacing(
            project.project_id,
            reply_target_author="repeat",
            scheduled_at=now,
            now=now,
        )
        assert all(v.code != AUTHOR_WEEK_CAP_EXCEEDED for v in violations)

    def test_timeline_dedupe_is_per_target_not_author(self, store, pm, project, monkeypatch):
        settings = pm.get_project_settings(project.project_id)
        settings["x_search_enabled"] = True
        settings["x_search_user_id"] = "111"
        settings["x_search_keywords"] = ["changelog"]
        pm.save_project_settings(project.project_id, settings)
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        now = datetime.now(timezone.utc)
        store.save_review_record(
            {
                "review_id": "prior-author",
                "project_id": project.project_id,
                "status": "published",
                "created_at": now.isoformat(),
                "post_data": {
                    "project_id": project.project_id,
                    "content_type": "reply",
                    "content": "already replied to another tweet",
                    "reply_to_url": "https://x.com/seen/status/old",
                    "reply_to_post_id": "old",
                    "reply_target_author": "seen",
                },
            }
        )
        client = MagicMock()
        client.is_configured.return_value = True
        client.get_mentions.return_value = []
        client.search_recent.return_value = [
            {
                "id": "fresh",
                "text": "changelog thoughts",
                "created_at": now.isoformat(),
                "author_username": "seen",
                "author_followers": 5000,
                "url": "https://x.com/seen/status/fresh",
                "reply_count": 1,
            }
        ]
        service = ReplyTargetingService(
            project_manager=pm,
            store=store,
            client=client,
            timeline_provider=NullTimelineProvider(),
        )
        result = service.find_targets(project.project_id, now=now)
        ids = {item["target_post_id"] for item in result["targets"]}
        assert "fresh" in ids

    def test_mark_handoff_refuses_missing_project_id(self, store, pm, project, monkeypatch):
        import mcp_server.server as mcp_module

        store.save_handoff_record(
            {
                "handoff_id": "ho_missing",
                "review_id": "r-missing",
                "status": "ready",
                "reply_text": "hi",
            }
        )
        monkeypatch.setattr(
            mcp_module,
            "HANDOFF_SERVICE",
            ReplyHandoffService(store=store, project_manager=pm),
        )
        monkeypatch.setattr(mcp_module, "_assert_mcp_tool_allowed", lambda name: None)
        result = mcp_module.mark_handoff("ho_missing", "posted")
        assert result["success"] is False
        assert "project_id" in result["error"]

    def test_quarantined_blocked_on_schedule_and_publish_routes(
        self, tmp_path, monkeypatch, project
    ):
        monkeypatch.delenv("DRAPER_DASHBOARD_TOKEN", raising=False)
        monkeypatch.setenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", "1")
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        from dashboard.app_container import AppContainer
        from dashboard.app_factory import build_app
        from fastapi.testclient import TestClient

        container = AppContainer(data_dir=str(tmp_path))
        record = container.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_QUOTE,
            }
        )
        record["status"] = "quarantined"
        record["quarantined"] = True
        container.store.save_review_record(record)
        client = TestClient(build_app(container), raise_server_exceptions=False)
        csrf = {"x-csrf-token": container.csrf.current_token()}

        form_schedule = client.post(
            f"/schedule/{record['review_id']}",
            data={"scheduled_date": "2030-01-01", "scheduled_time": "12:00"},
            headers=csrf,
            follow_redirects=False,
        )
        assert form_schedule.status_code in {400, 409}

        api_schedule = client.post(
            f"/api/content/{record['review_id']}/schedule",
            json={"scheduled_date": "2030-01-01T12:00:00Z"},
            headers=csrf,
        )
        assert api_schedule.status_code in {400, 409}

        publish = client.post(
            "/api/publish",
            json={"review_id": record["review_id"]},
            headers=csrf,
        )
        assert publish.status_code in {400, 409}

        stored = container.feedback_manager._load_review_record(record["review_id"])
        assert stored["status"] == "quarantined"

        restored = client.post(
            f"/api/content/{record['review_id']}/unquarantine",
            json={"feedback": "ready for review"},
            headers=csrf,
        )
        assert restored.status_code == 200
        assert restored.json()["status"] == "pending_review"
        stored = container.feedback_manager._load_review_record(record["review_id"])
        assert stored["status"] == "pending_review"

    def test_unquarantine_mcp_is_project_scoped_and_blocked_for_ideas(
        self, store, pm, project, monkeypatch
    ):
        import mcp_server.server as mcp_module
        from services.access_control import AccessDeniedError, Principal

        fm = FeedbackManager(data_dir=str(store.data_dir))
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_QUOTE,
            },
            "TEST",
        )
        record["status"] = "quarantined"
        store.save_review_record(record)
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "FEEDBACK_MANAGER", fm)
        monkeypatch.setattr(
            mcp_module,
            "REVIEW_WORKFLOW",
            ReviewWorkflowService(fm, ProjectContextService(pm), MagicMock()),
        )
        ideas = Principal(
            token_id="ideas",
            label="ideas",
            project_roles={project.project_id: "editor"},
            mcp_enabled=True,
            mcp_scope="ideas",
        )
        monkeypatch.setattr(mcp_module, "_current_mcp_principal", lambda: ideas)
        with pytest.raises(AccessDeniedError, match="not allowed"):
            mcp_module._assert_mcp_tool_allowed("unquarantine_content")

        monkeypatch.setattr(
            mcp_module,
            "_current_mcp_principal",
            lambda: Principal(
                token_id="ed",
                label="editor",
                is_admin=True,
                mcp_enabled=True,
                mcp_scope="full",
            ),
        )
        result = mcp_module.unquarantine_content(record["review_id"])
        assert result["success"] is True
        assert result["status"] == "pending_review"

    def test_unquarantine_dashboard_blocks_ideas_scope(
        self, tmp_path, monkeypatch, project
    ):
        monkeypatch.delenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", raising=False)
        monkeypatch.setenv("DRAPER_DASHBOARD_TOKEN", "admin-token-with-enough-length")
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        from dashboard.app_container import AppContainer
        from dashboard.app_factory import build_app
        from fastapi.testclient import TestClient

        container = AppContainer(data_dir=str(tmp_path))
        record = container.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_QUOTE,
            }
        )
        record["status"] = "quarantined"
        record["quarantined"] = True
        container.store.save_review_record(record)
        token = container.store.create_access_token(
            label="ideas editor",
            project_roles={project.project_id: "editor"},
            mcp_enabled=True,
            mcp_scope="ideas",
        )
        client = TestClient(build_app(container), raise_server_exceptions=False)
        response = client.post(
            f"/api/content/{record['review_id']}/unquarantine",
            json={"feedback": "ready"},
            headers={
                "Authorization": f"Bearer {token['token']}",
                "x-csrf-token": container.csrf.current_token(),
            },
        )
        assert response.status_code == 403
        stored = container.feedback_manager._load_review_record(record["review_id"])
        assert stored["status"] == "quarantined"
