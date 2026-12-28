"""X API client + reply targeting (feature-flag gating, scoring, storage)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from data.sqlite_store import SQLiteStore
from integrations.x_api import XApiError, XSearchClient, _normalize_tweets
from services.project_service import ProjectService
from services.reply_targeting import (
    ReplyTargetingService,
    env_flag_enabled,
    score_target,
    targeting_enabled,
)


class TestEnvFlag:
    def test_default_off(self, monkeypatch):
        monkeypatch.delenv("DRAPER_X_SEARCH_ENABLED", raising=False)
        assert env_flag_enabled() is False

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_truthy_values(self, monkeypatch, value):
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", value)
        assert env_flag_enabled() is True

    def test_garbage_values_off(self, monkeypatch):
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "maybe")
        assert env_flag_enabled() is False


class TestDoubleGating:
    @pytest.fixture
    def stack(self, project_data_dir):
        store = SQLiteStore(data_dir=str(project_data_dir))
        pm = ProjectService(data_dir=str(store.data_dir))
        project = pm.create_project("X Targeting", platforms=["twitter"])
        return store, pm, project

    def _enable_project(self, pm, project, **extra):
        settings = pm.get_project_settings(project.project_id)
        settings["x_search_enabled"] = True
        settings["x_search_user_id"] = "111"
        settings["x_search_keywords"] = ["changelog", "docs"]
        settings.update(extra)
        pm.save_project_settings(project.project_id, settings)

    def test_both_gates_required(self, stack, monkeypatch):
        store, pm, project = stack
        self._enable_project(pm, project)
        # project on, env off
        monkeypatch.delenv("DRAPER_X_SEARCH_ENABLED", raising=False)
        enabled, reason = targeting_enabled(pm, project.project_id)
        assert enabled is False
        assert "DRAPER_X_SEARCH_ENABLED=off" in reason

        # env on, project off
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        settings = pm.get_project_settings(project.project_id)
        settings["x_search_enabled"] = False
        pm.save_project_settings(project.project_id, settings)
        enabled, reason = targeting_enabled(pm, project.project_id)
        assert enabled is False
        assert "x_search_enabled=off" in reason

        # both on
        settings["x_search_enabled"] = True
        pm.save_project_settings(project.project_id, settings)
        assert targeting_enabled(pm, project.project_id)[0] is True

    def test_disabled_makes_zero_http_calls(self, stack, monkeypatch):
        """Flag off => no client construction, no HTTP, clear message."""
        store, pm, project = stack
        monkeypatch.delenv("DRAPER_X_SEARCH_ENABLED", raising=False)

        client = MagicMock()
        service = ReplyTargetingService(project_manager=pm, store=store, client=client)
        result = service.find_targets(project.project_id)
        assert result["enabled"] is False
        assert "disabled" in result["message"].lower()
        assert result["targets"] == []
        client.get_mentions.assert_not_called()
        client.search_recent.assert_not_called()
        client.get_conversation.assert_not_called()

    def test_env_on_project_off_zero_http_calls(self, stack, monkeypatch):
        store, pm, project = stack
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        client = MagicMock()
        service = ReplyTargetingService(project_manager=pm, store=store, client=client)
        result = service.find_targets(project.project_id)
        assert result["enabled"] is False
        assert result["targets"] == []
        client.get_mentions.assert_not_called()
        client.search_recent.assert_not_called()

    def test_enabled_fetches_mentions_and_search(self, stack, monkeypatch):
        store, pm, project = stack
        self._enable_project(pm, project)
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")

        client = MagicMock()
        client.get_mentions.return_value = [
            {
                "id": "m1",
                "text": "loving the changelog angle",
                "created_at": (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),
                "author_username": "fan",
                "author_followers": 5_000,
                "reply_settings": "everyone",
                "url": "https://x.com/fan/status/m1",
            }
        ]
        client.search_recent.return_value = [
            {
                "id": "s1",
                "text": "random post about something else",
                "created_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                "author_username": "whale",
                "author_followers": 900_000,
                "reply_settings": "following",
                "url": "https://x.com/whale/status/s1",
            }
        ]
        service = ReplyTargetingService(project_manager=pm, store=store, client=client)
        result = service.find_targets(project.project_id)
        assert result["enabled"] is True
        client.get_mentions.assert_called_once()
        assert client.search_recent.call_args[0][0] == "changelog OR docs"

        # mention + fresh + followers + keyword + open thread beats the stale whale
        scores = {t["target_post_id"]: t["score"] for t in result["targets"]}
        assert scores["m1"] > scores["s1"]
        assert scores["m1"] == 30 + 25 + 20 + 15 + 10

        # persisted as reply targets
        stored = store.list_reply_target_records(project_id=project.project_id)
        assert len(stored) == 2

    def test_own_posts_never_targeted(self, stack, monkeypatch):
        store, pm, project = stack
        self._enable_project(pm, project)
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        settings = pm.get_project_settings(project.project_id)
        settings["platforms"]["twitter"]["account_handle"] = "@me"
        pm.save_project_settings(project.project_id, settings)

        client = MagicMock()
        client.get_mentions.return_value = []
        client.search_recent.return_value = [
            {
                "id": "own",
                "text": "our own post",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "author_username": "me",
                "author_followers": 1_000,
                "reply_settings": "everyone",
                "url": "https://x.com/me/status/own",
            }
        ]
        service = ReplyTargetingService(project_manager=pm, store=store, client=client)
        result = service.find_targets(project.project_id)
        assert result["targets"] == []

    def test_enabled_without_token_returns_error(self, stack, monkeypatch):
        store, pm, project = stack
        self._enable_project(pm, project)
        monkeypatch.setenv("DRAPER_X_SEARCH_ENABLED", "1")
        monkeypatch.delenv("X_API_BEARER_TOKEN", raising=False)
        service = ReplyTargetingService(project_manager=pm, store=store)
        with pytest.raises(ValueError, match="X_API_BEARER_TOKEN"):
            service.find_targets(project.project_id)


class TestScoring:
    def _tweet(self, **overrides):
        base = {
            "id": "1",
            "text": "generic text",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "author_username": "a",
            "author_followers": 50_000,
            "reply_settings": "everyone",
        }
        base.update(overrides)
        return base

    def test_mention_scores_first(self):
        mention_score, _ = score_target(self._tweet(), is_mention=True)
        plain_score, _ = score_target(self._tweet(), is_mention=False)
        assert mention_score - plain_score == 30

    def test_freshness_under_two_hours(self):
        fresh = score_target(self._tweet())[0]
        stale = score_target(
            self._tweet(created_at=(datetime.now(timezone.utc) - timedelta(hours=3)).isoformat())
        )[0]
        assert fresh - stale == 25

    def test_follower_band_1k_200k(self):
        in_band = score_target(self._tweet(author_followers=1_500))[0]
        too_big = score_target(self._tweet(author_followers=500_000))[0]
        too_small = score_target(self._tweet(author_followers=100))[0]
        assert in_band - too_big == 20
        assert in_band - too_small == 20

    def test_keyword_match(self):
        with_kw = score_target(
            self._tweet(text="all about changelog today"),
            keywords=["changelog"],
        )[0]
        without = score_target(self._tweet(text="no match here"), keywords=["changelog"])[0]
        assert with_kw - without == 15

    def test_open_thread_bonus(self):
        open_thread = score_target(self._tweet(reply_settings="everyone"))[0]
        closed = score_target(self._tweet(reply_settings="following"))[0]
        assert open_thread - closed == 10


class TestXSearchClient:
    def test_bearer_token_from_env_only(self, monkeypatch):
        monkeypatch.setenv("X_API_BEARER_TOKEN", "test-bearer")
        client = XSearchClient()
        assert client.is_configured() is True
        assert client.bearer_token == "test-bearer"

    def test_unconfigured_raises_without_http(self):
        client = XSearchClient(bearer_token="")
        assert client.is_configured() is False
        with pytest.raises(XApiError, match="X_API_BEARER_TOKEN"):
            client.search_recent("query")

    def test_search_recent_request_shape(self, monkeypatch):
        monkeypatch.setenv("X_API_BEARER_TOKEN", "test-bearer")
        session = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "data": [
                {
                    "id": "123",
                    "text": "hello",
                    "created_at": "2026-10-16T08:00:00.000Z",
                    "author_id": "42",
                    "conversation_id": "123",
                    "reply_settings": "everyone",
                    "public_metrics": {"like_count": 3},
                }
            ],
            "includes": {
                "users": [
                    {
                        "id": "42",
                        "username": "someone",
                        "name": "Some One",
                        "public_metrics": {"followers_count": 2_500},
                    }
                ]
            },
        }
        session.get.return_value = response
        client = XSearchClient(session=session)
        tweets = client.search_recent("changelog OR docs", max_results=25)

        assert session.get.call_args[0][0] == "https://api.x.com/2/tweets/search/recent"
        params = session.get.call_args.kwargs["params"]
        assert params["query"] == "changelog OR docs"
        assert "author_id" in params["expansions"]
        assert "public_metrics" in params["user.fields"]
        assert "reply_settings" in params["tweet.fields"]

        assert tweets[0]["author_username"] == "someone"
        assert tweets[0]["author_followers"] == 2500
        assert tweets[0]["url"] == "https://x.com/someone/status/123"
        assert tweets[0]["reply_settings"] == "everyone"

    def test_mentions_path(self, monkeypatch):
        monkeypatch.setenv("X_API_BEARER_TOKEN", "test-bearer")
        session = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {"data": []}
        session.get.return_value = response
        client = XSearchClient(session=session)
        client.get_mentions("111")
        assert session.get.call_args[0][0] == "https://api.x.com/2/users/111/mentions"

    def test_conversation_query(self, monkeypatch):
        monkeypatch.setenv("X_API_BEARER_TOKEN", "test-bearer")
        session = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {"data": []}
        session.get.return_value = response
        client = XSearchClient(session=session)
        client.get_conversation("999")
        assert session.get.call_args.kwargs["params"]["query"] == "conversation_id:999"

    def test_http_error_raises_xapierror(self, monkeypatch):
        monkeypatch.setenv("X_API_BEARER_TOKEN", "test-bearer")
        session = MagicMock()
        response = MagicMock(status_code=429, text="rate limited")
        session.get.return_value = response
        client = XSearchClient(session=session)
        with pytest.raises(XApiError, match="429"):
            client.search_recent("q")


class TestNormalize:
    def test_empty_payload(self):
        assert _normalize_tweets({}) == []
        assert _normalize_tweets({"data": None}) == []
