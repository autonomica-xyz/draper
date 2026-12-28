"""Scheduled-review reconciler ('unstick') tests: dry-run default, Typefully truth."""

from __future__ import annotations

import argparse
from unittest.mock import MagicMock, patch

import pytest

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from services.scheduled_reconciler import ScheduledReviewReconciler
from services.project_service import ProjectService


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
def store(project_data_dir, env_clean):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    return pm.create_project("Unstick Test", platforms=["twitter"])


@pytest.fixture
def fm(store):
    return FeedbackManager(data_dir=str(store.data_dir))


def _stuck_review(store, project_id, *, review_id, draft_id=None, content="stuck item"):
    record = {
        "review_id": review_id,
        "project_id": project_id,
        "status": "scheduled",
        "post_data": {
            "project_id": project_id,
            "platform": "twitter",
            "content_type": "reply" if draft_id else "post",
            "content": content,
            "reply_to_url": "https://x.com/a/1" if draft_id else "",
        },
        "scheduled_at": "2026-09-01T09:00:00+00:00",
    }
    if draft_id:
        record["draft_id"] = draft_id
    store.save_review_record(record)
    return record


class _FakeProvider:
    def __init__(self, drafts, configured=True):
        self.drafts = drafts
        self._configured = configured
        self.calls = []

    def is_configured(self):
        return self._configured

    def get_accounts(self):
        account = MagicMock()
        account.account_id = "typefully_100001_twitter"
        return [account]

    def get_draft(self, set_id, draft_id):
        self.calls.append((set_id, draft_id))
        return self.drafts.get(draft_id)


@pytest.fixture
def reconciler(store, pm, fm):
    return ScheduledReviewReconciler(feedback_manager=fm, project_manager=pm, store=store)


class TestDryRunByDefault:
    def test_dry_run_is_default_and_mutates_nothing(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-1", draft_id=None)
        result = reconciler.reconcile(project.project_id)
        assert result["dry_run"] is True
        assert result["checked"] == 1
        assert result["applied"] == 0
        assert store.get_review_record("stuck-1")["status"] == "scheduled"

    def test_no_draft_id_plans_reset(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-2", draft_id=None)
        result = reconciler.reconcile(project.project_id, dry_run=True)
        action = result["actions"][0]
        assert action["action"] == "reset_to_pending_review"
        assert "never reached a provider" in action["reason"]

    def test_draft_missing_plans_reset(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-3", draft_id="gone")
        provider = _FakeProvider({}, configured=True)
        reconciler._provider = provider
        result = reconciler.reconcile(project.project_id, dry_run=True)
        assert result["actions"][0]["action"] == "reset_to_pending_review"

    def test_draft_published_plans_mark_published(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-4", draft_id="ok")
        provider = _FakeProvider({"ok": {"id": "ok", "status": "published"}})
        reconciler._provider = provider
        result = reconciler.reconcile(project.project_id, dry_run=True)
        assert result["actions"][0]["action"] == "mark_published"

    def test_draft_scheduled_leaves_alone(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-5", draft_id="sched")
        provider = _FakeProvider({"sched": {"id": "sched", "status": "scheduled"}})
        reconciler._provider = provider
        result = reconciler.reconcile(project.project_id, dry_run=True)
        assert result["actions"][0]["action"] == "leave_scheduled"

    def test_provider_unavailable_is_left_alone(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-6", draft_id="x")
        reconciler._provider = _FakeProvider({}, configured=False)
        result = reconciler.reconcile(project.project_id, dry_run=False)
        assert result["actions"][0]["action"] == "leave_scheduled"
        assert store.get_review_record("stuck-6")["status"] == "scheduled"


class TestApply:
    def test_apply_resets_and_marks(self, store, project, reconciler):
        _stuck_review(store, project.project_id, review_id="stuck-7", draft_id=None)
        _stuck_review(store, project.project_id, review_id="stuck-8", draft_id="pub")
        provider = _FakeProvider({"pub": {"id": "pub", "status": "published"}})
        reconciler._provider = provider

        result = reconciler.reconcile(project.project_id, dry_run=False)
        assert result["applied"] == 2

        reset = store.get_review_record("stuck-7")
        assert reset["status"] == "pending_review"
        assert reset["feedback_history"][-1]["from_status"] == "scheduled"
        assert reset["feedback_history"][-1]["to_status"] == "pending_review"
        assert "Reconciler unstick" in reset["feedback_history"][-1]["feedback"]

        published = store.get_review_record("stuck-8")
        assert published["status"] == "published"
        assert published["published_at"]

    def test_apply_unpublished_then_retransitionable(self, store, pm, fm, project, reconciler):
        """After unstick, the item no longer dead-ends with INVALID_TRANSITION."""
        from data.review_models import ReviewAction, VALID_TRANSITIONS
        from services.review_workflow_service import INVALID_TRANSITION, ReviewTransitionError
        from services.project_context import ProjectContextService
        from services.publishing_service import ProjectPublishingService
        from services.review_workflow_service import ReviewWorkflowService

        _stuck_review(store, project.project_id, review_id="stuck-9", draft_id=None)
        # While stuck, APPROVE is invalid from 'scheduled'
        ctx = ProjectContextService(pm)
        pub = ProjectPublishingService(pm, data_dir=str(store.data_dir), project_context=ctx)
        rw = ReviewWorkflowService(fm, ctx, pub)
        with pytest.raises(ReviewTransitionError) as excinfo:
            rw.transition("stuck-9", ReviewAction.APPROVE)
        assert excinfo.value.code == INVALID_TRANSITION

        reconciler.reconcile(project.project_id, dry_run=False)
        # After reset, APPROVE is legal again
        rw.transition("stuck-9", ReviewAction.APPROVE)
        assert store.get_review_record("stuck-9")["status"] == "approved"
        assert (
            ReviewAction.APPROVE
            in VALID_TRANSITIONS[
                __import__(
                    "data.review_models", fromlist=["ReviewStatus"]
                ).ReviewStatus.PENDING_REVIEW
            ]
        )


class TestCLI:
    def test_unstick_cli_dry_run_default(self, store, capsys):
        from cli import cmd_unstick

        args = argparse.Namespace(project=None, apply=False, data_dir=str(store.data_dir))
        rc = cmd_unstick(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert '"dry_run": true' in out

    def test_unstick_cli_apply_flag(self, store, project, capsys):
        from cli import cmd_unstick

        _stuck_review(store, project.project_id, review_id="cli-stuck", draft_id=None)
        args = argparse.Namespace(
            project=project.project_id, apply=True, data_dir=str(store.data_dir)
        )
        rc = cmd_unstick(args)
        assert rc == 0
        assert store.get_review_record("cli-stuck")["status"] == "pending_review"


class TestMCPTool:
    def test_unstick_scheduled_tool_requires_admin(self, store, pm, monkeypatch):
        import mcp_server.server as mcp_module
        from services.access_control import AccessDeniedError, Principal

        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "PROJECT_MANAGER", pm)
        reconciler = ScheduledReviewReconciler(
            feedback_manager=FeedbackManager(data_dir=str(store.data_dir)),
            project_manager=pm,
            store=store,
        )
        with patch.object(mcp_module, "SCHEDULED_RECONCILER", reconciler):
            with patch.object(
                mcp_module,
                "_current_mcp_principal",
                return_value=Principal(token_id="t", label="scoped", is_admin=False),
            ):
                with pytest.raises(AccessDeniedError):
                    mcp_module.unstick_scheduled(dry_run=True)
            with patch.object(
                mcp_module,
                "_current_mcp_principal",
                return_value=Principal(token_id="t", label="admin", is_admin=True),
            ):
                result = mcp_module.unstick_scheduled(dry_run=True)
        assert result["dry_run"] is True
