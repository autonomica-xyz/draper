"""Typefully has no analytics API; metrics come from X and must survive re-syncs.

Covers:
- published URLs / X post id / published_at are kept on normalized drafts
- the per-sync cap applies per social set (one busy set can't starve others)
- import_post_metrics attaches X public metrics (by X id, URL, draft id)
- project scoping via social_set_ids
- a Typefully re-sync does not wipe metrics that were already attached
- enrich_with_x_metrics batches ids and is a no-op without a token
- sync_analytics reports posts_with_metrics / latest_metrics_at
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

from analytics.typefully_analytics import (
    TypefullyAnalytics,
    calculate_engagement,
    x_post_id_from_url,
)


def _draft(i, set_id, x=True, linkedin=False, published_at="2026-10-20T15:01:21Z"):
    return {
        "id": i,
        "social_set_id": int(set_id),
        "preview": f"post {i}",
        "status": "published",
        "published_at": published_at,
        "x_post_enabled": x,
        "linkedin_post_enabled": linkedin,
        "x_published_url": f"https://x.com/acct/status/{9000 + i}" if x else None,
        "linkedin_published_url": (
            f"https://www.linkedin.com/feed/update/urn:li:share:{i}" if linkedin else None
        ),
    }


def _fake_api(drafts_by_set):
    def call(method, endpoint, **kwargs):
        params = kwargs.get("params") or {}
        set_id = endpoint.split("/")[2]
        if params.get("status") != "published":
            return {"results": [], "next": None}
        items = drafts_by_set.get(set_id, [])
        off, lim = params.get("offset", 0), params["limit"]
        page = items[off:off + lim]
        nxt = "more" if off + lim < len(items) else None
        return {"results": page, "next": nxt}

    return call


def _analytics(tmp_path: Path, drafts_by_set=None) -> TypefullyAnalytics:
    analytics = TypefullyAnalytics.offline(data_dir=str(tmp_path))
    analytics._api_call = MagicMock(side_effect=_fake_api(drafts_by_set or {}))
    return analytics


def test_x_post_id_from_url():
    assert x_post_id_from_url("https://x.com/AcmeLabs/status/1234567890123456791") == (
        "1234567890123456791"
    )
    assert x_post_id_from_url("https://twitter.com/a/statuses/42?s=20") == "42"
    assert x_post_id_from_url(None) is None
    assert x_post_id_from_url("https://www.linkedin.com/feed/update/x") is None


def test_normalized_draft_keeps_published_urls(tmp_path):
    analytics = _analytics(tmp_path)
    post = analytics._normalize_v2_draft(_draft(1, "10", linkedin=True), "10", "published")
    assert post["x_post_id"] == "9001"
    assert post["x_published_url"].endswith("/status/9001")
    assert post["linkedin_published_url"].endswith(":1")
    assert post["published_at"] == "2026-10-20T15:01:21Z"
    assert post["platform"] == "twitter"

    li = analytics._normalize_v2_draft(_draft(2, "10", x=False, linkedin=True), "10", "published")
    assert li["platform"] == "linkedin"
    assert li["x_post_id"] is None


def test_limit_applies_per_social_set(tmp_path):
    busy = [_draft(i, "1") for i in range(120)]
    quiet = [_draft(500 + i, "2") for i in range(5)]
    analytics = _analytics(tmp_path, {"1": busy, "2": quiet})

    posts = analytics.collect_all_recent_posts(limit=100, social_set_ids=["1", "2"])

    sets = [p["social_set_id"] for p in posts]
    assert sets.count("1") == 100
    assert sets.count("2") == 5  # previously starved by the global cap
    published_calls = [
        c.kwargs["params"] for c in analytics._api_call.call_args_list
        if c.kwargs["params"].get("status") == "published"
    ]
    assert all(p.get("order_by") == "-published_at" for p in published_calls)


def test_import_post_metrics_by_x_id_url_and_draft_id(tmp_path):
    analytics = _analytics(tmp_path, {"1": [_draft(1, "1"), _draft(2, "1"), _draft(3, "1")]})
    analytics.collect_all_recent_posts(social_set_ids=["1"])

    result = analytics.import_post_metrics(
        [
            {"x_post_id": "9001", "public_metrics": {
                "impression_count": 200, "like_count": 4, "repost_count": 1,
                "reply_count": 2, "quote_count": 0, "bookmark_count": 3}},
            {"url": "https://x.com/acct/status/9002", "metrics": {"impressions": 50, "likes": 1}},
            {"draft_id": 3, "metrics": {"impressions": 0}},
            {"x_post_id": "nope", "metrics": {"likes": 1}},
        ],
        source="x_public_metrics",
    )

    assert result["updated"] == 3
    assert result["unmatched"] == 1
    data = json.loads((tmp_path / "typefully_metrics.json").read_text())
    first = data["1"]
    assert first["metrics"]["impressions"] == 200
    assert first["metrics"]["retweets"] == 1
    assert first["calculated_metrics"] == {"engagement_rate": 5.0, "total_engagements": 10}
    assert first["metrics_source"] == "x_public_metrics"
    assert first["metrics_collected_at"]
    assert data["2"]["metrics"]["likes"] == 1
    assert data["3"]["calculated_metrics"]["engagement_rate"] is None  # 0 impressions


def test_import_is_scoped_to_social_sets(tmp_path):
    analytics = _analytics(tmp_path, {"1": [_draft(1, "1")], "2": [_draft(2, "2")]})
    analytics.collect_all_recent_posts(social_set_ids=["1", "2"])

    result = analytics.import_post_metrics(
        [{"x_post_id": "9001", "metrics": {"likes": 9}},
         {"x_post_id": "9002", "metrics": {"likes": 9}}],
        social_set_ids=["2"],
    )

    assert result["updated"] == 1
    data = json.loads((tmp_path / "typefully_metrics.json").read_text())
    assert data["1"]["metrics"]["likes"] is None
    assert data["2"]["metrics"]["likes"] == 9


def test_resync_preserves_attached_metrics(tmp_path):
    drafts = {"1": [_draft(1, "1")]}
    analytics = _analytics(tmp_path, drafts)
    analytics.collect_all_recent_posts(social_set_ids=["1"])
    analytics.import_post_metrics([{"x_post_id": "9001", "metrics": {"impressions": 77}}])

    # Typefully re-sync: same draft, metrics null from the API
    analytics.collect_all_recent_posts(social_set_ids=["1"])

    data = json.loads((tmp_path / "typefully_metrics.json").read_text())
    assert data["1"]["metrics"]["impressions"] == 77
    assert data["1"]["metrics_source"] == "x_public_metrics"


def test_enrich_with_x_metrics_not_configured(tmp_path):
    analytics = _analytics(tmp_path)
    client = MagicMock()
    client.is_configured.return_value = False
    assert analytics.enrich_with_x_metrics(x_client=client)["status"] == "not_configured"
    client._get.assert_not_called()


def test_enrich_with_x_metrics_batches_ids(tmp_path):
    drafts = {"1": [_draft(i, "1") for i in range(150)]}
    analytics = _analytics(tmp_path, drafts)
    analytics.collect_all_recent_posts(limit=200, social_set_ids=["1"])

    client = MagicMock()
    client.is_configured.return_value = True

    def fake_get(path, params):
        ids = params["ids"].split(",")
        assert path == "/tweets"
        assert len(ids) <= 100
        return {"data": [{"id": i, "public_metrics": {"impression_count": 10, "like_count": 1}}
                         for i in ids]}

    client._get.side_effect = fake_get
    result = analytics.enrich_with_x_metrics(x_client=client)

    assert client._get.call_count == 2
    assert result["updated"] == 150
    assert result["status"] == "ok"


def test_sync_analytics_reports_metric_coverage(tmp_path, monkeypatch):
    analytics = _analytics(tmp_path, {"1": [_draft(1, "1"), _draft(2, "1")]})
    analytics.collect_all_recent_posts(social_set_ids=["1"])
    analytics.import_post_metrics([{"x_post_id": "9001", "metrics": {"impressions": 5}}])
    monkeypatch.setattr(
        analytics, "enrich_with_x_metrics", lambda **kw: {"status": "not_configured"}
    )

    result = analytics.sync_analytics(social_set_ids=["1"])

    assert result["errors"] == []
    assert result["posts_with_metrics"] == 1
    assert result["analytics_available"] is True
    assert result["latest_metrics_at"]
    assert result["x_metrics"]["status"] == "not_configured"


def test_list_post_metrics_newest_first(tmp_path):
    analytics = _analytics(tmp_path, {"1": [
        _draft(1, "1", published_at="2026-10-01T00:00:00Z"),
        _draft(2, "1", published_at="2026-10-22T00:00:00Z"),
    ]})
    analytics.collect_all_recent_posts(social_set_ids=["1"])
    analytics.import_post_metrics([{"x_post_id": "9002", "metrics": {"likes": 1}}])

    posts = analytics.list_post_metrics(social_set_ids=["1"])
    assert [p["draft_id"] for p in posts] == [2, 1]
    only = analytics.list_post_metrics(social_set_ids=["1"], only_with_metrics=True)
    assert [p["draft_id"] for p in only] == [2]


def test_calculate_engagement_handles_missing_values():
    assert calculate_engagement({"impressions": None, "likes": 3}) == {
        "engagement_rate": None,
        "total_engagements": 3,
    }
