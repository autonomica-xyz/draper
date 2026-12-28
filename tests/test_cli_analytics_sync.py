"""`cli analytics sync` enqueues one sync_analytics job per project with a set."""

import json
from types import SimpleNamespace

import cli
import services.job_queue as job_queue
from data.sqlite_store import SQLiteStore


def test_analytics_sync_enqueues_projects_with_social_sets(tmp_path, monkeypatch, capsys):
    created = []

    class FakeQueue:
        def __init__(self, _store):
            pass

        def enqueue(self, kind, project_id=None, payload=None, **_kw):
            created.append((kind, project_id, payload))
            return {"job_id": f"job_{project_id}"}

    monkeypatch.setattr(
        SQLiteStore,
        "list_project_records",
        lambda self: [
            {"project_id": "p1", "slug": "one", "config": {"twitter_social_set_id": "11"}},
            {"project_id": "p2", "slug": "two", "config": {}},
        ],
    )
    monkeypatch.setattr(job_queue, "JobQueueService", FakeQueue)
    args = SimpleNamespace(data_dir=str(tmp_path), project=None, dry_run=False)

    assert cli.cmd_analytics_sync(args) == 0

    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert created == [("sync_analytics", "p1", {"project_id": "p1"})]
    assert out["skipped_no_social_set"] == ["p2"]
