"""Postiz provider tests: auth header, payload shapes, refusals, no-HTTP gates.

All tests are offline: ``requests.request`` is patched (usually to blow up
so any accidental HTTP call fails the test).
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from integrations.postiz_provider import (
    DISABLED_MESSAGE,
    PostizClient,
    PostizProvider,
    extract_post_ids,
    normalize_post_metrics,
    validate_provider_settings,
)
from integrations.publishing_provider import PublishRequest


def _fake_response(json_data=None, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = json_data if json_data is not None else {}
    response.text = ""
    return response


@pytest.fixture
def no_http():
    """Any HTTP call fails the test."""
    with patch(
        "integrations.postiz_provider.requests.request",
        side_effect=AssertionError("Postiz provider made an HTTP call"),
    ) as mock:
        yield mock


def _provider(**overrides):
    kwargs = dict(
        base_url="https://postiz.example.com",
        api_key="pz-key-123",
        enabled=True,
        channels={
            "reddit": {
                "integration_id": "int-reddit",
                "identifier": "reddit",
                "enabled": True,
                "settings": {
                    "subreddit": [
                        {
                            "value": {
                                "subreddit": "drapertest",
                                "title": "Default title",
                                "type": "self",
                                "url": "",
                                "is_flair_required": False,
                                "flair": None,
                            }
                        }
                    ]
                },
            },
            "x": {
                "integration_id": "int-x",
                "identifier": "x",
                "enabled": True,
                "settings": {"who_can_reply_post": "everyone"},
            },
            "telegram": {
                "integration_id": "int-tg",
                "identifier": "telegram",
                "enabled": True,
                "settings": {},
            },
        },
    )
    kwargs.update(overrides)
    return PostizProvider(**kwargs)


class TestDisabledByDefault:
    def test_default_constructor_is_off_and_makes_no_http(self, no_http, monkeypatch):
        monkeypatch.delenv("DRAPER_POSTIZ_ENABLED", raising=False)
        provider = PostizProvider()
        assert provider.enabled is False
        assert provider.is_configured() is False
        result = provider.publish(
            PublishRequest(content="hi", platform="reddit", account_id="int-reddit")
        )
        assert result.success is False
        assert result.error == DISABLED_MESSAGE
        assert result.error_code.value == "not_configured"
        no_http.assert_not_called()

    def test_disabled_provider_publish_returns_clean_result(self, no_http):
        provider = _provider(enabled=False)
        result = provider.publish(
            PublishRequest(content="hi", platform="reddit", account_id="int-reddit")
        )
        assert result.success is False
        assert result.error == (
            "Postiz publisher disabled (DRAPER_POSTIZ_ENABLED / project postiz_enabled)"
        )
        assert result.error_code.value == "not_configured"
        no_http.assert_not_called()


class TestAuthHeader:
    def test_authorization_is_the_raw_key_no_bearer(self):
        client = PostizClient("https://postiz.example.com", "raw-key-abc")
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({"connected": True}),
        ) as request_mock:
            assert client.ping() is True
        args, kwargs = request_mock.call_args
        assert args[0] == "GET"
        assert args[1] == "https://postiz.example.com/api/public/v1/is-connected"
        assert kwargs["headers"]["Authorization"] == "raw-key-abc"
        assert "Bearer" not in kwargs["headers"]["Authorization"]
        assert kwargs["timeout"]  # timeouts always set

    def test_base_url_with_api_prefix_is_not_doubled(self):
        client = PostizClient("https://p.example.com/api/public/v1", "k")
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({"connected": True}),
        ) as request_mock:
            client.ping()
        assert request_mock.call_args[0][1] == "https://p.example.com/api/public/v1/is-connected"


class TestPayloadShapes:
    @staticmethod
    def _capture_post(provider, request):
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({"id": "pz-9"}),
        ) as request_mock:
            result = provider.publish(request)
        assert result.success is True
        assert result.post_id == "pz-9"
        assert result.draft_id == "pz-9"
        assert result.provider == "postiz"
        args, kwargs = request_mock.call_args
        assert args[0] == "POST"
        assert args[1].endswith("/api/public/v1/posts")
        return kwargs["json"]

    def test_reddit_payload_shape(self):
        provider = _provider()
        payload = self._capture_post(
            provider,
            PublishRequest(
                content="reddit body",
                platform="reddit",
                scheduled_at=datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc),
            ),
        )
        assert payload["type"] == "schedule"
        assert payload["date"] == "2026-03-01T10:00:00+00:00"
        assert payload["shortLink"] is False
        assert payload["tags"] == []
        assert len(payload["posts"]) == 1
        post = payload["posts"][0]
        assert post["integration"] == {"id": "int-reddit"}
        assert post["value"] == [{"content": "reddit body", "image": []}]
        assert post["settings"]["__type"] == "reddit"
        assert post["settings"]["subreddit"][0]["value"]["subreddit"] == "drapertest"

    def test_x_payload_shape(self):
        provider = _provider()
        payload = self._capture_post(provider, PublishRequest(content="x body", platform="x"))
        assert payload["type"] == "draft"
        assert "date" not in payload
        assert payload["posts"][0]["integration"] == {"id": "int-x"}
        assert payload["posts"][0]["settings"] == {
            "__type": "x",
            "who_can_reply_post": "everyone",
        }

    def test_telegram_payload_shape(self):
        provider = _provider()
        payload = self._capture_post(
            provider, PublishRequest(content="tg body", platform="telegram")
        )
        assert payload["posts"][0]["settings"] == {"__type": "telegram"}

    def test_follow_up_items_become_extra_value_items(self):
        provider = _provider()
        payload = self._capture_post(
            provider,
            PublishRequest(
                content="main post",
                platform="telegram",
                follow_up_items=["follow-up one", "follow-up two"],
            ),
        )
        values = payload["posts"][0]["value"]
        assert [item["content"] for item in values] == [
            "main post",
            "follow-up one",
            "follow-up two",
        ]

    def test_type_now_only_on_explicit_request(self):
        provider = _provider()
        payload = self._capture_post(
            provider,
            PublishRequest(content="now", platform="x", auto_publish=True, as_draft=False),
        )
        assert payload["type"] == "now"

    def test_unmapped_platform_fails_without_http(self, no_http):
        provider = _provider()
        result = provider.publish(PublishRequest(content="hi", platform="tiktok"))
        assert result.success is False
        assert "No Postiz channel mapping" in result.error
        assert result.error_code.value == "invalid_account"
        no_http.assert_not_called()

    def test_missing_required_settings_fail_before_http(self, no_http):
        provider = _provider(
            channels={
                "reddit": {
                    "integration_id": "int-reddit",
                    "identifier": "reddit",
                    "enabled": True,
                    "settings": {},  # subreddit missing
                }
            }
        )
        result = provider.publish(PublishRequest(content="hi", platform="reddit"))
        assert result.success is False
        assert "missing required settings" in result.error
        assert "subreddit" in result.error
        assert result.error_code.value == "invalid_settings"
        no_http.assert_not_called()


class TestThirdPartyReplyRefusal:
    def test_reply_to_url_refused_without_http(self, no_http):
        provider = _provider()
        result = provider.publish(
            PublishRequest(
                content="a reply",
                platform="x",
                content_type="reply",
                reply_to_url="https://x.com/someone/status/123",
            )
        )
        assert result.success is False
        assert result.error_code.value == "unsupported"
        assert "cannot reply to third-party posts" in result.error
        no_http.assert_not_called()

    def test_reply_to_post_id_refused_without_http(self, no_http):
        provider = _provider()
        result = provider.publish(
            PublishRequest(
                content="a reply",
                platform="reddit",
                content_type="reply",
                reply_to_post_id="999",
            )
        )
        assert result.success is False
        assert result.error_code.value == "unsupported"
        no_http.assert_not_called()


class TestClientRetries:
    def test_retries_5xx_then_succeeds(self, monkeypatch):
        monkeypatch.setattr("integrations.postiz_provider.time.sleep", lambda _s: None)
        client = PostizClient("https://p.example.com", "k")
        responses = [
            _fake_response({}, status=500),
            _fake_response({}, status=502),
            _fake_response({"connected": True}),
        ]
        with patch(
            "integrations.postiz_provider.requests.request", side_effect=responses
        ) as request_mock:
            assert client.ping() is True
        assert request_mock.call_count == 3

    def test_retries_429_and_raises_when_exhausted(self, monkeypatch):
        monkeypatch.setattr("integrations.postiz_provider.time.sleep", lambda _s: None)
        client = PostizClient("https://p.example.com", "k", max_retries=1)
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=[_fake_response({}, status=429), _fake_response({}, status=429)],
        ):
            with pytest.raises(Exception) as exc_info:
                client.ping()
        assert "429" in str(exc_info.value)

    def test_client_errors_are_not_retried(self, monkeypatch):
        monkeypatch.setattr("integrations.postiz_provider.time.sleep", lambda _s: None)
        client = PostizClient("https://p.example.com", "k")
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({"message": "nope"}, status=404),
        ) as request_mock:
            with pytest.raises(Exception) as exc_info:
                client.ping()
        assert request_mock.call_count == 1
        assert "404" in str(exc_info.value)

    def test_api_key_never_appears_in_errors(self):
        client = PostizClient("https://p.example.com", "super-secret-key", max_retries=0)
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({"message": "denied"}, status=403),
        ):
            with pytest.raises(Exception) as exc_info:
                client.ping()
        assert "super-secret-key" not in str(exc_info.value)


class TestDeleteAndAnalytics:
    def test_delete_404_counts_as_success(self):
        client = PostizClient("https://p.example.com", "k")
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({}, status=404),
        ):
            assert client.delete_post("pz-gone") is True

    def test_delete_error_raises(self):
        client = PostizClient("https://p.example.com", "k", max_retries=0)
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response({}, status=500),
        ):
            with pytest.raises(Exception):
                client.delete_post("pz-x")

    def test_analytics_label_mapping(self):
        series = [
            {"label": "Likes", "data": [{"total": 3, "date": "d1"}, {"total": 2, "date": "d2"}]},
            {"label": "Comments", "data": [{"total": 1, "date": "d1"}]},
            {"label": "Impressions", "data": [{"total": 100, "date": "d1"}]},
            {"label": "Shares", "data": [{"total": 4, "date": "d1"}]},
        ]
        metrics = normalize_post_metrics(series)
        assert metrics == {
            "likes": 5,
            "comments": 1,
            "impressions": 100,
            "shares": 4,
        }

    def test_views_fall_back_when_no_impressions(self):
        provider = _provider()
        with patch(
            "integrations.postiz_provider.requests.request",
            return_value=_fake_response(
                [{"label": "Views", "data": [{"total": 42, "date": "d1"}]}]
            ),
        ):
            metrics = provider.fetch_post_metrics("pz-1")
        assert metrics["views"] == 42

    def test_extract_post_ids_shapes(self):
        assert extract_post_ids({"id": "a"}) == ["a"]
        assert extract_post_ids({"posts": [{"id": "b"}, {"id": "c"}]}) == ["b", "c"]
        assert extract_post_ids({}) == []
        assert extract_post_ids("nope") == []


class TestHelpers:
    def test_validate_provider_settings_required_map(self):
        assert validate_provider_settings("youtube", {"title": "t", "type": "video"}) == []
        missing = validate_provider_settings("youtube", {"title": "t"})
        assert missing == ["type"]
        assert validate_provider_settings("telegram", {}) == []
        assert "board" in validate_provider_settings("pinterest", {})
        assert "channel" in validate_provider_settings("discord", {})

    def test_validate_provider_settings_reddit_shape(self):
        bad = validate_provider_settings("reddit", {"subreddit": [{"value": {"subreddit": ""}}]})
        assert bad
        no_title = validate_provider_settings(
            "reddit", {"subreddit": [{"value": {"subreddit": "x"}}]}
        )
        assert no_title == ["subreddit[0].value.title"]
        good = validate_provider_settings(
            "reddit",
            {"subreddit": [{"value": {"subreddit": "x", "title": "t", "type": "self"}}]},
        )
        assert good == []
