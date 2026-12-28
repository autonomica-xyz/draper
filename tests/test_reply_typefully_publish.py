"""Reply publishing via Typefully v2 (payload shape + service wiring).

Pins the Typefully v2 request shape for replies
(POST /social-sets/{id}/drafts with platforms.x.settings.reply_to_url),
so reply drafts land as actual replies instead of root posts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from feedback.manager import FeedbackManager
from integrations.publishing_provider import PublishRequest
from integrations.typefully_provider import TypefullyProvider
from services.project_context import ProjectContextService
from services.project_service import ProjectService
from services.publishing_service import ProjectPublishingService
from services.review_workflow_service import ReviewWorkflowService
from data.sqlite_store import SQLiteStore


@pytest.fixture
def store(project_data_dir):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    project = pm.create_project("Reply Publish Test", platforms=["twitter"])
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
    # Per-project provider key so scheduling works without env credentials.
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
    return response


class TestTypefullyReplyPayload:
    def test_reply_payload_matches_reference_shape(self):
        provider = TypefullyProvider(api_key="test-key")
        reply_url = "https://x.com/exampledev/status/1234567890123456789"
        request = PublishRequest(
            content="small tools with sharp docs win. more of this please",
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="reply",
            reply_to_url=reply_url,
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-77"})
            result = provider.publish(request)

        assert result.success is True
        assert result.draft_id == "draft-77"
        _, kwargs = post.call_args
        payload = kwargs["json"]
        assert post.call_args[0][0].endswith("/social-sets/100001/drafts")
        # Expected shape: platforms.x.enabled/posts/settings
        assert payload["platforms"]["x"]["enabled"] is True
        assert payload["platforms"]["x"]["posts"] == [
            {"text": "small tools with sharp docs win. more of this please"}
        ]
        assert payload["platforms"]["x"]["settings"] == {"reply_to_url": reply_url}

    def test_reply_is_never_thread_split(self):
        provider = TypefullyProvider(api_key="test-key")
        long_threadlike = "beat one\n\n\n\nbeat two\n\n\n\nbeat three"
        request = PublishRequest(
            content=long_threadlike,
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="reply",
            reply_to_url="https://x.com/a/status/1",
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-78"})
            provider.publish(request)
        payload = post.call_args.kwargs["json"]
        assert len(payload["platforms"]["x"]["posts"]) == 1

    def test_reply_to_post_id_used_when_no_url(self):
        provider = TypefullyProvider(api_key="test-key")
        request = PublishRequest(
            content="reply by id",
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="reply",
            reply_to_post_id="1234567890123456789",
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-79"})
            provider.publish(request)
        payload = post.call_args.kwargs["json"]
        assert payload["platforms"]["x"]["settings"] == {"reply_to_id": "1234567890123456789"}

    def test_scheduled_reply_carries_publish_at(self):
        provider = TypefullyProvider(api_key="test-key")
        request = PublishRequest(
            content="scheduled reply",
            platform="twitter",
            account_id="typefully_100001_twitter",
            content_type="reply",
            reply_to_url="https://x.com/a/status/1",
            scheduled_at=datetime(2026, 10, 16, 16, 22, tzinfo=timezone.utc),
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-80"})
            provider.publish(request)
        payload = post.call_args.kwargs["json"]
        assert payload["publish_at"] == "2026-10-16T16:22:00+00:00"


class TestPublishingServiceWiring:
    def _stack(self, pm, store):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        ctx = ProjectContextService(pm)
        pub = ProjectPublishingService(pm, data_dir=str(store.data_dir), project_context=ctx)
        rw = ReviewWorkflowService(fm, ctx, pub)
        return fm, rw

    def test_review_record_reply_fields_reach_provider(self, pm, store, project):
        fm, rw = self._stack(pm, store)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "reply",
                "content": "sharp observation",
                "reply_to_url": "https://x.com/someone/status/42",
                "reply_to_post_id": "42",
                "reply_target_author": "someone",
            },
            "TEST",
        )
        review_id = record["review_id"]

        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-91"})
            rw.transition(review_id, "approve")
            scheduled = rw.transition(
                review_id, "schedule", scheduled_date="2026-10-16T16:22:00+00:00"
            )

        assert scheduled.status.value == "scheduled"
        payload = post.call_args.kwargs["json"]
        assert payload["platforms"]["x"]["settings"]["reply_to_url"] == (
            "https://x.com/someone/status/42"
        )
        # account resolved from the project's twitter social set mapping
        assert post.call_args[0][0].endswith("/social-sets/100001/drafts")

    def test_platform_x_normalizes_to_twitter_social_set(self, pm, store, project):
        fm, rw = self._stack(pm, store)
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "x",
                "content_type": "reply",
                "content": "platform x naming",
                "reply_to_url": "https://x.com/who/status/9",
            },
            "TEST",
        )
        with patch("integrations.typefully_provider.requests.post") as post:
            post.return_value = _fake_response({"id": "draft-92"})
            rw.transition(record["review_id"], "approve")
            rw.transition(record["review_id"], "schedule", use_next_slot=True)

        assert post.call_args[0][0].endswith("/social-sets/100001/drafts")
        assert post.call_args.kwargs["json"]["platforms"]["x"]["enabled"] is True


class TestProviderDraftLookup:
    def test_get_draft_matches_by_id(self):
        provider = TypefullyProvider(api_key="test-key")
        drafts = [{"id": "a1", "status": "scheduled"}, {"id": "b2", "status": "published"}]
        with patch.object(provider, "list_drafts_for_social_set", return_value=drafts) as list_mock:
            draft = provider.get_draft(100001, "b2")
        assert draft["status"] == "published"
        list_mock.assert_called_once_with(100001)
