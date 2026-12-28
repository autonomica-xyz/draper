"""Approval digest: build, format, optional webhook, dashboard endpoint, CLI."""

from __future__ import annotations

import argparse
from unittest.mock import MagicMock, patch

import pytest

from data.sqlite_store import SQLiteStore
from services.approval_digest import ApprovalDigestService
from services.project_service import ProjectService


@pytest.fixture
def env_clean(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("DRAPER_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("DRAPER_DIGEST_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", "1")


@pytest.fixture
def store(project_data_dir, env_clean):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def projects(pm):
    a = pm.create_project("Alpha", platforms=["twitter"])
    b = pm.create_project("Beta", platforms=["twitter"])
    return a, b


def _seed_reply(store, project_id, *, status="pending_review", author="someone"):
    store.save_review_record(
        {
            "review_id": f"reply-{project_id}-{author}",
            "project_id": project_id,
            "status": status,
            "post_data": {
                "project_id": project_id,
                "platform": "twitter",
                "content_type": "reply",
                "content": f"reply text for {author}",
                "reply_to_url": f"https://x.com/{author}/status/1",
                "reply_target_author": author,
            },
            "created_at": "2026-10-16T08:00:00+00:00",
        }
    )


def _seed_post(store, project_id, *, status="pending_review", review_id=None):
    store.save_review_record(
        {
            "review_id": review_id or f"post-{project_id}",
            "project_id": project_id,
            "status": status,
            "post_data": {
                "project_id": project_id,
                "platform": "linkedin",
                "content_type": "post",
                "content": "regular post text",
            },
            "created_at": "2026-10-16T07:00:00+00:00",
        }
    )


@pytest.fixture
def service(store, pm):
    return ApprovalDigestService(project_manager=pm, store=store)


class TestBuild:
    def test_digest_splits_replies_and_posts_per_project(self, service, store, projects):
        a, b = projects
        _seed_reply(store, a.project_id, author="alice")
        _seed_post(store, a.project_id)
        _seed_reply(store, b.project_id, author="bob")

        digest = service.build_digest()
        assert digest["totals"]["replies"] == 2
        assert digest["totals"]["posts"] == 1
        by_id = {p["project_id"]: p for p in digest["projects"]}
        assert by_id[a.project_id]["counts"] == {"replies": 1, "posts": 1}
        assert by_id[b.project_id]["counts"] == {"replies": 1, "posts": 0}
        assert by_id[a.project_id]["name"] == "Alpha"
        item = by_id[a.project_id]["replies"][0]
        assert item["reply_target_author"] == "alice"
        assert item["reply_to_url"] == "https://x.com/alice/status/1"

    def test_digest_includes_needs_work_and_schedule_errors(self, service, store, projects):
        a, _ = projects
        _seed_reply(store, a.project_id, status="needs_work", author="needy")
        store.save_review_record(
            {
                "review_id": "post-err",
                "project_id": a.project_id,
                "status": "approved",
                "scheduling_error": "typefully 500",
                "post_data": {
                    "project_id": a.project_id,
                    "platform": "twitter",
                    "content_type": "post",
                    "content": "stuck post",
                },
                "created_at": "2026-10-16T06:00:00+00:00",
            }
        )
        digest = service.build_digest()
        counts = digest["projects"][0]["counts"]
        assert counts == {"replies": 1, "posts": 1}
        assert digest["projects"][0]["posts"][0]["scheduling_error"] == "typefully 500"

    def test_digest_excludes_done_items(self, service, store, projects):
        a, _ = projects
        _seed_reply(store, a.project_id, status="scheduled", author="done")
        _seed_reply(store, a.project_id, status="declined", author="dead")
        _seed_post(store, a.project_id, status="published")
        digest = service.build_digest()
        assert digest["totals"]["replies"] == 0
        assert digest["totals"]["posts"] == 0

    def test_digest_scoped_to_requested_projects(self, service, store, projects):
        a, b = projects
        _seed_reply(store, a.project_id, author="a-only")
        _seed_reply(store, b.project_id, author="b-only")
        digest = service.build_digest(project_ids=[a.project_id])
        assert digest["totals"]["replies"] == 1
        assert digest["projects"][0]["project_id"] == a.project_id


class TestFormat:
    def test_format_text_mentions_counts_and_targets(self, service, store, projects):
        a, _ = projects
        _seed_reply(store, a.project_id, author="alice")
        _seed_post(store, a.project_id)
        text = service.format_text(service.build_digest())
        assert "1 replies, 1 posts" in text
        assert "Alpha" in text
        assert "@alice" in text
        assert "https://x.com/alice/status/1" in text


class TestWebhook:
    def test_no_posting_by_default(self, service, monkeypatch):
        monkeypatch.delenv("DRAPER_DIGEST_WEBHOOK_URL", raising=False)
        with patch("services.approval_digest.requests.post") as post:
            result = service.post_to_webhook()
        assert result == {"posted": False, "reason": "webhook not configured"}
        post.assert_not_called()

    def test_posts_slack_style_payload_when_configured(self, service, monkeypatch):
        monkeypatch.setenv("DRAPER_DIGEST_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/X")
        with patch("services.approval_digest.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            result = service.post_to_webhook()
        assert result["posted"] is True
        payload = post.call_args.kwargs["json"]
        assert "Draper approval digest" in payload["text"]

    def test_telegram_payload_includes_chat_id(self, service, monkeypatch):
        monkeypatch.setenv(
            "DRAPER_DIGEST_WEBHOOK_URL",
            "https://api.telegram.org/bot123:abc/sendMessage",
        )
        monkeypatch.setenv("DRAPER_DIGEST_TELEGRAM_CHAT_ID", "-100200")
        with patch("services.approval_digest.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            service.post_to_webhook()
        payload = post.call_args.kwargs["json"]
        assert payload["chat_id"] == "-100200"

    def test_http_failure_reported(self, service, monkeypatch):
        monkeypatch.setenv("DRAPER_DIGEST_WEBHOOK_URL", "https://hooks.slack.com/x")
        with patch("services.approval_digest.requests.post") as post:
            post.return_value = MagicMock(status_code=500, text="boom")
            result = service.post_to_webhook()
        assert result["posted"] is False
        assert "boom" in result["error"]


class TestDashboardEndpoint:
    @pytest.fixture
    def client(self, store, env_clean):
        from dashboard.app_container import AppContainer
        from dashboard.app_factory import build_app
        from fastapi.testclient import TestClient

        container = AppContainer(data_dir=str(store.data_dir))
        app = build_app(container)
        return TestClient(app, raise_server_exceptions=False)

    def test_approval_digest_endpoint_returns_json(self, client, store, projects):
        a, _ = projects
        _seed_reply(store, a.project_id, author="alice")
        _seed_post(store, a.project_id)
        response = client.get("/api/approval-digest")
        assert response.status_code == 200
        body = response.json()
        assert body["totals"]["replies"] == 1
        assert body["totals"]["posts"] == 1
        assert body["projects"][0]["name"] == "Alpha"

    def test_approval_digest_endpoint_post_skips_webhook_when_unset(self, client, store, projects):
        a, _ = projects
        _seed_reply(store, a.project_id, author="alice")
        with patch("services.approval_digest.requests.post") as post:
            response = client.get("/api/approval-digest?post=1")
        assert response.status_code == 200
        body = response.json()
        assert body["webhook"]["posted"] is False
        post.assert_not_called()

    def test_replies_endpoints_roundtrip(self, client, store, projects):
        a, _ = projects
        csrf = client.get("/api/csrf-token").json()["csrf_token"]
        response = client.post(
            "/api/replies",
            json={
                "project_id": a.project_id,
                "reply_to_url": "https://x.com/api/1",
                "content": "api created reply",
                "reply_target_author": "api",
            },
            headers={"x-csrf-token": csrf},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        review_id = body["review_id"]

        listing = client.get(f"/api/replies?project_id={a.project_id}").json()
        assert listing["count"] == 1

        bad = client.post(
            "/api/replies",
            json={
                "project_id": a.project_id,
                "reply_to_url": "https://x.com/api/2",
                "content": "click https://spam.example",
            },
            headers={"x-csrf-token": csrf},
        ).json()
        assert bad["success"] is False
        assert any(v["code"] == "link_not_allowed" for v in bad["violations"])
        assert review_id


class TestCLI:
    def test_digest_command_prints_text(self, store, capsys):
        from cli import cmd_digest

        args = argparse.Namespace(
            project=None, json=False, post=False, data_dir=str(store.data_dir)
        )
        rc = cmd_digest(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert "Draper approval digest" in out

    def test_digest_command_post_fails_when_no_webhook(self, store, capsys):
        from cli import cmd_digest

        args = argparse.Namespace(project=None, json=False, post=True, data_dir=str(store.data_dir))
        rc = cmd_digest(args)
        assert rc == 1
        out = capsys.readouterr().out
        assert "webhook not configured" in out
