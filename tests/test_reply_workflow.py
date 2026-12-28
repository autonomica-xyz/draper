"""Reply workflow: create / list / schedule + interop with existing review actions.

Also covers:
* the additive reply_targets migration (existing rows untouched),
* reply_targets CRUD through the store,
* MCP tools create_reply_draft / add_reply / list_replies / schedule_reply,
* approve_content / decline_content / request_fix working on replies.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from data.review_models import ReviewAction
from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from services.project_context import ProjectContextService
from services.project_service import ProjectService
from services.publishing_service import ProjectPublishingService
from services.reply_service import ReplyService
from services.review_workflow_service import ReviewWorkflowService


@pytest.fixture
def env_clean(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("DRAPER_DASHBOARD_TOKEN", raising=False)
    monkeypatch.setenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", "1")


@pytest.fixture
def store(project_data_dir):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    project = pm.create_project("Reply Flow Test", platforms=["twitter"])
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


@pytest.fixture
def stack(store, pm):
    fm = FeedbackManager(data_dir=str(store.data_dir))
    ctx = ProjectContextService(pm)
    pub = ProjectPublishingService(pm, data_dir=str(store.data_dir), project_context=ctx)
    rw = ReviewWorkflowService(fm, ctx, pub)
    service = ReplyService(fm, review_workflow=rw, project_manager=pm, store=store)
    return fm, rw, service


def _fake_typefully_ok(monkeypatch, draft_id="draft-1"):
    from unittest.mock import MagicMock

    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"id": draft_id}
    response.raise_for_status.return_value = None
    monkeypatch.setattr("integrations.typefully_provider.requests.post", lambda *a, **k: response)


class TestCreateAndList:
    def test_create_reply_stores_reply_fields(self, store, pm, project, stack):
        fm, _, service = stack
        result = service.create_reply(
            project.project_id,
            "strong take, agreed",
            "https://x.com/exampledev/status/1",
            reply_to_post_id="1",
            reply_target_author="@exampledev",
        )
        assert result["success"] is True
        record = fm._load_review_record(result["review_id"])
        post_data = record["post_data"]
        assert post_data["content_type"] == "reply"
        assert post_data["reply_to_url"] == "https://x.com/exampledev/status/1"
        assert post_data["reply_to_post_id"] == "1"
        assert post_data["reply_target_author"] == "exampledev"
        assert record["status"] == "pending_review"

    def test_create_reply_requires_target_url(self, project, stack):
        _, _, service = stack
        result = service.create_reply(project.project_id, "hi", "  ")
        assert result["success"] is False
        assert "reply_to_url" in result["error"]

    def test_create_reply_blocks_violations_without_storing(self, stack, project, store):
        _, _, service = stack
        before = len(store.list_review_records(project_id=project.project_id))
        result = service.create_reply(
            project.project_id,
            "spam https://spam.example now",
            "https://x.com/a/status/1",
        )
        assert result["success"] is False
        assert any(v["code"] == "link_not_allowed" for v in result["violations"])
        assert len(store.list_review_records(project_id=project.project_id)) == before

    def test_list_replies_filters_and_excludes_other_projects(self, store, pm, project, stack):
        other = pm.create_project("Other", platforms=["twitter"])
        _, _, service = stack
        service.create_reply(project.project_id, "mine", "https://x.com/a/1")
        service.create_reply(other.project_id, "theirs", "https://x.com/b/2")

        listed = service.list_replies(project.project_id)
        assert listed["count"] == 1
        assert "mine" in listed["items"][0]["content"]

    def test_cross_project_isolation_of_reply_listing(self, store, pm, project, stack):
        secret_project = pm.create_project("Secret", platforms=["twitter"])
        _, _, service = stack
        service.create_reply(secret_project.project_id, "private note", "https://x.com/s/1")
        assert service.list_replies(project.project_id)["count"] == 0


class TestSchedule:
    def test_schedule_reply_publishes_with_reply_setting(
        self, monkeypatch, store, pm, project, stack
    ):
        fm, rw, service = stack
        created = service.create_reply(
            project.project_id, "go", "https://x.com/a/status/5", reply_target_author="a"
        )
        _fake_typefully_ok(monkeypatch, draft_id="draft-55")
        result = service.schedule_reply(
            created["review_id"], scheduled_date="2026-10-16T16:22:00+00:00"
        )
        assert result["success"] is True
        assert result["status"] == "scheduled"
        assert result["draft_id"] == "draft-55"
        record = fm._load_review_record(created["review_id"])
        assert record["scheduled_at"].startswith("2026-10-16T16:22")

    def test_schedule_reply_enforces_daily_cap(self, monkeypatch, pm, store, project, stack):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"daily_cap": 1}
        pm.save_project_settings(project.project_id, settings)

        _, _, service = stack
        first = service.create_reply(
            project.project_id, "first", "https://x.com/a/1", reply_target_author="a"
        )
        second = service.create_reply(
            project.project_id, "second", "https://x.com/b/2", reply_target_author="b"
        )
        _fake_typefully_ok(monkeypatch)
        assert service.schedule_reply(first["review_id"]).get("success") is True
        blocked = service.schedule_reply(second["review_id"])
        assert blocked["success"] is False
        assert any(v["code"] == "daily_cap_exceeded" for v in blocked.get("violations", []))

    def test_schedule_reply_suggests_compliant_time_on_spacing_violation(
        self, monkeypatch, pm, store, project, stack
    ):
        _, _, service = stack
        early = service.create_reply(
            project.project_id, "early", "https://x.com/a/1", reply_target_author="a"
        )
        late = service.create_reply(
            project.project_id, "late", "https://x.com/b/2", reply_target_author="b"
        )
        _fake_typefully_ok(monkeypatch)
        now = datetime(2026, 10, 16, 9, 0, tzinfo=timezone.utc)
        assert service.schedule_reply(early["review_id"], now=now).get("success") is True
        # Explicit time inside the spacing window is blocked with a suggestion.
        blocked = service.schedule_reply(
            late["review_id"],
            scheduled_date=(now + timedelta(minutes=2)).isoformat(),
            now=now,
        )
        assert blocked["success"] is False
        assert any(v["code"] == "min_spacing_violation" for v in blocked.get("violations", []))
        assert "suggested_time" in blocked

        # Omitting the time lets the service compute a compliant slot instead.
        auto = service.create_reply(
            project.project_id, "auto slot", "https://x.com/c/3", reply_target_author="c"
        )
        result = service.schedule_reply(auto["review_id"], now=now)
        assert result["success"] is True
        scheduled = datetime.fromisoformat(result["scheduled_at"])
        earliest = now + timedelta(minutes=20)
        assert scheduled >= earliest

    def test_schedule_reply_rejects_non_reply(self, stack, project):
        fm, _, service = stack
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "post",
                "content": "root post",
            },
            "TEST",
        )
        result = service.schedule_reply(record["review_id"])
        assert result["success"] is False
        assert "not a reply" in result["error"]


class TestExistingWorkflowActionsOnReplies:
    def test_approve_and_decline_work_for_replies(self, stack, project):
        fm, rw, service = stack
        approved = service.create_reply(project.project_id, "approve me", "https://x.com/a/1")
        rw.transition(approved["review_id"], ReviewAction.APPROVE, feedback="good")
        assert fm._load_review_record(approved["review_id"])["status"] == "approved"

        declined = service.create_reply(project.project_id, "decline me", "https://x.com/a/2")
        rw.transition(
            declined["review_id"],
            ReviewAction.DECLINE,
            feedback="too generic",
            explicit_tags="too_generic",
        )
        record = fm._load_review_record(declined["review_id"])
        assert record["status"] == "declined"
        assert record["feedback_history"][-1]["learning_tags"]

    def test_needs_work_then_pending_review(self, stack, project):
        fm, rw, service = stack
        created = service.create_reply(project.project_id, "needs work", "https://x.com/a/3")
        rw.transition(
            created["review_id"],
            ReviewAction.NEEDS_WORK,
            feedback="sharpen the hook",
        )
        assert fm._load_review_record(created["review_id"])["status"] == "needs_work"
        # worker-side completion path resets to pending_review
        rw.complete_auto_fix(
            created["review_id"], fix={"content": "sharpened", "explanation": "tighter"}
        )
        assert fm._load_review_record(created["review_id"])["status"] == "pending_review"


class TestReplyTargetsStore:
    def test_reply_targets_crud_roundtrip(self, store, project):
        store.save_reply_target_record(
            {
                "project_id": project.project_id,
                "source": "import:targets.json",
                "target_url": "https://x.com/a/status/1",
                "author_handle": "a",
                "status": "new",
                "score": 65.0,
            }
        )
        found = store.find_reply_target_by_url(project.project_id, "https://x.com/a/status/1")
        assert found is not None
        assert found["target_id"].startswith("rt_")
        listed = store.list_reply_target_records(project_id=project.project_id)
        assert len(listed) == 1
        assert listed[0]["author_handle"] == "a"

        assert store.delete_reply_target_record(found["target_id"]) is True
        assert (
            store.find_reply_target_by_url(project.project_id, "https://x.com/a/status/1") is None
        )

    def test_migration_is_additive_on_existing_database(self, project_data_dir):
        # Create a database WITHOUT the reply_targets table, seed a review,
        # then reopen with migrations -- existing rows must survive.
        import sqlite3

        db_path = Path(project_data_dir) / "marketing_pipeline.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE reviews (
                review_id TEXT PRIMARY KEY,
                project_id TEXT,
                status TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'CLI',
                post_data_json TEXT NOT NULL DEFAULT '{}',
                feedback TEXT,
                feedback_history_json TEXT,
                scheduling_error TEXT,
                record_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO reviews(review_id, project_id, status, channel, post_data_json,
                                record_json, created_at, updated_at)
            VALUES ('legacy-1', 'p', 'pending_review', 'CLI', '{}',
                    '{"review_id": "legacy-1", "status": "pending_review"}',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()

        store = SQLiteStore(data_dir=str(project_data_dir))
        assert store.get_review_record("legacy-1") is not None
        # New table created by the additive migration
        store.save_reply_target_record(
            {
                "project_id": "p",
                "target_url": "https://x.com/x/1",
            }
        )
        assert store.list_reply_target_records(project_id="p")
        # legacy record untouched
        assert store.get_review_record("legacy-1")["status"] == "pending_review"


class TestMCPReplyTools:
    @pytest.fixture
    def mcp_state(self, env_clean, tmp_path, monkeypatch, store, pm, project, stack):
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        import mcp_server.server as mcp_module

        fm, rw, _service = stack
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "PROJECT_MANAGER", pm)
        monkeypatch.setattr(mcp_module, "FEEDBACK_MANAGER", fm)
        monkeypatch.setattr(mcp_module, "REVIEW_WORKFLOW", rw)
        service = ReplyService(fm, review_workflow=rw, project_manager=pm, store=store)
        return mcp_module, service

    def test_create_reply_draft_and_alias(self, mcp_state, project):
        mcp_module, service = mcp_state
        with patch.object(mcp_module, "REPLY_SERVICE", service):
            result = mcp_module.create_reply_draft(
                project_id=project.project_id,
                reply_to_url="https://x.com/mcp/1",
                content="mcp reply",
                reply_target_author="mcp",
            )
            assert result["success"] is True
            aliased = mcp_module.add_reply(
                project_id=project.project_id,
                reply_to_url="https://x.com/mcp/2",
                content="aliased reply",
            )
            assert aliased["success"] is True

    def test_create_reply_draft_returns_violations(self, mcp_state, project):
        mcp_module, service = mcp_state
        with patch.object(mcp_module, "REPLY_SERVICE", service):
            result = mcp_module.create_reply_draft(
                project_id=project.project_id,
                reply_to_url="https://x.com/mcp/3",
                content="click https://spam.example",
            )
        assert result["success"] is False
        assert any(v["code"] == "link_not_allowed" for v in result["violations"])

    def test_list_replies_tool(self, mcp_state, project):
        mcp_module, service = mcp_state
        with patch.object(mcp_module, "REPLY_SERVICE", service):
            service.create_reply(project.project_id, "listed", "https://x.com/mcp/4")
            result = mcp_module.list_replies(project_id=project.project_id)
        assert result["count"] == 1

    def test_schedule_reply_tool_with_mocked_provider(self, mcp_state, monkeypatch, project):
        mcp_module, service = mcp_state
        _fake_typefully_ok(monkeypatch, draft_id="draft-mcp")
        with patch.object(mcp_module, "REPLY_SERVICE", service):
            created = mcp_module.create_reply_draft(
                project_id=project.project_id,
                reply_to_url="https://x.com/mcp/5",
                content="schedule me",
                reply_target_author="mcp",
            )
            result = mcp_module.schedule_reply(created["review_id"])
        assert result["success"] is True
        assert result["draft_id"] == "draft-mcp"

    def test_decline_content_tool_works_on_replies(self, mcp_state, project):
        mcp_module, service = mcp_state
        created = service.create_reply(project.project_id, "to be declined", "https://x.com/mcp/7")
        result = mcp_module.decline_content(
            created["review_id"], feedback="off brand", tags=["tone_off"]
        )
        assert result["success"] is True
        record = mcp_module.FEEDBACK_MANAGER._load_review_record(created["review_id"])
        assert record["status"] == "declined"
        tags = record["feedback_history"][-1]["learning_tags"]
        assert "tone_off" in tags
        assert "kind=reply" in tags

    def test_get_approval_digest_tool_scoped_to_project(self, mcp_state, project):
        mcp_module, service = mcp_state
        from services.approval_digest import ApprovalDigestService

        digest_service = ApprovalDigestService(
            project_manager=mcp_module.PROJECT_MANAGER, store=mcp_module.STORE
        )
        with patch.object(mcp_module, "DIGEST_SERVICE", digest_service):
            service.create_reply(project.project_id, "pending", "https://x.com/mcp/6")
            digest = mcp_module.get_approval_digest(project_id=project.project_id)
        assert digest["totals"]["replies"] == 1
        assert digest["projects"][0]["project_id"] == project.project_id


class TestCLI:
    def test_cli_replies_create_and_list(self, env_clean, tmp_path, store, pm, project):
        from cli import cmd_replies

        pm.set_current_project(project.project_id)
        args = argparse.Namespace(
            replies_command="create",
            reply_to_url="https://x.com/cli/1",
            content="cli reply",
            author="cliuser",
            project=None,
            data_dir=str(store.data_dir),
        )
        rc = cmd_replies(args)
        assert rc == 0

        args = argparse.Namespace(
            replies_command="list",
            status=None,
            limit=5,
            project=None,
            data_dir=str(store.data_dir),
        )
        rc = cmd_replies(args)
        assert rc == 0
