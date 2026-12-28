"""Typefully scheduled drafts upsert into SQLite for list_scheduled_posts."""

from pathlib import Path
from unittest.mock import MagicMock

from analytics.typefully_analytics import TypefullyAnalytics


def _bare_analytics(tmp_path: Path) -> TypefullyAnalytics:
    """Build a TypefullyAnalytics without running __init__ (no API key)."""
    analytics = object.__new__(TypefullyAnalytics)
    analytics.store = MagicMock()
    analytics.data_dir = tmp_path
    analytics.max_retries = 1
    analytics.retry_delay = 0.0
    return analytics


def test_upsert_scheduled_into_store(tmp_path: Path):
    store = MagicMock()
    # Bypass __init__ API key requirement
    analytics = object.__new__(TypefullyAnalytics)
    analytics.store = store
    analytics.data_dir = tmp_path
    posts = [
        {"id": "111", "status": "scheduled", "content": "A", "scheduled_date": "2026-10-01T10:00:00Z"},
        {"id": "222", "status": "published", "content": "B"},
        {"status": "scheduled", "content": "no-id"},
    ]
    n = analytics._upsert_scheduled_into_store(posts)
    assert n == 1
    store.save_scheduled_record.assert_called_once()
    record = store.save_scheduled_record.call_args.args[0]
    assert record["post_id"] == "typefully_111"
    assert record["source"] == "typefully_sync"
    assert record["post_data"]["content"] == "A"


def test_upsert_uses_preview_as_content_when_content_missing(tmp_path: Path):
    analytics = _bare_analytics(tmp_path)
    store = analytics.store
    posts = [
        {
            "id": "333",
            "status": "scheduled",
            "preview": "Preview text only",
            "scheduled_date": "2026-10-02T10:00:00Z",
        }
    ]
    n = analytics._upsert_scheduled_into_store(posts)
    assert n == 1
    record = store.save_scheduled_record.call_args.args[0]
    assert record["post_data"]["content"] == "Preview text only"


def test_upsert_fills_project_id_from_social_set_map(tmp_path: Path):
    analytics = _bare_analytics(tmp_path)
    store = analytics.store
    analytics.set_social_set_project_map({"100001": "acme-founder"})
    posts = [
        {
            "id": "444",
            "status": "scheduled",
            "content": "Mapped",
            "social_set_id": "100001",
        }
    ]
    n = analytics._upsert_scheduled_into_store(posts)
    assert n == 1
    record = store.save_scheduled_record.call_args.args[0]
    assert record["project_id"] == "acme-founder"
    assert record["post_data"]["social_set_id"] == "100001"
    assert record["raw_typefully"]["social_set_id"] == "100001"


def _fake_response(payload: dict) -> MagicMock:
    response = MagicMock()
    response.json.return_value = payload
    return response


def test_collect_all_recent_posts_hits_v2_social_set_drafts(tmp_path: Path):
    analytics = _bare_analytics(tmp_path)
    analytics.store = None
    analytics.base_url = "https://api.typefully.com/v2"
    analytics.metrics_file = tmp_path / "typefully_metrics.json"
    analytics.client = MagicMock()
    analytics.client.request.side_effect = [
        # social set 123, status=scheduled
        _fake_response({
            "results": [
                {
                    "id": "d1",
                    "preview": "Hello from v2",
                    "scheduled_date": "2026-10-03T09:00:00Z",
                    "x_post_enabled": True,
                    "share_url": "https://typefully.com/x/d1",
                },
                {
                    "id": "d2",
                    "preview": "LinkedIn draft",
                    "scheduled_date": "2026-10-04T09:00:00Z",
                    "linkedin_post_enabled": True,
                },
            ]
        }),
        # social set 123, status=published
        _fake_response({"results": []}),
    ]

    posts = analytics.collect_all_recent_posts(days=7, limit=100, social_set_ids=[123])

    assert len(posts) == 2
    calls = analytics.client.request.call_args_list
    assert [(c.args[0], c.args[1]) for c in calls] == [
        ("GET", "https://api.typefully.com/v2/social-sets/123/drafts"),
        ("GET", "https://api.typefully.com/v2/social-sets/123/drafts"),
    ]
    statuses = [c.kwargs.get("params", {}).get("status") for c in calls]
    assert statuses == ["scheduled", "published"]

    first = posts[0]
    assert first["post_id"] == "d1"
    assert first["draft_id"] == "d1"
    assert first["content"] == "Hello from v2"
    assert first["status"] == "scheduled"
    assert first["platform"] == "twitter"
    assert first["social_set_id"] == "123"
    assert first["scheduled_date"] == "2026-10-03T09:00:00Z"
    assert first["share_url"] == "https://typefully.com/x/d1"

    second = posts[1]
    assert second["platform"] == "linkedin"
    assert second["content"] == "LinkedIn draft"
