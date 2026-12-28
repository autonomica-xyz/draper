"""Routing + guardrail integration tests for the Postiz path.

Covers: platform routing through ProjectPublishingService, disabled
behavior (exact message, zero HTTP), third-party reply refusal, dedicated-instance
isolation, cross-brand reuse, and guardrail blocking via the review
workflow.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from services.postiz_service import PostizService
from services.project_context import ProjectContextService
from services.project_service import ProjectService
from services.publishing_service import ProjectPublishingService
from services.review_workflow_service import ReviewWorkflowService

ENV_ON = {
    "DRAPER_POSTIZ_ENABLED": "1",
    "POSTIZ_URL": "https://shared.example.com",
    "POSTIZ_API_KEY": "shared-key",
}

REDDIT_CHANNEL = {
    "reddit": {
        "integration_id": "int-reddit-1",
        "identifier": "reddit",
        "enabled": True,
        "settings": {
            "subreddit": [
                {
                    "value": {
                        "subreddit": "drapertest",
                        "title": "Hello",
                        "type": "self",
                        "url": "",
                        "is_flair_required": False,
                        "flair": None,
                    }
                }
            ]
        },
    }
}

TELEGRAM_CHANNEL = {
    "telegram": {"integration_id": "int-tg-1", "identifier": "telegram", "enabled": True}
}


def _post_response(json_data):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = json_data
    response.text = ""
    return response


@pytest.fixture
def store(project_data_dir, monkeypatch):
    for key in ("DRAPER_POSTIZ_ENABLED", "POSTIZ_URL", "POSTIZ_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def fm(store):
    return FeedbackManager(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    project = pm.create_project("Channel A", platforms=["twitter"])
    settings = pm.get_project_settings(project.project_id)
    settings["postiz_enabled"] = True
    settings["postiz_channels"] = dict(REDDIT_CHANNEL)
    pm.save_project_settings(project.project_id, settings)
    return project


@pytest.fixture
def publishing(pm, store, fm):
    return ProjectPublishingService(
        pm,
        data_dir=str(store.data_dir),
        project_context=ProjectContextService(pm),
        store=store,
        feedback_manager=fm,
    )


def _env(monkeypatch, enabled=True):
    monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1" if enabled else "0")
    monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "shared-key")


class TestPlatformRouting:
    def test_reddit_routes_to_postiz_when_enabled_and_mapped(
        self, monkeypatch, project, publishing, fm
    ):
        _env(monkeypatch)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "hello r/drapertest",
            },
            "TEST",
        )
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_post_response({"id": "pz-route-1"}),
        ) as request_mock:
            attempt = publishing.publish_record(
                record,
                scheduled_at="2026-04-02T10:00:00+00:00",
            )
        assert attempt.result.success is True
        assert attempt.result.provider == "postiz"
        assert attempt.result.post_id == "pz-route-1"
        assert attempt.provider_name == "postiz"
        assert attempt.scheduled_at == datetime(2026, 4, 2, 10, 0, tzinfo=timezone.utc)
        args, kwargs = request_mock.call_args
        assert args[1].endswith("/api/public/v1/posts")
        payload = kwargs["json"]
        assert payload["type"] == "schedule"
        assert payload["posts"][0]["integration"] == {"id": "int-reddit-1"}

    def test_twitter_still_routes_to_typefully(self, monkeypatch, project, publishing, fm, pm):
        _env(monkeypatch)
        settings = pm.get_project_settings(project.project_id)
        settings["social_profiles"] = [
            {
                "platform": "twitter",
                "provider": "typefully",
                "account_id": "typefully_100001_twitter",
                "enabled": True,
            }
        ]
        settings["postiz_channels"] = dict(REDDIT_CHANNEL)
        pm.save_project_settings(project.project_id, settings)
        pm.save_project_secrets(project.project_id, {"typefully": {"api_key": "tf-key"}})
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "post",
                "content": "tweet body",
            },
            "TEST",
        )
        with patch(
            "integrations.typefully_provider.requests.post",
            return_value=_post_response({"id": "tf-1"}),
        ) as tf_post:
            attempt = publishing.publish_record(record)
        assert attempt.provider_name == "typefully"
        assert attempt.result.success is True
        tf_post.assert_called_once()

    def test_unmapped_platform_fails_clean(self, monkeypatch, project, publishing, fm):
        _env(monkeypatch)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "tiktok",  # not mapped
                "content_type": "post",
                "content": "video",
            },
            "TEST",
        )
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            attempt = publishing.publish_record(record)
        assert attempt.result.success is False
        assert attempt.result.error_code.value == "invalid_account"
        assert "No enabled Postiz channel mapping" in attempt.result.error


class TestDisabledBehavior:
    def test_env_flag_off_exact_error_no_http(self, monkeypatch, project, publishing, fm):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "")  # global OFF
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "shared-key")
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "hello",
            },
            "TEST",
        )
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP when disabled"),
        ):
            attempt = publishing.publish_record(record)
        assert attempt.result.success is False
        assert attempt.result.error == (
            "Postiz publisher disabled (DRAPER_POSTIZ_ENABLED / project postiz_enabled)"
        )
        assert attempt.result.error_code.value == "not_configured"

    def test_project_flag_off_exact_error_no_http(self, monkeypatch, project, publishing, fm, pm):
        _env(monkeypatch)
        settings = pm.get_project_settings(project.project_id)
        settings["postiz_enabled"] = False
        pm.save_project_settings(project.project_id, settings)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "hello",
            },
            "TEST",
        )
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP when disabled"),
        ):
            attempt = publishing.publish_record(record)
        assert attempt.result.success is False
        assert "Postiz publisher disabled" in attempt.result.error

    def test_disabled_postiz_not_registered_in_manager(self, monkeypatch, project, publishing):
        publishing_manager = publishing.build_manager(project.project_id)
        assert "postiz" not in publishing_manager.providers

    def test_enabled_postiz_registered_in_manager(self, monkeypatch, project, publishing):
        _env(monkeypatch)
        publishing_manager = publishing.build_manager(project.project_id)
        assert "postiz" in publishing_manager.providers
        assert publishing_manager.providers["postiz"].get_name() == "postiz"


class TestReplyRefusalAndWorkflow:
    def test_third_party_reply_refused_via_workflow(self, monkeypatch, project, publishing, fm):
        _env(monkeypatch)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "reply",
                "content": "a reply",
                "reply_to_url": "https://reddit.com/r/other/comments/abc",
                "reply_to_post_id": "abc",
                "reply_target_author": "someone",
            },
            "TEST",
        )
        review_id = record["review_id"]
        workflow = ReviewWorkflowService(fm, ProjectContextService(pm), publishing)
        workflow.transition(review_id, "approve")
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP for third-party reply"),
        ):
            from services.review_workflow_service import ReviewTransitionError

            with pytest.raises(ReviewTransitionError) as exc_info:
                workflow.transition(review_id, "schedule", use_next_slot=True)
        assert "third-party" in str(exc_info.value.message)
        stored = fm._load_review_record(review_id)
        # The schedule-fail-visibility patch keeps refused items
        # Pipeline-visible: never stuck in approved, always with the
        # refusal reason in scheduling_error.
        assert stored["status"] in ("approved", "pending_review")
        assert "third-party" in (stored.get("scheduling_error") or "")

    def test_follow_up_on_own_postiz_post_is_allowed(
        self, monkeypatch, project, publishing, fm, store
    ):
        _env(monkeypatch)
        parent = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "parent post",
            },
            "TEST",
        )
        # The parent already went out via Postiz.
        parent_record = fm._load_review_record(parent["review_id"])
        parent_record["status"] = "published"
        parent_record["published_via"] = "postiz"
        parent_record["draft_id"] = "pz-parent-1"
        fm._save_review_record(parent["review_id"], parent_record)

        reply = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "reply",
                "content": "follow-up comment on our own post",
                "reply_to_post_id": "pz-parent-1",
                "reply_target_author": "",
            },
            "TEST",
        )
        review_id = reply["review_id"]
        workflow = ReviewWorkflowService(fm, ProjectContextService(pm), publishing)
        workflow.transition(review_id, "approve")
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_post_response({"id": "pz-followup-1"}),
        ) as request_mock:
            scheduled = workflow.transition(review_id, "schedule", use_next_slot=True)
        assert scheduled.raw["status"] == "scheduled"
        assert scheduled.raw["published_via"] == "postiz"
        payload = request_mock.call_args.kwargs["json"]
        assert payload["posts"][0]["value"][0]["content"] == ("follow-up comment on our own post")

    def test_guardrail_ban_blocks_via_workflow(self, monkeypatch, project, publishing, fm, pm):
        _env(monkeypatch)
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"banned_phrases": ["risk free"]}
        pm.save_project_settings(project.project_id, settings)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "totally risk free returns",
            },
            "TEST",
        )
        review_id = record["review_id"]
        workflow = ReviewWorkflowService(fm, ProjectContextService(pm), publishing)
        workflow.transition(review_id, "approve")
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            from services.review_workflow_service import ReviewTransitionError

            with pytest.raises(ReviewTransitionError) as exc_info:
                workflow.transition(review_id, "schedule", use_next_slot=True)
        assert "guardrail" in str(exc_info.value.message).lower()

    def test_isolated_refused_via_workflow(self, monkeypatch, pm, store, fm, publishing):
        _env(monkeypatch)
        isolated = pm.create_project("Isolated Brand", platforms=["twitter"])
        settings = pm.get_project_settings(isolated.project_id)
        settings["postiz_enabled"] = True
        settings["postiz_dedicated_instance"] = True
        settings["postiz_channels"] = dict(TELEGRAM_CHANNEL)
        pm.save_project_settings(isolated.project_id, settings)
        record = fm.add_for_review(
            {
                "project_id": isolated.project_id,
                "platform": "telegram",
                "content_type": "post",
                "content": "hello telegram",
            },
            "TEST",
        )
        review_id = record["review_id"]
        workflow = ReviewWorkflowService(fm, ProjectContextService(pm), publishing)
        workflow.transition(review_id, "approve")
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            from services.review_workflow_service import ReviewTransitionError

            with pytest.raises(ReviewTransitionError) as exc_info:
                workflow.transition(review_id, "schedule", use_next_slot=True)
        assert "Dedicated-instance isolation" in str(exc_info.value.message)
        stored = fm._load_review_record(review_id)
        assert stored["status"] in ("approved", "pending_review")
        assert "Dedicated-instance isolation" in (stored.get("scheduling_error") or "")

    def test_cross_brand_refused_via_workflow(
        self, monkeypatch, pm, store, fm, publishing, project
    ):
        _env(monkeypatch)
        other = pm.create_project("Channel B", platforms=["twitter"])
        other_settings = pm.get_project_settings(other.project_id)
        other_settings["postiz_enabled"] = True
        other_settings["postiz_channels"] = dict(REDDIT_CHANNEL)
        pm.save_project_settings(other.project_id, other_settings)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "hello",
            },
            "TEST",
        )
        review_id = record["review_id"]
        workflow = ReviewWorkflowService(fm, ProjectContextService(pm), publishing)
        workflow.transition(review_id, "approve")
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            from services.review_workflow_service import ReviewTransitionError

            with pytest.raises(ReviewTransitionError) as exc_info:
                workflow.transition(review_id, "schedule", use_next_slot=True)
        assert "Cross-brand channel reuse" in str(exc_info.value.message)


class TestPostizPublishRequestExtras:
    def test_provider_settings_override_and_follow_ups_reach_payload(
        self, monkeypatch, project, publishing, fm
    ):
        _env(monkeypatch)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "post",
                "content": "main",
            },
            "TEST",
        )
        overrides = {
            "subreddit": [
                {
                    "value": {
                        "subreddit": "override",
                        "title": "Other",
                        "type": "self",
                        "url": "",
                        "is_flair_required": False,
                        "flair": None,
                    }
                }
            ]
        }
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_post_response({"id": "pz-2"}),
        ) as request_mock:
            attempt = publishing.publish_record(
                record,
                scheduled_at="2026-04-02T10:00:00+00:00",
            )
        # No overrides on the workflow path: mapping defaults win.
        payload = request_mock.call_args.kwargs["json"]
        assert payload["posts"][0]["settings"]["subreddit"][0]["value"]["subreddit"] == (
            "drapertest"
        )
        assert attempt.result.success is True

        # Direct provider path: per-request overrides + follow-ups apply.
        service = PostizService(
            publishing.project_manager, store=publishing.store, environ=dict(ENV_ON)
        )
        built = service.build_schedule_payload(
            project.project_id,
            "reddit",
            content="main",
            follow_up_items=["update 1"],
            provider_settings=overrides,
        )
        settings = built["payload"]["posts"][0]["settings"]
        assert settings["subreddit"][0]["value"]["subreddit"] == "override"
        values = built["payload"]["posts"][0]["value"]
        assert [item["content"] for item in values] == ["main", "update 1"]
