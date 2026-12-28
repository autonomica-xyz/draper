"""Reply metrics sync + top-performer feedback loop tests."""

from __future__ import annotations


import pytest

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from services.idea_lab import IdeaLabService
from services.project_service import ProjectService
from services.reply_metrics import ReplyMetricsService, social_set_ids_for_project


@pytest.fixture
def store(project_data_dir):
    return SQLiteStore(data_dir=str(project_data_dir))


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    project = pm.create_project("Metrics Test", platforms=["twitter"])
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
    return project


@pytest.fixture
def fm(store):
    return FeedbackManager(data_dir=str(store.data_dir))


def _add_reply(
    fm,
    project_id,
    *,
    draft_id,
    status="scheduled",
    content="hot take",
    author="target",
    scheduled=True,
):
    created = fm.add_for_review(
        {
            "project_id": project_id,
            "platform": "twitter",
            "content_type": "reply",
            "content": content,
            "reply_to_url": f"https://x.com/{author}/status/{draft_id}",
            "reply_target_author": author,
        },
        "TEST",
    )
    record = fm._load_review_record(created["review_id"])
    record["draft_id"] = draft_id
    record["status"] = status
    if scheduled:
        record["scheduled_at"] = "2026-10-16T12:00:00+00:00"
    fm._save_review_record(created["review_id"], record)
    return record


def _draft(draft_id, *, likes=0, rts=0, comments=0, impressions=0, status="published"):
    return {
        "id": draft_id,
        "status": status,
        "stats": {
            "likes": likes,
            "retweets": rts,
            "comments": comments,
            "impressions": impressions,
        },
        "private_url": f"https://typefully.com/drafts/{draft_id}",
    }


class TestSocialSetResolution:
    def test_social_sets_from_profiles_and_legacy_config(self, pm, project):
        ids = social_set_ids_for_project(pm, project.project_id)
        assert ids == [100001]

    def test_legacy_config_only(self, pm, project):
        settings = pm.get_project_settings(project.project_id)
        settings["social_profiles"] = []
        pm.save_project_settings(project.project_id, settings)
        pm.update_project(project.project_id, twitter_social_set_id="100001")
        ids = social_set_ids_for_project(pm, project.project_id)
        assert ids == [100001]


class TestSync:
    def test_metrics_stored_per_reply(self, store, pm, fm, project):
        record = _add_reply(fm, project.project_id, draft_id="d1")
        drafts = {"d1": _draft("d1", likes=5, rts=2, comments=3, impressions=100)}
        service = ReplyMetricsService(feedback_manager=fm, project_manager=pm, store=store)
        result = service.sync_project(project.project_id, drafts=drafts)
        assert result["success"] is True
        assert result["checked"] == 1
        assert result["metrics_updated"] == 1

        updated = store.get_review_record(record["review_id"])
        metrics = updated["reply_metrics"]
        assert metrics["likes"] == 5
        assert metrics["retweets"] == 2
        assert metrics["replies"] == 3
        assert metrics["engagement"] == 10
        assert metrics["engagement_rate"] == 0.1
        assert metrics["draft_status"] == "published"
        assert "synced_at" in metrics

    def test_published_reply_marked_published(self, store, pm, fm, project):
        record = _add_reply(fm, project.project_id, draft_id="d2")
        service = ReplyMetricsService(feedback_manager=fm, project_manager=pm, store=store)
        result = service.sync_project(
            project.project_id, drafts={"d2": _draft("d2", status="published")}
        )
        assert result["published_marked"] == 1
        assert store.get_review_record(record["review_id"])["status"] == "published"

    def test_scheduled_draft_not_marked_published(self, store, pm, fm, project):
        record = _add_reply(fm, project.project_id, draft_id="d3")
        service = ReplyMetricsService(feedback_manager=fm, project_manager=pm, store=store)
        service.sync_project(project.project_id, drafts={"d3": _draft("d3", status="scheduled")})
        assert store.get_review_record(record["review_id"])["status"] == "scheduled"

    def test_top_performer_added_as_source_material(self, store, pm, fm, project):
        idea_lab = IdeaLabService(store)
        _add_reply(fm, project.project_id, draft_id="d4", content="banger reply")
        service = ReplyMetricsService(
            feedback_manager=fm,
            project_manager=pm,
            store=store,
            idea_lab=idea_lab,
        )
        result = service.sync_project(
            project.project_id,
            drafts={"d4": _draft("d4", likes=40, rts=10, comments=5, impressions=1000)},
        )
        assert len(result["top_performers"]) == 1
        materials = idea_lab.list_source_material(project_id=project.project_id)
        assert len(materials) == 1
        material = materials[0]
        assert material.material_type == "url"
        assert material.url == "https://x.com/target/status/d4"
        assert "kind=reply" in (material.tags or [])

        # Second sync does not duplicate the source material.
        service.sync_project(
            project.project_id,
            drafts={"d4": _draft("d4", likes=41, rts=10, comments=5, impressions=1000)},
        )
        assert len(idea_lab.list_source_material(project_id=project.project_id)) == 1

    def test_below_threshold_reply_not_promoted(self, store, pm, fm, project):
        idea_lab = IdeaLabService(store)
        _add_reply(fm, project.project_id, draft_id="d5")
        service = ReplyMetricsService(
            feedback_manager=fm,
            project_manager=pm,
            store=store,
            idea_lab=idea_lab,
        )
        result = service.sync_project(
            project.project_id,
            drafts={"d5": _draft("d5", likes=1, rts=0, comments=0, impressions=50)},
        )
        assert result["top_performers"] == []
        assert idea_lab.list_source_material(project_id=project.project_id) == []

    def test_threshold_configurable_per_project(self, store, pm, fm, project):
        settings = pm.get_project_settings(project.project_id)
        settings["reply_guardrails"] = {"top_performer_threshold": 2}
        pm.save_project_settings(project.project_id, settings)
        idea_lab = IdeaLabService(store)
        _add_reply(fm, project.project_id, draft_id="d6")
        service = ReplyMetricsService(
            feedback_manager=fm,
            project_manager=pm,
            store=store,
            idea_lab=idea_lab,
        )
        result = service.sync_project(
            project.project_id,
            drafts={"d6": _draft("d6", likes=2, rts=0, comments=0, impressions=10)},
        )
        assert len(result["top_performers"]) == 1

    def test_non_reply_records_ignored(self, store, pm, fm, project):
        fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "twitter",
                "content_type": "post",
                "content": "root post",
                "draft_id": "d7",
            },
            "TEST",
        )
        service = ReplyMetricsService(feedback_manager=fm, project_manager=pm, store=store)
        result = service.sync_project(project.project_id, drafts={"d7": _draft("d7", likes=99)})
        assert result["checked"] == 0

    def test_provider_failure_reported_not_raised(self, store, pm, fm, project):
        class BoomProvider:
            def list_drafts_for_social_set(self, set_id, status=None, limit=100):
                raise RuntimeError("network down")

        service = ReplyMetricsService(
            feedback_manager=fm,
            project_manager=pm,
            store=store,
            provider=BoomProvider(),
        )
        result = service.sync_project(project.project_id)
        assert result["success"] is False
        assert any("network down" in e for e in result["errors"])

    def test_top_performers_query(self, store, pm, fm, project):
        _add_reply(fm, project.project_id, draft_id="d8", content="mid reply")
        store.save_review_record(
            {
                "review_id": "reply-top",
                "project_id": project.project_id,
                "status": "published",
                "post_data": {
                    "project_id": project.project_id,
                    "platform": "twitter",
                    "content_type": "reply",
                    "content": "top reply",
                    "reply_to_url": "https://x.com/t/2",
                },
                "reply_metrics": {"engagement": 42, "likes": 40},
            }
        )
        service = ReplyMetricsService(feedback_manager=fm, project_manager=pm, store=store)
        tops = service.top_performers(project.project_id)
        assert len(tops) == 1
        assert tops[0]["review_id"] == "reply-top"
        assert tops[0]["engagement"] == 42


class TestJobKind:
    def test_sync_reply_metrics_job_registered(self):
        from services.job_types import ALL_JOB_KINDS, KIND_PAYLOAD_REGISTRY

        assert "sync_reply_metrics" in ALL_JOB_KINDS
        assert "sync_reply_metrics" in KIND_PAYLOAD_REGISTRY

    def test_job_runner_executes_sync(self, store, pm, fm, project):
        from services.job_queue import JobQueueService
        from services.job_runner import JobRunner

        _add_reply(fm, project.project_id, draft_id="d9")

        class FakeProvider:
            def list_drafts_for_social_set(self, set_id, status=None, limit=100):
                return [_draft("d9", likes=7, rts=1, comments=2, impressions=50)]

        queue = JobQueueService(store)
        runner = JobRunner(
            queue,
            feedback_manager=fm,
            project_manager=pm,
        )
        job = queue.enqueue(
            "sync_reply_metrics",
            project_id=project.project_id,
            payload={"project_id": project.project_id},
        )
        # Patch the provider the service builds lazily.
        import services.reply_metrics as rm

        original = rm.ReplyMetricsService._provider_for
        rm.ReplyMetricsService._provider_for = lambda self, pid: FakeProvider()
        try:
            claimed = queue.claim_next()
            result = runner.execute(claimed)
        finally:
            rm.ReplyMetricsService._provider_for = original

        assert result["metrics_updated"] == 1
        assert result["checked"] == 1
