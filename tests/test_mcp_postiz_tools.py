"""MCP Postiz tools: registration, scoping, and behavior (offline)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="draper-mcp-postiz-"))
os.environ["DRAPER_DATA_DIR"] = str(TEST_DATA_DIR)
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import mcp_server.server as server  # noqa: E402
from services.project_service import ProjectService  # noqa: E402

ENV_KEYS = ("DRAPER_POSTIZ_ENABLED", "POSTIZ_URL", "POSTIZ_API_KEY")

POSTIZ_TOOLS = [
    "postiz_status",
    "postiz_list_channels",
    "postiz_set_channel_mapping",
    "postiz_set_enabled",
    "postiz_schedule",
    "postiz_sync_metrics",
]


@pytest.fixture
def env(pm, monkeypatch):
    """Boot a project-scoped MCP environment (admin stdio principal)."""
    monkeypatch.delenv("DRAPER_PROJECT_ID", raising=False)
    store = getattr(pm, "store")
    monkeypatch.setattr(server, "STORE", store)
    monkeypatch.setattr(server, "PROJECT_MANAGER", pm)
    monkeypatch.setattr(
        server,
        "POSTIZ_SERVICE",
        server.PostizService(pm, store=store, feedback_manager=server.FEEDBACK_MANAGER),
    )
    principal = MagicMock()
    principal.is_admin = True
    principal.project_ids = []
    monkeypatch.setattr(server, "_current_mcp_principal", lambda: principal)
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return pm


@pytest.fixture
def pm():
    return ProjectService(data_dir=str(TEST_DATA_DIR))


@pytest.fixture
def project(pm, monkeypatch):
    # The module-level store persists across tests in this file: reuse the
    # project when a previous test already created it.
    project = pm.get_project_by_name("Postiz MCP") or pm.create_project(
        "Postiz MCP", platforms=["twitter"]
    )
    monkeypatch.setenv("DRAPER_PROJECT_ID", project.project_id)
    settings = pm.get_project_settings(project.project_id)
    settings["postiz_enabled"] = True
    settings["postiz_channels"] = {
        "telegram": {
            "integration_id": "int-tg-1",
            "identifier": "telegram",
            "enabled": True,
        }
    }
    pm.save_project_settings(project.project_id, settings)
    return project


class TestRegistration:
    def test_postiz_tools_registered(self):
        from mcp_server.server import mcp

        tools = mcp._tool_manager._tools
        for name in POSTIZ_TOOLS:
            assert name in tools, f"Tool '{name}' not registered"

    def test_tools_listed_with_schemas(self):
        from mcp_server.server import mcp

        tools = mcp._tool_manager._tools
        for name in POSTIZ_TOOLS:
            tool = tools[name]
            assert tool is not None
            assert getattr(tool, "name", name)  # listed with identity
            assert tool.description  # carries a description/schema


class TestPostizStatus:
    def test_status_flags_and_no_key_leak(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "supersecret-key")
        result = server.postiz_status()
        import json

        dumped = json.dumps(result)
        assert "supersecret-key" not in dumped
        assert result["env_enabled"] is True
        assert result["project_enabled"] is True
        assert result["enabled"] is True
        assert result["url_configured"] is True
        assert result["api_key_configured"] is True
        assert "telegram" in result["channels"]

    def test_status_ping_allowed_when_disabled(self, env, project, monkeypatch):
        # No env flags at all: ping still attempted (read-only), reported
        # as an error because URL/key are missing -- never an exception.
        result = server.postiz_status()
        assert result["enabled"] is False
        assert result["ping"] is None
        assert "not configured" in (result["ping_error"] or "")

    def test_status_off_by_default(self, env, project):
        result = server.postiz_status()
        assert result["env_enabled"] is False
        assert result["project_enabled"] is True
        assert result["enabled"] is False
        assert result["issues"] == []  # not isolated: no issues, just off


class TestSetEnabled:
    def test_toggle_project_flag(self, env, project):
        result = server.postiz_set_enabled(enabled=False)
        assert result["success"] is True
        settings = env.get_project_settings(project.project_id)
        assert settings["postiz_enabled"] is False
        result = server.postiz_set_enabled(enabled=True)
        settings = env.get_project_settings(project.project_id)
        assert settings["postiz_enabled"] is True

    def test_dedicated_instance_flag_set_kept_and_lifted(self, env, project):
        def stored():
            return env.get_project_settings(project.project_id).get("postiz_dedicated_instance")

        server.postiz_set_enabled(enabled=True, dedicated_instance=True)
        assert stored() is True
        result = server.postiz_set_enabled(enabled=True)
        assert result["postiz_dedicated_instance"] is True
        assert stored() is True
        server.postiz_set_enabled(enabled=True, dedicated_instance=False)
        assert stored() is False


class TestSetChannelMapping:
    def test_cross_brand_refusal(self, env, project, pm, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        other = pm.create_project("Other Brand", platforms=["twitter"])
        other_settings = pm.get_project_settings(other.project_id)
        other_settings["postiz_enabled"] = True
        other_settings["postiz_channels"] = {
            "reddit": {"integration_id": "int-tg-1", "identifier": "reddit"}
        }
        pm.save_project_settings(other.project_id, other_settings)
        try:
            result = server.postiz_set_channel_mapping(platform="reddit", integration_id="int-tg-1")
            assert result["success"] is False
            assert "Cross-brand channel reuse" in result["error"]
        finally:
            # Keep the shared module-level store clean for other tests.
            cleanup = pm.get_project_settings(other.project_id)
            cleanup["postiz_channels"] = {}
            cleanup["postiz_enabled"] = False
            pm.save_project_settings(other.project_id, cleanup)

    def test_disabled_postiz_refuses_mapping(self, env, project):
        result = server.postiz_set_channel_mapping(platform="reddit", integration_id="int-x")
        assert result["success"] is False
        assert result["code"] == "not_configured"

    def test_set_mapping_with_reachable_instance(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = [
            {"id": "int-x-9", "name": "X main", "identifier": "x", "disabled": False}
        ]
        response.text = ""
        with patch("integrations.postiz_provider.requests.request", return_value=response):
            result = server.postiz_set_channel_mapping(platform="x", integration_id="int-x-9")
        assert result["success"] is True
        assert result["mapping"]["identifier"] == "x"


class TestPostizSchedule:
    def test_dry_run_returns_payload_without_post(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        result = server.postiz_schedule(
            content="hello telegram",
            platform="telegram",
            scheduled_date="2026-05-01T09:00:00+00:00",
            dry_run=True,
        )
        assert result["success"] is True
        assert result["dry_run"] is True
        payload = result["payload"]
        assert payload["type"] == "schedule"
        assert payload["date"] == "2026-05-01T09:00:00+00:00"
        assert payload["posts"][0]["integration"] == {"id": "int-tg-1"}
        assert payload["posts"][0]["settings"] == {"__type": "telegram"}

    def test_dry_run_blocked_by_disabled_flag(self, env, project):
        result = server.postiz_schedule(content="hello", platform="telegram", dry_run=True)
        assert result["success"] is False
        assert result["code"] == "not_configured"
        assert "Postiz publisher disabled" in result["error"]

    def test_schedule_review_record_via_workflow(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        monkeypatch.setattr(server, "PROJECT_MANAGER", env)
        record = server.FEEDBACK_MANAGER.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "telegram",
                "content_type": "post",
                "content": "approved item",
            },
            "TEST",
        )
        review_id = record["review_id"]
        server.REVIEW_WORKFLOW.transition(review_id, "approve")
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": "pz-mcp-1"}
        response.text = ""
        with patch(
            "integrations.postiz_provider.requests.request", return_value=response
        ) as request_mock:
            result = server.postiz_schedule(review_id=review_id, dry_run=False)
        assert result["success"] is True
        assert result["post_id"] == "pz-mcp-1"
        payload = request_mock.call_args.kwargs["json"]
        assert payload["posts"][0]["value"][0]["content"] == "approved item"
        stored = server.FEEDBACK_MANAGER._load_review_record(review_id)
        assert stored["status"] == "scheduled"
        assert stored["published_via"] == "postiz"

    def test_third_party_reply_refused(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        record = server.FEEDBACK_MANAGER.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "telegram",
                "content_type": "reply",
                "content": "a reply",
                "reply_to_url": "https://t.me/someone/123",
                "reply_to_post_id": "123",
            },
            "TEST",
        )
        server.REVIEW_WORKFLOW.transition(record["review_id"], "approve")
        with patch(
            "integrations.postiz_provider.requests.request",
            side_effect=AssertionError("no HTTP"),
        ):
            result = server.postiz_schedule(review_id=record["review_id"], dry_run=True)
        assert result["success"] is False
        assert result["code"] == "unsupported"
        assert "third-party" in result["error"]

    def test_guardrail_blocks_content(self, env, project, monkeypatch, pm):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"banned_phrases": ["guaranteed"]}
        pm.save_project_settings(project.project_id, settings)
        result = server.postiz_schedule(
            content="guaranteed profits",
            platform="telegram",
            dry_run=True,
        )
        assert result["success"] is False
        assert result["code"] == "guardrail_blocked"
        assert any(v["code"] == "brand_ban_violation" for v in result["violations"])


class TestPostizSyncMetrics:
    def test_sync_metrics_tool_runs(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        record = {
            "review_id": "2026-05-01T00:00:00-pz",
            "project_id": project.project_id,
            "status": "scheduled",
            "published_via": "postiz",
            "draft_id": "pz-1",
            "post_data": {
                "project_id": project.project_id,
                "platform": "telegram",
                "content": "x",
            },
        }
        server.STORE.save_review_record(record)
        fake = MagicMock()
        # Only the target post id resolves; leftovers from other tests in
        # the shared module-level store must not be marked published.
        fake.fetch_post.side_effect = lambda post_id, **kwargs: (
            {"id": "pz-1", "state": "PUBLISHED", "releaseURL": "https://t.me/draper/1"}
            if str(post_id) == "pz-1"
            else None
        )
        fake.fetch_post_metrics.side_effect = lambda post_id, days=14: (
            {"likes": 4, "impressions": 90} if str(post_id) == "pz-1" else {}
        )
        with patch.object(server.PostizService, "provider_for", return_value=fake):
            result = server.postiz_sync_metrics()
        assert result["success"] is True
        assert result["published_marked"] == 1
        stored = server.STORE.get_review_record(record["review_id"])
        assert stored["status"] == "published"
        assert stored["reply_metrics"]["likes"] == 4


class TestListChannels:
    def test_list_channels_without_credentials(self, env, project):
        result = server.postiz_list_channels()
        assert result["enabled"] is False
        assert result["integrations"] == []
        assert "not configured" in (result["error"] or "")
        assert result["mapping"]["telegram"]["integration_id"] == "int-tg-1"

    def test_list_channels_with_reachable_instance(self, env, project, monkeypatch):
        monkeypatch.setenv("DRAPER_POSTIZ_ENABLED", "1")
        monkeypatch.setenv("POSTIZ_URL", "https://shared.example.com")
        monkeypatch.setenv("POSTIZ_API_KEY", "k")
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = [
            {"id": "int-tg-1", "name": "TG", "identifier": "telegram", "disabled": False},
            {"id": "int-bsky", "name": "BSKY", "identifier": "bluesky", "disabled": False},
        ]
        response.text = ""
        with patch("integrations.postiz_provider.requests.request", return_value=response):
            result = server.postiz_list_channels()
        identifiers = {item["identifier"] for item in result["integrations"]}
        assert identifiers == {"telegram", "bluesky"}
        mapped = {item["id"]: item["mapped_platforms"] for item in result["integrations"]}
        assert mapped["int-tg-1"] == ["telegram"]
