"""Postiz service tests: flags, instance isolation, cross-brand, guardrails,
dry-run payloads, and the metrics/status reconcile loop.

All tests are offline: the Postiz provider is either injected as a fake or
``requests.request`` is patched to fail the test on any HTTP call.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from integrations.publishing_provider import PublishRequest
from services.postiz_service import (
    DEDICATED_INSTANCE_IS_SHARED,
    DISABLED_MESSAGE,
    PostizPublishError,
    PostizService,
    normalize_channels,
    postiz_routes_platform,
    requires_dedicated_instance,
    resolve_config,
)
from services.project_service import ProjectService

ENV_ON = {
    "DRAPER_POSTIZ_ENABLED": "1",
    "POSTIZ_URL": "https://shared.example.com",
    "POSTIZ_API_KEY": "shared-key",
}


class FakePostizProvider:
    """Offline stand-in for PostizProvider (sync/reconcile tests)."""

    def __init__(self, posts=None, metrics=None):
        self.posts = posts or {}
        self.metrics = metrics or {}
        self.analytic_calls = []

    def fetch_post(self, post_id, **_kwargs):
        return self.posts.get(str(post_id))

    def fetch_post_metrics(self, post_id, days=14):
        self.analytic_calls.append(post_id)
        return self.metrics.get(str(post_id), {})


@pytest.fixture
def store(project_data_dir):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def fm(store):
    return FeedbackManager(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    return pm.create_project("Channel A", platforms=["twitter"])


def _enable_project(pm, project_id, *, channels=None, customer_id=None, dedicated_instance=False):
    settings = pm.get_project_settings(project_id)
    settings["postiz_enabled"] = True
    if channels is not None:
        settings["postiz_channels"] = channels
    if customer_id:
        settings["postiz_customer_id"] = customer_id
    if dedicated_instance:
        settings["postiz_dedicated_instance"] = True
    pm.save_project_settings(project_id, settings)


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


class TestFlagsDisabledByDefault:
    def test_both_flags_required_for_enabled(self, pm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        # env off -> disabled
        config = resolve_config(pm, project.project_id, environ={})
        assert config["enabled"] is False
        assert config["project_enabled"] is True
        assert config["env_enabled"] is False
        # env on -> enabled
        config = resolve_config(pm, project.project_id, environ=dict(ENV_ON))
        assert config["enabled"] is True

    def test_default_project_has_postiz_off(self, pm, project):
        config = resolve_config(pm, project.project_id, environ=dict(ENV_ON))
        assert config["project_enabled"] is False
        assert config["enabled"] is False
        assert config["channels"] == {}

    def test_project_flag_off_means_no_publish(self, pm, project, store, fm):
        # env on but project flag off -> pre-publish refuses, no HTTP.
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            project.project_id,
            platform="reddit",
            content="hello",
            is_reply=False,
        )
        assert error is not None
        assert error.code == "not_configured"
        assert error.message == DISABLED_MESSAGE


class TestCredentials:
    def test_api_key_resolution_env_then_file_then_secret(self, pm, project, tmp_path):
        from services.secrets import ProjectSecretService

        secrets_service = ProjectSecretService(pm)
        # per-project secret wins over env
        pm.save_project_secrets(
            project.project_id,
            {"postiz": {"url": "https://brand.example.com", "api_key": "brand-key"}},
        )
        config = resolve_config(
            pm, project.project_id, secret_service=secrets_service, environ=dict(ENV_ON)
        )
        assert config["base_url"] == "https://brand.example.com"
        assert config["api_key"] == "brand-key"

        key_file = tmp_path / "postiz.key"
        key_file.write_text("file-key\n")
        environ = dict(ENV_ON)
        environ.pop("POSTIZ_API_KEY")
        environ["POSTIZ_API_KEY_FILE"] = str(key_file)
        config = resolve_config(pm, project.project_id, environ=environ)
        assert config["api_key"] == "file-key"

    def test_status_never_exposes_the_key(self, pm, project, store, fm):
        _enable_project(pm, project.project_id)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        status = service.status(project.project_id)
        import json

        dumped = json.dumps(status)
        assert "shared-key" not in dumped
        assert status["api_key_configured"] is True
        assert status["url_configured"] is True
        # ping attempted (fails offline) but recorded as an error, not a key leak
        assert status["ping"] is None


class TestDedicatedInstanceIsolation:
    def test_isolation_is_opt_in_via_settings(self):
        assert requires_dedicated_instance({"postiz_dedicated_instance": True}) is True
        assert requires_dedicated_instance({"postiz_dedicated_instance": False}) is False
        assert requires_dedicated_instance({}) is False
        assert requires_dedicated_instance(None) is False

    def test_isolated_refused_on_shared_instance(self, pm, store, fm):
        isolated = pm.create_project("Isolated Brand", platforms=["twitter"])
        _enable_project(
            pm, isolated.project_id, channels=dict(REDDIT_CHANNEL), dedicated_instance=True
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            isolated.project_id, platform="reddit", content="hi", is_reply=False
        )
        assert error is not None
        assert error.code == "not_configured"
        assert "Dedicated-instance isolation" in error.message
        assert "DIFFERENT instance" in error.message

    def test_isolated_refused_when_own_url_equals_shared_url(self, pm, store, fm):
        isolated = pm.create_project("Isolated Brand", platforms=["twitter"])
        _enable_project(
            pm, isolated.project_id, channels=dict(REDDIT_CHANNEL), dedicated_instance=True
        )
        pm.save_project_secrets(
            isolated.project_id,
            {"postiz": {"url": "https://shared.example.com", "api_key": "own-key"}},
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            isolated.project_id, platform="reddit", content="hi", is_reply=False
        )
        assert error is not None
        assert error.message == DEDICATED_INSTANCE_IS_SHARED

    def test_isolated_allowed_with_separate_instance(self, pm, store, fm):
        isolated = pm.create_project("Isolated Brand", platforms=["twitter"])
        _enable_project(
            pm, isolated.project_id, channels=dict(REDDIT_CHANNEL), dedicated_instance=True
        )
        pm.save_project_secrets(
            isolated.project_id,
            {"postiz": {"url": "https://isolated-postiz.example.com", "api_key": "own-key"}},
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        assert (
            service.pre_publish_check(
                isolated.project_id, platform="reddit", content="hi", is_reply=False
            )
            is None
        )
        provider = service.provider_for(isolated.project_id)
        assert provider.base_url == "https://isolated-postiz.example.com"
        assert provider.api_key == "own-key"

    def test_isolated_with_own_instance_still_blocked_from_shared_integration(self, pm, store, fm):
        other = pm.create_project("Channel B", platforms=["twitter"])
        _enable_project(pm, other.project_id, channels=dict(REDDIT_CHANNEL))
        isolated = pm.create_project("Isolated Brand", platforms=["twitter"])
        _enable_project(
            pm, isolated.project_id, channels=dict(REDDIT_CHANNEL), dedicated_instance=True
        )
        pm.save_project_secrets(
            isolated.project_id,
            {"postiz": {"url": "https://isolated-postiz.example.com", "api_key": "own-key"}},
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            isolated.project_id, platform="reddit", content="hi", is_reply=False
        )
        assert error is not None
        assert error.code == "guardrail_blocked"
        assert "Cross-brand channel reuse" in error.message


class TestCrossBrandChannelReuse:
    def test_set_channel_mapping_refuses_duplicate_integration(self, pm, store, fm, project):
        other = pm.create_project("Channel B", platforms=["twitter"])
        _enable_project(pm, other.project_id, channels=dict(REDDIT_CHANNEL))
        _enable_project(pm, project.project_id)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        result = service.set_channel_mapping(
            project.project_id, "reddit", integration_id="int-reddit-1"
        )
        assert result["success"] is False
        assert "Cross-brand channel reuse" in result["error"]
        assert result["code"] == "guardrail_blocked"
        # nothing persisted
        settings = pm.get_project_settings(project.project_id)
        assert settings.get("postiz_channels", {}) == {}

    def test_pre_publish_refuses_duplicate_integration(self, pm, store, fm, project):
        other = pm.create_project("Channel B", platforms=["twitter"])
        _enable_project(pm, other.project_id, channels=dict(REDDIT_CHANNEL))
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            project.project_id, platform="reddit", content="hi", is_reply=False
        )
        assert error is not None
        assert error.code == "guardrail_blocked"

    def test_same_project_two_platforms_share_integration_is_allowed(self, pm, store, fm, project):
        channels = dict(REDDIT_CHANNEL)
        channels["lemmy"] = {
            "integration_id": "int-reddit-1",
            "identifier": "lemmy",
            "enabled": True,
            "settings": {},
        }
        _enable_project(pm, project.project_id, channels=channels)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        assert (
            service.pre_publish_check(
                project.project_id, platform="lemmy", content="hi", is_reply=False
            )
            is None
        )


class TestGuardrailsOnPostizPath:
    def test_brand_ban_blocks_post(self, pm, store, fm, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"banned_phrases": ["guaranteed alpha"]}
        settings["postiz_enabled"] = True
        settings["postiz_channels"] = dict(REDDIT_CHANNEL)
        pm.save_project_settings(project.project_id, settings)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            project.project_id,
            platform="reddit",
            content="This is a guaranteed alpha opportunity",
            is_reply=False,
        )
        assert error is not None
        assert error.code == "guardrail_blocked"
        assert any(v["code"] == "brand_ban_violation" for v in error.violations)

    def test_reply_link_block_and_pacing(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))

        # No links in replies
        error = service.pre_publish_check(
            project.project_id,
            platform="reddit",
            content="check https://spam.example.com",
            is_reply=True,
        )
        assert error is not None
        assert any(v["code"] == "link_not_allowed" for v in error.violations)

        # Pacing: an existing scheduled reply 1 minute earlier blocks.
        existing = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "reddit",
                "content_type": "reply",
                "content": "existing reply",
            },
            "TEST",
        )
        record = fm._load_review_record(existing["review_id"])
        record["status"] = "scheduled"
        record["scheduled_at"] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        record["post_data"]["reply_target_author"] = "someone"
        fm._save_review_record(existing["review_id"], record)

        soon = datetime.now(timezone.utc) + timedelta(minutes=2)
        error = service.pre_publish_check(
            project.project_id,
            platform="reddit",
            content="a fresh reply",
            is_reply=True,
            reply_target_author="someone",
            scheduled_at=soon,
        )
        assert error is not None
        codes = {v["code"] for v in error.violations}
        assert "author_cap_exceeded" in codes
        assert "min_spacing_violation" in codes

    def test_cross_brand_mention_blocks(self, pm, store, fm, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"cross_brand_mentions": ["@competitor"]}
        settings["postiz_enabled"] = True
        settings["postiz_channels"] = dict(REDDIT_CHANNEL)
        pm.save_project_settings(project.project_id, settings)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        error = service.pre_publish_check(
            project.project_id,
            platform="reddit",
            content="better than @competitor for sure",
            is_reply=False,
        )
        assert error is not None
        assert any(v["code"] == "cross_brand_mention" for v in error.violations)


class TestDryRunPayload:
    def test_dry_run_returns_payload_without_post(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP on dry run"),
        ):
            built = service.build_schedule_payload(
                project.project_id,
                "reddit",
                content="hello world",
                scheduled_at=datetime(2026, 4, 1, 9, 0, tzinfo=timezone.utc),
            )
        assert built["post_type"] == "schedule"
        assert built["integration_id"] == "int-reddit-1"
        payload = built["payload"]
        assert payload["type"] == "schedule"
        assert payload["date"] == "2026-04-01T09:00:00+00:00"
        assert payload["posts"][0]["integration"] == {"id": "int-reddit-1"}
        assert payload["posts"][0]["settings"]["__type"] == "reddit"
        assert payload["posts"][0]["value"] == [{"content": "hello world", "image": []}]
        assert built["base_url"] == "https://shared.example.com"

    def test_missing_settings_error_lists_fields(self, pm, store, fm, project):
        channels = {
            "youtube": {
                "integration_id": "int-yt",
                "identifier": "youtube",
                "enabled": True,
                "settings": {},
            }
        }
        _enable_project(pm, project.project_id, channels=channels)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        with pytest.raises(PostizPublishError) as exc_info:
            service.build_schedule_payload(project.project_id, "youtube", content="video")
        assert exc_info.value.code == "invalid_settings"
        assert "title" in str(exc_info.value) and "type" in str(exc_info.value)


class TestRoutingDecision:
    def test_routes_platform(self, pm, project):
        # No opt-in (flag off, no mappings): never routed.
        assert postiz_routes_platform(pm, project.project_id, "reddit") is False
        assert (
            postiz_routes_platform(pm, project.project_id, "reddit", environ=dict(ENV_ON)) is False
        )

        # Project opted in (flag on + mapped): routed even when the env
        # flag is off -- the gate then returns the exact disabled error.
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        assert postiz_routes_platform(pm, project.project_id, "reddit") is True
        assert (
            postiz_routes_platform(pm, project.project_id, "tiktok", environ=dict(ENV_ON))
            is True  # opted-in project: unmapped platforms reach the gate
        )

        # Opted in only via a mapping (flag off): still routed so the gate
        # reports the disabled state precisely.
        settings = pm.get_project_settings(project.project_id)
        settings["postiz_enabled"] = False
        settings["postiz_channels"] = dict(REDDIT_CHANNEL)
        pm.save_project_settings(project.project_id, settings)
        assert postiz_routes_platform(pm, project.project_id, "reddit") is True

    def test_normalize_channels(self):
        channels = normalize_channels(
            {
                "Reddit": {"integration_id": "a", "enabled": False},
                "x": {"integration_id": "b", "settings": {"who_can_reply_post": "everyone"}},
                "broken": {},
                "junk": "nope",
            }
        )
        assert set(channels) == {"reddit", "x"}
        assert channels["reddit"]["enabled"] is False
        assert channels["x"]["settings"] == {"who_can_reply_post": "everyone"}


def _postiz_record(store, project_id, *, post_id, status="scheduled", platform="reddit"):
    record = {
        "review_id": f"2026-04-01T00:00:00-{post_id}",
        "project_id": project_id,
        "status": status,
        "published_via": "postiz",
        "draft_id": post_id,
        "scheduled_at": "2026-04-01T09:00:00+00:00",
        "post_data": {
            "project_id": project_id,
            "platform": platform,
            "content_type": "post",
            "content": f"content {post_id}",
        },
    }
    store.save_review_record(record)
    return record


class TestSyncMetrics:
    def test_disabled_or_no_records_is_noop(self, pm, store, fm, project):
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        # disabled -> skipped
        result = service.sync_metrics(project.project_id, provider=FakePostizProvider())
        assert result.get("skipped") == DISABLED_MESSAGE

        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        # no postiz records -> empty sync, provider untouched
        result = service.sync_metrics(project.project_id, provider=FakePostizProvider())
        assert result["success"] is True
        assert result["checked"] == 0

    def test_published_marks_record_and_stores_release_url(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        record = _postiz_record(store, project.project_id, post_id="pz-1")
        provider = FakePostizProvider(
            posts={
                "pz-1": {
                    "id": "pz-1",
                    "state": "PUBLISHED",
                    "releaseURL": "https://reddit.com/r/x/1",
                }
            },
            metrics={"pz-1": {"likes": 7, "comments": 2, "shares": 1, "impressions": 500}},
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        result = service.sync_metrics(project.project_id, provider=provider)
        assert result["published_marked"] == 1
        assert result["metrics_updated"] == 1
        stored = store.get_review_record(record["review_id"])
        assert stored["status"] == "published"
        assert stored["post_url"] == "https://reddit.com/r/x/1"
        assert stored["draft_url"] == "https://reddit.com/r/x/1"
        metrics = stored["reply_metrics"]
        assert metrics["likes"] == 7
        assert metrics["replies"] == 2
        assert metrics["shares"] == 1
        assert metrics["impressions"] == 500
        assert metrics["engagement"] == 10
        assert metrics["engagement_rate"] == round(10 / 500, 4)
        assert metrics["provider"] == "postiz"
        assert metrics["postiz_state"] == "PUBLISHED"

    def test_queue_stays_scheduled(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        record = _postiz_record(store, project.project_id, post_id="pz-2")
        provider = FakePostizProvider(
            posts={"pz-2": {"id": "pz-2", "state": "QUEUE", "releaseURL": ""}}
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        result = service.sync_metrics(project.project_id, provider=provider)
        stored = store.get_review_record(record["review_id"])
        assert stored["status"] == "scheduled"
        assert result["published_marked"] == 0

    def test_error_surfaces_error_text_and_resets(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        record = _postiz_record(store, project.project_id, post_id="pz-3")
        provider = FakePostizProvider(
            posts={"pz-3": {"id": "pz-3", "state": "ERROR", "error": "subreddit banned"}}
        )
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        result = service.sync_metrics(project.project_id, provider=provider)
        assert result["errors_surfaced"] == 1
        stored = store.get_review_record(record["review_id"])
        assert stored["status"] == "pending_review"
        assert stored["postiz_error"] == "subreddit banned"
        assert "Postiz reported ERROR" in stored["scheduling_error"]
        assert any("ERROR" in h.get("feedback", "") for h in stored["feedback_history"])

    def test_isolated_issue_blocks_sync_without_http(self, pm, store, fm):
        isolated = pm.create_project("Isolated Brand", platforms=["twitter"])
        _enable_project(
            pm, isolated.project_id, channels=dict(REDDIT_CHANNEL), dedicated_instance=True
        )
        _postiz_record(store, isolated.project_id, post_id="pz-4")
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            result = service.sync_metrics(isolated.project_id, provider=FakePostizProvider())
        assert result["success"] is False
        assert any("Dedicated-instance isolation" in e for e in result["errors"])

    def test_reply_metrics_sync_project_includes_postiz_branch(
        self, pm, store, fm, project, monkeypatch
    ):
        from services.reply_metrics import ReplyMetricsService

        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "shared-key")
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        _postiz_record(store, project.project_id, post_id="pz-5")
        provider = FakePostizProvider(
            posts={"pz-5": {"id": "pz-5", "state": "PUBLISHED", "releaseURL": "https://x/5"}},
            metrics={"pz-5": {"likes": 3}},
        )
        service = ReplyMetricsService(feedback_manager=fm, project_manager=pm, store=store)
        with patch.object(PostizService, "provider_for", return_value=provider):
            result = service.sync_project(project.project_id)
        assert result["postiz"]["published_marked"] == 1
        stored = store.list_review_records(project_id=project.project_id)[0]
        assert stored["reply_metrics"]["likes"] == 3

    def test_sync_skips_records_without_post_id(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        record = _postiz_record(store, project.project_id, post_id="pz-6")
        record.pop("draft_id")
        store.save_review_record(record)
        provider = FakePostizProvider()
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        result = service.sync_metrics(project.project_id, provider=provider)
        assert result["checked"] == 0


class TestProviderFor:
    def test_provider_not_ready_without_url_or_key(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        environ = {"DRAPER_POSTIZ_ENABLED": "1"}  # no URL / key
        service = PostizService(pm, store=store, feedback_manager=fm, environ=environ)
        with pytest.raises(PostizPublishError) as exc_info:
            service.provider_for(project.project_id)
        assert "not configured" in str(exc_info.value)

    def test_provider_publish_refuses_third_party_reply(self, pm, store, fm, project):
        _enable_project(pm, project.project_id, channels=dict(REDDIT_CHANNEL))
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        provider = service.provider_for(project.project_id)
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            result = provider.publish(
                PublishRequest(
                    content="reply",
                    platform="reddit",
                    content_type="reply",
                    reply_to_post_id="42",
                )
            )
        assert result.success is False
        assert result.error_code.value == "unsupported"


class TestSetChannelMapping:
    def test_set_and_clear_roundtrip(self, pm, store, fm, project):
        _enable_project(pm, project.project_id)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        # Postiz reachable: integration exists (mocked HTTP).
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_integration_response(),
        ):
            result = service.set_channel_mapping(
                project.project_id, "telegram", integration_id="int-tg-7"
            )
        assert result["success"] is True
        assert result["mapping"]["identifier"] == "telegram"
        settings = pm.get_project_settings(project.project_id)
        assert settings["postiz_channels"]["telegram"]["integration_id"] == "int-tg-7"

        result = service.set_channel_mapping(project.project_id, "telegram", clear=True)
        assert result["success"] is True
        settings = pm.get_project_settings(project.project_id)
        assert "telegram" not in settings["postiz_channels"]

    def test_unknown_integration_refused_when_reachable(self, pm, store, fm, project):
        _enable_project(pm, project.project_id)
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_integration_response(),
        ):
            result = service.set_channel_mapping(
                project.project_id, "telegram", integration_id="int-unknown"
            )
        assert result["success"] is False
        assert "not found" in result["error"]

    def test_mapping_requires_enabled_postiz(self, pm, store, fm, project):
        service = PostizService(pm, store=store, feedback_manager=fm, environ=dict(ENV_ON))
        result = service.set_channel_mapping(
            project.project_id, "telegram", integration_id="int-tg-7"
        )
        assert result["success"] is False
        assert result["code"] == "not_configured"


def _integration_response():
    from unittest.mock import MagicMock

    response = MagicMock()
    response.status_code = 200
    response.json.return_value = [
        {"id": "int-tg-7", "name": "Draper TG", "identifier": "telegram", "disabled": False},
        {"id": "int-reddit-1", "name": "Draper R", "identifier": "reddit", "disabled": False},
    ]
    response.text = ""
    return response
