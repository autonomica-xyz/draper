"""Reply target + feedback log imports, and reply inclusion in feedback mining."""

from __future__ import annotations

import json

import pytest

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from learning.feedback_miner import FeedbackMiner
from services.project_service import ProjectService
from services.reply_import import import_feedback_log, import_reply_targets


@pytest.fixture
def store(project_data_dir):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    return pm.create_project("Import Test", platforms=["twitter"])


@pytest.fixture
def fm(store):
    return FeedbackManager(data_dir=str(store.data_dir))


class TestImportReplyTargets:
    def test_tuple_list(self, store, project, tmp_path):
        # Two-element [url, suggested_reply] tuples.
        payload = [
            (
                "https://x.com/exampledev/status/1234567890123456789",
                "small tools with sharp docs win. more of this please",
            ),
            ("https://x.com/exampletools/status/1234567890123456790", "offline-first is underrated"),
        ]
        result = import_reply_targets(
            store, project.project_id, payload, source_label="import:targets"
        )
        assert result["imported"] == 2
        assert result["skipped"] == 0
        stored = store.list_reply_target_records(project_id=project.project_id)
        assert len(stored) == 2
        first = store.find_reply_target_by_url(
            project.project_id, "https://x.com/exampledev/status/1234567890123456789"
        )
        assert first["source"] == "import:targets"
        assert first["suggested_reply"] == ("small tools with sharp docs win. more of this please")

    def test_dict_list_and_json_path(self, store, project, tmp_path):
        path = tmp_path / "targets.json"
        path.write_text(
            json.dumps(
                [
                    {"url": "https://x.com/a/1", "reply": "nice", "author": "@a"},
                    {"url": "https://x.com/b/2", "note": "another"},
                ]
            )
        )
        result = import_reply_targets(store, project.project_id, path)
        assert result["imported"] == 2
        stored = {
            t["target_url"]: t
            for t in store.list_reply_target_records(project_id=project.project_id)
        }
        assert stored["https://x.com/a/1"]["author_handle"] == "@a"

    def test_idempotent_on_url(self, store, project):
        payload = [{"url": "https://x.com/a/1", "reply": "once"}]
        first = import_reply_targets(store, project.project_id, payload)
        second = import_reply_targets(store, project.project_id, payload)
        assert first["imported"] == 1
        assert second["imported"] == 0
        assert second["skipped"] == 1

    def test_project_isolation(self, store, pm, project):
        other = pm.create_project("Other", platforms=["twitter"])
        import_reply_targets(store, project.project_id, [{"url": "https://x.com/a/1"}])
        assert store.list_reply_target_records(project_id=other.project_id) == []
        # Same URL can be imported independently into another project.
        result = import_reply_targets(store, other.project_id, [{"url": "https://x.com/a/1"}])
        assert result["imported"] == 1


class TestImportFeedbackLog:
    def _log(self, tmp_path):
        entries = [
            {
                "url": "https://x.com/good/1",
                "author": "@good",
                "draft": "final text",
                "content": "final text",
                "action": "approved",
                "reason": "on brand",
                "timestamp": "2026-10-15T09:00:00+00:00",
            },
            {
                "url": "https://x.com/edited/2",
                "author": "@edited",
                "draft": "weak draft text here",
                "edited_content": "sharper edited text here",
                "action": "edited",
                "reason": "hook too weak",
                "timestamp": "2026-10-15T10:00:00+00:00",
            },
            {
                "url": "https://x.com/killed/3",
                "author": "@killed",
                "draft": "off brand reply",
                "content": "off brand reply",
                "action": "killed",
                "reason": "sounds too generic",
                "timestamp": "2026-10-15T11:00:00+00:00",
            },
        ]
        path = tmp_path / "feedback_log.json"
        path.write_text(json.dumps(entries))
        return path, entries

    def test_entries_become_reply_records_with_history(self, store, fm, project, tmp_path):
        path, _ = self._log(tmp_path)
        result = import_feedback_log(fm, store, project.project_id, path)
        assert result["imported"] == 3
        assert result["skipped"] == 0

        records = store.list_review_records(project_id=project.project_id)
        by_url = {r["post_data"]["reply_to_url"]: r for r in records}
        approved = by_url["https://x.com/good/1"]
        assert approved["status"] == "approved"
        assert approved["post_data"]["content_type"] == "reply"
        assert approved["post_data"]["reply_target_author"] == "good"
        assert approved["feedback_history"][0]["learning_tags"] == ["kind=reply"]
        assert approved["feedback_history"][0]["to_status"] == "approved"

        edited = by_url["https://x.com/edited/2"]
        assert edited["status"] == "approved"
        assert edited["post_data"]["content"] == "sharper edited text here"
        needs, approved_evt = edited["feedback_history"]
        assert needs["to_status"] == "needs_work"
        assert needs["edit_diff"]  # diff stored
        assert "-weak draft text here" in needs["edit_diff"]
        assert "+sharper edited text here" in needs["edit_diff"]
        assert "kind=reply" in needs["learning_tags"]
        assert approved_evt["to_status"] == "approved"

        killed = by_url["https://x.com/killed/3"]
        assert killed["status"] == "declined"
        assert killed["feedback_history"][0]["to_status"] == "declined"
        assert "kind=reply" in killed["feedback_history"][0]["learning_tags"]

    def test_target_marked_replied(self, store, fm, project, tmp_path):
        import_reply_targets(
            store, project.project_id, [{"url": "https://x.com/good/1", "reply": "x"}]
        )
        path, _ = self._log(tmp_path)
        import_feedback_log(fm, store, project.project_id, path)
        target = store.find_reply_target_by_url(project.project_id, "https://x.com/good/1")
        assert target["status"] == "replied"

    def test_mine_feedback_learning_includes_replies(self, store, fm, pm, project, tmp_path):
        path, _ = self._log(tmp_path)
        import_feedback_log(fm, store, project.project_id, path)

        miner = FeedbackMiner(store=store, project_manager=pm, data_dir=str(store.data_dir))
        result = miner.mine(project_id=project.project_id)
        assert result["events_processed"] >= 3
        assert result["reply_events"] >= 3
        assert result["events_processed"] >= result["reply_events"]

    def test_inline_entries_list(self, store, fm, project):
        entries = [{"url": "https://x.com/x/9", "content": "inline entry", "action": "approved"}]
        result = import_feedback_log(fm, store, project.project_id, entries)
        assert result["imported"] == 1

    def test_jsonl_log_supported(self, store, fm, project, tmp_path):
        path = tmp_path / "log.jsonl"
        path.write_text(
            '{"url": "https://x.com/j/1", "content": "line one", "action": "approved"}\n'
            '{"url": "https://x.com/j/2", "content": "line two", "action": "killed", "reason": "no"}\n'
        )
        result = import_feedback_log(fm, store, project.project_id, path)
        assert result["imported"] == 2


class TestMCPImportTools:
    def test_import_tools_delegate(self, store, fm, pm, project, monkeypatch, tmp_path):
        import mcp_server.server as mcp_module

        monkeypatch.delenv("DRAPER_DASHBOARD_TOKEN", raising=False)
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(mcp_module, "STORE", store)
        monkeypatch.setattr(mcp_module, "PROJECT_MANAGER", pm)
        monkeypatch.setattr(mcp_module, "FEEDBACK_MANAGER", fm)

        result = mcp_module.import_reply_targets(
            project_id=project.project_id,
            source=[["https://x.com/mcp/1", "mcp reply"]],
        )
        assert result["imported"] == 1

        log_path = tmp_path / "log.json"
        log_path.write_text(
            json.dumps(
                [{"url": "https://x.com/mcp/2", "content": "log reply", "action": "approved"}]
            )
        )
        feedback = mcp_module.import_feedback_log(project_id=project.project_id, path=str(log_path))
        assert feedback["imported"] == 1
