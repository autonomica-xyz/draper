"""Phase 1 trust, safety, and workflow hardening."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from services.access_control import Principal, normalize_mcp_scope
from services.platform_constraints import (
    load_platform_constraints,
    save_platform_constraints,
)
from services.pre_publish_gate import (
    EMPTY_TEXT,
    LINKEDIN_TOO_SHORT,
    LLM_FAILURE_MARKER,
    NEAR_DUPLICATE,
    RAW_JSON_PAYLOAD,
    UNFILLED_PLACEHOLDER,
    X_WEIGHTED_LENGTH,
    PrePublishGate,
    twitter_weighted_length,
)
from services.project_service import ProjectService
from services.publish_safety import evaluate_publish_safety
from services.queue_caps import check_daily_queue_cap, is_launch_priority
from services.review_workflow_service import (
    GATE_BLOCKED,
    SCHEDULE_SLOT_REQUIRED,
    SCHEDULED_FIX_BLOCKED,
    ReviewTransitionError,
    ReviewWorkflowService,
)
from services.truth_lint import TruthLintEngine
from services.truth_locks import TruthLockStore
from services.url_verifier import UrlVerifier
from data.review_models import ReviewAction


CLEAN_TWEET = "Ship the marketing pipeline with a clear approval workflow today."
CLEAN_LINKEDIN = (
    "LinkedIn posts need enough substance to clear the forty character floor."
)


@pytest.fixture
def store(tmp_path):
    return SQLiteStore(data_dir=str(tmp_path), migrate=True)


@pytest.fixture
def project(tmp_path, store):
    ps = ProjectService(data_dir=str(tmp_path))
    return ps.create_project("Phase One", slug="phase-one", platforms=["twitter", "linkedin"])


class TestWeightedTwitterLength:
    def test_urls_count_as_23(self):
        text = "See https://example.com/very/long/path/that/would/otherwise/count more"
        weighted = twitter_weighted_length(text)
        without_url = twitter_weighted_length("See  more")
        assert weighted == without_url + 23

    def test_emoji_counts_as_two(self):
        assert twitter_weighted_length("hi") == 2
        assert twitter_weighted_length("hi🚀") == 4

    def test_non_premium_single_post_hard_fails(self, store, project):
        save_platform_constraints(store, project.project_id, {"x_premium": False})
        gate = PrePublishGate(store=store)
        long_post = "a" * 281
        result = gate.evaluate(
            long_post,
            platform="twitter",
            project_id=project.project_id,
        )
        assert result.ok is False
        assert any(v.code == X_WEIGHTED_LENGTH for v in result.violations)

    def test_premium_allows_long_single_post(self, store, project):
        save_platform_constraints(store, project.project_id, {"x_premium": True})
        gate = PrePublishGate(store=store)
        result = gate.evaluate(
            "a" * 281,
            platform="twitter",
            project_id=project.project_id,
        )
        assert all(v.code != X_WEIGHTED_LENGTH for v in result.violations)


class TestPrePublishGateMarkers:
    def test_empty_text(self):
        result = PrePublishGate().evaluate("   ")
        assert result.ok is False
        assert result.violations[0].code == EMPTY_TEXT

    @pytest.mark.parametrize(
        "marker",
        [
            "GENERATION FAILED",
            "chat request failed",
            "session_id: abc",
            "Traceback (most recent call last)",
            "[ERROR] boom",
            "As an AI language model",
        ],
    )
    def test_failure_markers(self, marker):
        result = PrePublishGate().evaluate(f"Intro {marker} trailing copy here.")
        assert any(v.code == LLM_FAILURE_MARKER for v in result.violations)

    @pytest.mark.parametrize(
        "text",
        [
            "TODO write the hook for this launch post please.",
            "Hello {{product_name}} and welcome to the thread.",
            "Ship {feature} this week with a clear CTA now.",
            "Please <insert customer quote> into this post.",
        ],
    )
    def test_placeholders(self, text):
        result = PrePublishGate().evaluate(text)
        assert any(v.code == UNFILLED_PLACEHOLDER for v in result.violations)

    def test_raw_json_payload(self):
        result = PrePublishGate().evaluate('{"content": "not a post"}')
        assert any(v.code == RAW_JSON_PAYLOAD for v in result.violations)

    def test_short_linkedin(self):
        result = PrePublishGate().evaluate("Too short", platform="linkedin")
        assert any(v.code == LINKEDIN_TOO_SHORT for v in result.violations)

    def test_clean_copy_passes(self):
        result = PrePublishGate().evaluate(CLEAN_TWEET, platform="twitter")
        assert result.ok is True


class TestThreadOpenerDedupe:
    def test_follow_up_cta_does_not_false_positive(self, store, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        published = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "thread",
                "content": "Original opener about shipping the pipeline.\n---\nReply below if you want the checklist.",
            }
        )
        published["status"] = "published"
        published["published_at"] = datetime.now(timezone.utc).isoformat()
        store.save_review_record(published)

        gate = PrePublishGate(store=store)
        result = gate.evaluate(
            "A different opener about a new launch.\n---\nReply below if you want the checklist.",
            platform="twitter",
            content_type="thread",
            project_id=project.project_id,
        )
        assert all(v.code != NEAR_DUPLICATE for v in result.violations)

    def test_duplicate_opener_blocks(self, store, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        opener = "Original opener about shipping the pipeline this week."
        published = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "thread",
                "content": f"{opener}\n---\nFollow for more.",
            }
        )
        published["status"] = "published"
        published["published_at"] = datetime.now(timezone.utc).isoformat()
        store.save_review_record(published)

        gate = PrePublishGate(store=store)
        result = gate.evaluate(
            f"{opener}\n---\nDifferent CTA this time around.",
            platform="twitter",
            content_type="thread",
            project_id=project.project_id,
        )
        assert any(v.code == NEAR_DUPLICATE for v in result.violations)

    def test_old_posts_outside_window_ignored(self, store, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        published = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        published["status"] = "published"
        published["published_at"] = (
            datetime.now(timezone.utc) - timedelta(days=20)
        ).isoformat()
        store.save_review_record(published)
        result = PrePublishGate(store=store).evaluate(
            CLEAN_TWEET, platform="twitter", project_id=project.project_id
        )
        assert all(v.code != NEAR_DUPLICATE for v in result.violations)


class TestTruthLint:
    def test_banned_claim_blocks(self, store, project):
        TruthLockStore(store).save(
            project.project_id,
            {"banned_claims": ["unlimited seats"], "unattributed_numbers": "warn"},
        )
        result = TruthLintEngine(store=store).evaluate(
            "Get unlimited seats on the old plan today.",
            project_id=project.project_id,
            mode="promo",
            verify_urls=False,
        )
        assert result.ok is False
        assert any(f.code == "banned_claim" for f in result.findings)

    def test_redaction_term_blocks(self, store, project):
        TruthLockStore(store).save(
            project.project_id, {"redaction_terms": ["INVITE-SECRET"]}
        )
        result = TruthLintEngine(store=store).evaluate(
            "Use INVITE-SECRET to join the beta.",
            project_id=project.project_id,
            verify_urls=False,
        )
        assert result.ok is False
        assert any(f.code == "redaction_leak" for f in result.findings)

    def test_market_commentary_does_not_trip_promo_pricing(self, store, project):
        TruthLockStore(store).save(
            project.project_id,
            {"pricing": [{"plan": "pro", "price": "$49"}]},
        )
        commentary = TruthLintEngine(store=store).evaluate(
            "Markets moved after the $12 print this morning.",
            project_id=project.project_id,
            mode="market_commentary",
            verify_urls=False,
        )
        assert all(f.code != "pricing_mismatch" for f in commentary.findings)
        promo = TruthLintEngine(store=store).evaluate(
            "Upgrade today for $12 and lock the old rate.",
            project_id=project.project_id,
            mode="promo",
            verify_urls=False,
        )
        assert any(f.code == "pricing_mismatch" for f in promo.findings)

    def test_unattributed_number_warn_vs_block(self, store, project):
        TruthLockStore(store).save(
            project.project_id, {"unattributed_numbers": "warn"}
        )
        warn = TruthLintEngine(store=store).evaluate(
            "Conversion jumped 42% after the rewrite.",
            project_id=project.project_id,
            mode="promo",
            verify_urls=False,
        )
        assert warn.ok is True
        assert any(f.code == "unattributed_number" and f.severity == "warn" for f in warn.findings)

        TruthLockStore(store).save(
            project.project_id, {"unattributed_numbers": "block"}
        )
        blocked = TruthLintEngine(store=store).evaluate(
            "Conversion jumped 42% after the rewrite.",
            project_id=project.project_id,
            mode="promo",
            verify_urls=False,
        )
        assert blocked.ok is False

        attributed = TruthLintEngine(store=store).evaluate(
            "Conversion jumped 42% after the rewrite.",
            project_id=project.project_id,
            mode="promo",
            source_material=[{"content": "Internal note: conversion 42% after rewrite."}],
            verify_urls=False,
        )
        assert attributed.ok is True

    def test_commentary_numbers_never_hard_block(self, store, project):
        TruthLockStore(store).save(
            project.project_id, {"unattributed_numbers": "block"}
        )
        result = TruthLintEngine(store=store).evaluate(
            "Futures are up 3% into the open.",
            project_id=project.project_id,
            mode="market_commentary",
            verify_urls=False,
        )
        assert result.ok is True
        assert any(f.severity == "warn" for f in result.findings)

    def test_url_verifier_mocked_success_and_ssrf(self):
        def client(url, timeout):
            assert timeout <= 3.0
            return 200 if "ok.example" in url else 500

        verifier = UrlVerifier(
            client=client,
            timeout=3.0,
            resolver=lambda host: (True, "") if host.endswith("example") else (False, "blocked"),
        )
        ok = verifier.check_url("https://ok.example/path")
        bad = verifier.check_url("https://down.example/path")
        ssrf = UrlVerifier(client=client).check_url("http://127.0.0.1/secret")
        assert ok.ok is True
        assert bad.ok is False
        assert ssrf.ok is False

        engine = TruthLintEngine(
            url_verifier=UrlVerifier(
                client=lambda url, timeout: 204,
                resolver=lambda host: (True, ""),
            )
        )
        lint = engine.evaluate(
            "Read the note at https://ok.example/docs before Friday.",
            verify_urls=True,
            locks={"url_verify": True},
        )
        assert lint.ok is True

    def test_yaml_json_import(self, store, project, tmp_path):
        path = tmp_path / "locks.json"
        path.write_text(
            '{"banned_claims": ["retired price"], "redaction_terms": ["ops-only"]}',
            encoding="utf-8",
        )
        saved = TruthLockStore(store).import_payload(project.project_id, path)
        assert "retired price" in saved["banned_claims"]
        loaded = store.get_truth_locks(project.project_id)
        assert loaded["redaction_terms"] == ["ops-only"]


class TestApproveAndScheduleSafety:
    def _service(self, tmp_path, publishing=None):
        fm = FeedbackManager(data_dir=str(tmp_path))
        return ReviewWorkflowService(
            fm,
            MagicMock(),
            publishing if publishing is not None else MagicMock(),
        )

    def test_approve_blocks_gate_violations(self, tmp_path, project):
        service = self._service(tmp_path)
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": "GENERATION FAILED please ignore this draft.",
            }
        )
        with pytest.raises(ReviewTransitionError) as exc:
            service.transition(record["review_id"], ReviewAction.APPROVE)
        assert exc.value.code == GATE_BLOCKED

    def test_approve_clean_copy(self, tmp_path, project):
        service = self._service(tmp_path)
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        approved = service.transition(record["review_id"], ReviewAction.APPROVE)
        assert approved.status.value == "approved"

    def test_schedule_requires_explicit_slot(self, tmp_path, project):
        publishing = MagicMock()
        service = self._service(tmp_path, publishing=publishing)
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        service.transition(record["review_id"], ReviewAction.APPROVE)
        with pytest.raises(ReviewTransitionError) as exc:
            service.transition(record["review_id"], ReviewAction.SCHEDULE)
        assert exc.value.code == SCHEDULE_SLOT_REQUIRED
        publishing.publish_record.assert_not_called()

    def test_request_fix_on_scheduled_requires_flag(self, tmp_path, project):
        service = self._service(tmp_path)
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        stored = service.feedback_manager._load_review_record(record["review_id"])
        stored["status"] = "scheduled"
        stored["draft_id"] = "d1"
        service.feedback_manager._save_review_record(record["review_id"], stored)
        with pytest.raises(ReviewTransitionError) as exc:
            service.prepare_scheduled_fix(record["review_id"])
        assert exc.value.code == SCHEDULED_FIX_BLOCKED

    def test_unschedule_first_clears_slot(self, tmp_path, project):
        publishing = MagicMock()
        publishing.unschedule_record.return_value = {"success": True}
        service = self._service(tmp_path, publishing=publishing)
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        stored = service.feedback_manager._load_review_record(record["review_id"])
        stored["status"] = "scheduled"
        stored["draft_id"] = "d1"
        service.feedback_manager._save_review_record(record["review_id"], stored)
        result = service.prepare_scheduled_fix(
            record["review_id"], unschedule_first=True
        )
        assert result["status"] == "pending_review"
        publishing.unschedule_record.assert_called_once()
        loaded = service.feedback_manager._load_review_record(record["review_id"])
        assert loaded["status"] == "pending_review"
        assert "draft_id" not in loaded


class TestLaunchPriorityAndCaps:
    def test_launch_bypasses_daily_cap(self, store, project):
        settings = store.get_project_value(project.project_id, "settings", {}) or {}
        settings["daily_queue_cap"] = 1
        store.set_project_value(project.project_id, "settings", settings)
        fm = FeedbackManager(data_dir=str(store.data_dir))
        first = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        first["status"] = "scheduled"
        first["scheduled_at"] = datetime.now(timezone.utc).isoformat()
        store.save_review_record(first)

        normal = {
            "project_id": project.project_id,
            "post_data": {"content": CLEAN_TWEET, "priority": ""},
        }
        launch = {
            "project_id": project.project_id,
            "priority": "launch",
            "post_data": {"content": CLEAN_TWEET, "priority": "launch"},
        }
        assert check_daily_queue_cap(store, normal) is not None
        assert check_daily_queue_cap(store, launch) is None
        assert is_launch_priority(launch) is True


class TestDraftOnlyScopeAndSlugs:
    def test_normalize_draft_only_scope(self):
        assert normalize_mcp_scope("draft-only") == "draft-only"
        assert normalize_mcp_scope("ideas") == "ideas"

    def test_draft_only_allowlist_blocks_publish(self):
        from mcp_server.server import (
            DRAFT_ONLY_MCP_TOOLS,
            _tool_allowlist_for_principal,
        )

        principal = Principal(
            token_id="tok",
            label="drafter",
            project_roles={"p1": "editor"},
            mcp_enabled=True,
            mcp_scope="draft-only",
        )
        allow = _tool_allowlist_for_principal(principal)
        assert allow == set(DRAFT_ONLY_MCP_TOOLS)
        assert "publish_content" not in allow
        assert "approve_content" in allow
        assert "create_review" in allow
        assert "generate_ideas" in allow

    def test_draft_only_blocks_explicit_publish(self, monkeypatch):
        import mcp_server.server as mcp_module
        from services.access_control import AccessDeniedError

        monkeypatch.setattr(mcp_module, "_mcp_scope", lambda: "draft-only")
        with pytest.raises(AccessDeniedError):
            mcp_module._enforce_draft_only_no_schedule(publish=True)
        with pytest.raises(AccessDeniedError):
            mcp_module._enforce_draft_only_no_schedule(scheduled_date="2030-01-01T00:00:00Z")
        mcp_module._enforce_draft_only_no_schedule(publish=False)

    def test_slug_resolution(self, tmp_path, monkeypatch, project, store):
        import mcp_server.server as mcp_module

        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(
            mcp_module, "PROJECT_MANAGER", ProjectService(data_dir=str(tmp_path))
        )
        resolved = mcp_module._lookup_project("phase-one")
        assert resolved is not None
        assert resolved.project_id == project.project_id
        by_id = mcp_module._lookup_project(project.project_id)
        assert by_id.project_id == project.project_id


class TestCreateReviewGate:
    def test_create_review_hard_fails_empty(self, tmp_path, monkeypatch, project, store):
        import mcp_server.server as mcp_module

        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(
            mcp_module, "PROJECT_MANAGER", ProjectService(data_dir=str(tmp_path))
        )
        monkeypatch.setattr(
            mcp_module, "FEEDBACK_MANAGER", FeedbackManager(data_dir=str(tmp_path))
        )
        monkeypatch.setattr(
            mcp_module,
            "_require_project",
            lambda project_id, role, tool: project.project_id,
        )
        monkeypatch.setattr(mcp_module, "_mcp_scope", lambda: "full")
        result = mcp_module.create_review(content="   ", project_id=project.project_id)
        assert result["success"] is False
        assert result["code"] == "GATE_BLOCKED"

    def test_create_review_accepts_clean_copy(self, tmp_path, monkeypatch, project, store):
        import mcp_server.server as mcp_module

        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(
            mcp_module, "PROJECT_MANAGER", ProjectService(data_dir=str(tmp_path))
        )
        monkeypatch.setattr(
            mcp_module, "FEEDBACK_MANAGER", FeedbackManager(data_dir=str(tmp_path))
        )
        monkeypatch.setattr(
            mcp_module,
            "_require_project",
            lambda project_id, role, tool: project.project_id,
        )
        monkeypatch.setattr(mcp_module, "_mcp_scope", lambda: "full")
        result = mcp_module.create_review(
            content=CLEAN_LINKEDIN,
            project_id="phase-one",
            platform="linkedin",
        )
        assert result["success"] is True
        assert result["review_id"]


class TestPlatformConstraintDefaults:
    def test_missing_settings_use_backward_compatible_defaults(self, store, project):
        loaded = load_platform_constraints(store, project.project_id)
        assert loaded["x_premium"] is True
        assert loaded["allow_links_in_first_post"] is True
        assert loaded["allow_mentions_in_quotes"] is True


class TestPublishSafetyComposition:
    def test_evaluate_publish_safety_combines_gate_and_lint(self, store, project):
        record = {
            "project_id": project.project_id,
            "review_id": "r1",
            "post_data": {
                "platform": "twitter",
                "content": CLEAN_TWEET,
                "project_id": project.project_id,
            },
        }
        safety = evaluate_publish_safety(record, store=store, verify_urls=False)
        assert safety["ok"] is True


class TestReviewRegressions:
    def test_redirect_to_loopback_and_metadata_is_blocked(self):
        from services.url_verifier import hostname_is_ssrf_safe

        def client(url, timeout):
            if "public.example" in url:
                return {"status_code": 302, "location": "http://127.0.0.1/secret"}
            if "meta.example" in url:
                return {"status_code": 302, "location": "http://169.254.169.254/latest"}
            return {"status_code": 200}

        def resolver(host):
            if host.endswith("example"):
                return True, ""
            return hostname_is_ssrf_safe(host)

        verifier = UrlVerifier(client=client, resolver=resolver)
        loopback = verifier.check_url("https://public.example/out")
        metadata = verifier.check_url("https://meta.example/out")
        assert loopback.ok is False
        assert metadata.ok is False
        assert loopback.reason in {"blocked_ip", "ssrf_blocked", "loopback_host"}
        assert metadata.reason in {"blocked_ip", "ssrf_blocked"}

    def test_schedule_api_requires_explicit_slot(self, tmp_path, project):
        from services.content_workflow import ContentWorkflowService
        from services.project_context import ProjectContextService

        fm = FeedbackManager(data_dir=str(tmp_path))
        pm = ProjectService(data_dir=str(tmp_path))
        ctx = ProjectContextService(pm)
        publishing = MagicMock()
        workflow = ContentWorkflowService(fm, ctx, publishing)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        result = workflow.approve_and_schedule(record["review_id"])
        assert result["success"] is False
        assert result["code"] == "SCHEDULE_SLOT_REQUIRED"
        publishing.publish_record.assert_not_called()
        loaded = fm._load_review_record(record["review_id"])
        assert loaded["status"] == "pending_review"

    def test_unscheduled_remote_draft_is_not_marked_scheduled(self, tmp_path, project):
        from integrations.publishing_provider import PublishResult
        from services.content_workflow import ContentWorkflowService
        from services.project_context import ProjectContextService
        from services.publishing_service import PublishingAttempt

        fm = FeedbackManager(data_dir=str(tmp_path))
        pm = ProjectService(data_dir=str(tmp_path))
        ctx = ProjectContextService(pm)
        publishing = MagicMock()
        publishing.publish_record.return_value = PublishingAttempt(
            result=PublishResult(
                success=True, provider="typefully", draft_id="d-unscheduled", scheduled=False
            ),
            project_id=project.project_id,
            platform="twitter",
            provider_name="typefully",
            account_id="a1",
        )
        workflow = ContentWorkflowService(fm, ctx, publishing)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        refused = workflow.approve_and_schedule(record["review_id"])
        assert refused["success"] is False
        publishing.publish_record.assert_not_called()
        loaded = fm._load_review_record(record["review_id"])
        assert loaded["status"] != "scheduled"

    def test_inplace_refuses_thread_and_media(self, tmp_path, project):
        from integrations.typefully_provider import TypefullyProvider

        provider = TypefullyProvider(api_key="test-key")
        provider.get_draft = MagicMock(
            return_value={
                "id": "d1",
                "platforms": {
                    "x": {
                        "posts": [
                            {"text": "one", "media_ids": ["m1"]},
                            {"text": "two"},
                        ]
                    }
                },
            }
        )
        blocked = provider.draft_blocks_inplace_update(100001, "d1", platform="twitter")
        assert blocked is not None
        assert "unschedule_first" in blocked

        publishing = MagicMock()
        publishing.update_scheduled_draft.return_value = {
            "success": False,
            "error": blocked,
        }
        service = ReviewWorkflowService(
            FeedbackManager(data_dir=str(tmp_path)), MagicMock(), publishing
        )
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "thread",
                "content": CLEAN_TWEET + "\n---\nFollow for the checklist.",
            }
        )
        stored = service.feedback_manager._load_review_record(record["review_id"])
        stored["status"] = "scheduled"
        stored["draft_id"] = "d1"
        service.feedback_manager._save_review_record(record["review_id"], stored)
        with pytest.raises(ReviewTransitionError) as exc:
            service.prepare_scheduled_fix(record["review_id"], in_place=True, content=CLEAN_TWEET)
        assert "unschedule_first" in exc.value.message
        loaded = service.feedback_manager._load_review_record(record["review_id"])
        assert loaded["status"] == "scheduled"

    def test_non_typefully_unschedule_fails_closed(self, tmp_path, project):
        from services.project_context import ProjectContextService
        from services.publishing_service import ProjectPublishingService

        pm = ProjectService(data_dir=str(tmp_path))
        publishing = ProjectPublishingService(
            pm, data_dir=str(tmp_path), project_context=ProjectContextService(pm)
        )
        result = publishing.unschedule_record(
            {
                "project_id": project.project_id,
                "published_via": "postiz",
                "draft_id": "pz-1",
                "post_data": {"platform": "twitter"},
            }
        )
        assert result["success"] is False
        assert "does not support remote unscheduling" in result["error"]

        service = ReviewWorkflowService(
            FeedbackManager(data_dir=str(tmp_path)),
            ProjectContextService(pm),
            publishing,
        )
        record = service.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        stored = service.feedback_manager._load_review_record(record["review_id"])
        stored["status"] = "scheduled"
        stored["draft_id"] = "pz-1"
        stored["published_via"] = "postiz"
        service.feedback_manager._save_review_record(record["review_id"], stored)
        with pytest.raises(ReviewTransitionError):
            service.prepare_scheduled_fix(record["review_id"], unschedule_first=True)
        loaded = service.feedback_manager._load_review_record(record["review_id"])
        assert loaded["status"] == "scheduled"
        assert loaded["draft_id"] == "pz-1"

    def test_import_truth_locks_rejects_filesystem_path(self, tmp_path, monkeypatch, project, store):
        import mcp_server.server as mcp_module

        secret = tmp_path / "secret.json"
        secret.write_text('{"banned_claims": ["leaked"]}', encoding="utf-8")
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(
            mcp_module, "PROJECT_MANAGER", ProjectService(data_dir=str(tmp_path))
        )
        monkeypatch.setattr(
            mcp_module,
            "_require_project",
            lambda project_id, role, tool: project.project_id,
        )
        result = mcp_module.import_truth_locks(
            project_id=project.project_id, payload=None
        )
        assert result["success"] is False
        with pytest.raises(TypeError):
            mcp_module.import_truth_locks(
                project_id=project.project_id, path=str(secret)
            )
        loaded = TruthLockStore(store).get(project.project_id)
        assert "leaked" not in (loaded.get("banned_claims") or [])

    def test_unconfigured_daily_cap_is_not_enforced(self, store, project):
        settings = store.get_project_value(project.project_id, "settings", {}) or {}
        settings.pop("posting_strategy", None)
        settings.pop("posts_per_day", None)
        store.set_project_value(project.project_id, "settings", settings)
        fm = FeedbackManager(data_dir=str(store.data_dir))
        for _ in range(4):
            item = fm.add_for_review(
                {
                    "project_id": project.project_id,
                    "platform": "twitter",
                    "content": CLEAN_TWEET,
                }
            )
            item["status"] = "scheduled"
            item["scheduled_at"] = datetime.now(timezone.utc).isoformat()
            store.save_review_record(item)
        blocked = check_daily_queue_cap(
            store,
            {"project_id": project.project_id, "post_data": {"content": CLEAN_TWEET}},
        )
        assert blocked is None

    def test_project_service_default_does_not_enforce_daily_cap(self, tmp_path):
        pm = ProjectService(data_dir=str(tmp_path))
        created = pm.create_project("Cap Opt In", platforms=["twitter"])
        store = SQLiteStore(data_dir=str(tmp_path), migrate=True)
        settings = store.get_project_value(created.project_id, "settings", {}) or {}
        assert (settings.get("posting_strategy") or {}).get("posts_per_day") == 5
        fm = FeedbackManager(data_dir=str(tmp_path))
        for i in range(6):
            item = fm.add_for_review(
                {
                    "project_id": created.project_id,
                    "platform": "twitter",
                    "content": f"{CLEAN_TWEET} Item {i}.",
                }
            )
            item["status"] = "scheduled"
            item["scheduled_at"] = datetime.now(timezone.utc).isoformat()
            store.save_review_record(item)
        normal = {
            "project_id": created.project_id,
            "post_data": {"content": CLEAN_TWEET},
        }
        assert check_daily_queue_cap(store, normal) is None

        settings["daily_queue_cap"] = 1
        store.set_project_value(created.project_id, "settings", settings)
        assert check_daily_queue_cap(store, normal) is not None
        launch = {
            "project_id": created.project_id,
            "priority": "launch",
            "post_data": {"content": CLEAN_TWEET, "priority": "launch"},
        }
        assert check_daily_queue_cap(store, launch) is None

        settings.pop("daily_queue_cap", None)
        settings["queue_cap_enabled"] = True
        store.set_project_value(created.project_id, "settings", settings)
        assert check_daily_queue_cap(store, normal) is not None

    def test_scheduled_openers_are_duplicate_checked(self, store, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        scheduled = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        scheduled["status"] = "scheduled"
        scheduled["scheduled_at"] = datetime.now(timezone.utc).isoformat()
        store.save_review_record(scheduled)
        result = PrePublishGate(store=store).evaluate(
            CLEAN_TWEET, platform="twitter", project_id=project.project_id
        )
        assert any(v.code == NEAR_DUPLICATE for v in result.violations)

    def test_cli_draft_only_scope_error_message(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        import cli as cli_mod
        import io
        from contextlib import redirect_stdout

        ps = ProjectService(data_dir=str(tmp_path))
        project = ps.create_project("Cli Draft Scope")
        args = SimpleNamespace(
            project=project.project_id,
            role="editor",
            scope="draft-only",
            mcp=False,
            label="draft",
            data_dir=str(tmp_path),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_mod.cmd_tokens_create(args)
        assert rc == 1
        assert "draft-only scope requires --mcp" in buf.getvalue()
        assert "ideas scope requires --mcp" not in buf.getvalue()


class TestDraftOnlyDashboardGuards:
    def _auth_client(self, tmp_path, monkeypatch, project):
        monkeypatch.delenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", raising=False)
        monkeypatch.setenv("DRAPER_DASHBOARD_TOKEN", "admin-token-with-enough-length")
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        from dashboard.app_container import AppContainer
        from dashboard.app_factory import build_app
        from fastapi.testclient import TestClient

        container = AppContainer(data_dir=str(tmp_path))
        token = container.store.create_access_token(
            label="draft-only publisher",
            project_roles={project.project_id: "publisher"},
            mcp_enabled=True,
            mcp_scope="draft-only",
        )
        client = TestClient(build_app(container), raise_server_exceptions=False)
        return client, container, token["token"]

    def test_draft_only_publisher_cannot_schedule_or_publish(
        self, tmp_path, monkeypatch, project
    ):
        client, container, token = self._auth_client(tmp_path, monkeypatch, project)
        record = container.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content": CLEAN_TWEET,
            }
        )
        review_id = record["review_id"]
        headers = {"Authorization": f"Bearer {token}"}

        approve = client.post(
            f"/api/content/{review_id}/approve",
            json={"publish": True, "use_next_slot": True},
            headers=headers,
        )
        assert approve.status_code == 403

        schedule = client.post(
            f"/api/content/{review_id}/schedule",
            json={"scheduled_date": "2030-01-01T12:00:00Z"},
            headers=headers,
        )
        assert schedule.status_code == 403

        publish = client.post(
            "/api/publish",
            json={"review_id": review_id},
            headers=headers,
        )
        assert publish.status_code == 403

        reply = container.feedback_manager.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "reply",
                "content": "A thoughtful reply that is long enough.",
                "reply_to_url": "https://x.com/a/status/1",
            }
        )
        reply_schedule = client.post(
            f"/api/replies/{reply['review_id']}/schedule",
            json={"scheduled_date": "2030-01-01T12:00:00Z"},
            headers=headers,
        )
        assert reply_schedule.status_code == 403

        form_approve = client.post(
            f"/approve/{review_id}",
            data={"publish": "true", "feedback": "go"},
            headers=headers,
            follow_redirects=False,
        )
        assert form_approve.status_code == 403

        form_schedule = client.post(
            f"/schedule/{review_id}",
            data={"scheduled_date": "2030-01-01", "scheduled_time": "12:00"},
            headers=headers,
            follow_redirects=False,
        )
        assert form_schedule.status_code == 403

        approve_only = client.post(
            f"/api/content/{review_id}/approve",
            json={"publish": False},
            headers=headers,
        )
        assert approve_only.status_code == 200
        assert approve_only.json()["success"] is True

    def test_draft_only_publisher_cannot_nostr_publish_or_sign(
        self, tmp_path, monkeypatch, project
    ):
        client, _container, token = self._auth_client(tmp_path, monkeypatch, project)
        headers = {"Authorization": f"Bearer {token}"}
        signing = client.post(
            f"/api/projects/{project.project_id}/nostr/signing-requests",
            json={"review_id": "review-nostr"},
            headers=headers,
        )
        assert signing.status_code == 403
        publish_due = client.post(
            f"/api/projects/{project.project_id}/nostr/publish-due",
            json={},
            headers=headers,
        )
        assert publish_due.status_code == 403
        listed = client.get(
            f"/api/projects/{project.project_id}/nostr/signing-requests",
            headers=headers,
        )
        assert listed.status_code == 200

