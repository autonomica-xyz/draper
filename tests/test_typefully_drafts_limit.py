"""Typefully v2 drafts list API rejects limit > 50 (422 query.limit).

collect_all_recent_posts must clamp every request's limit to
DRAFTS_API_MAX_LIMIT (50) and use offset pagination for larger totals.
"""

from pathlib import Path
from unittest.mock import MagicMock

from analytics.typefully_analytics import DRAFTS_API_MAX_LIMIT, TypefullyAnalytics


def _bare_analytics(tmp_path: Path) -> TypefullyAnalytics:
    """Build a TypefullyAnalytics without running __init__ (no API key)."""
    analytics = object.__new__(TypefullyAnalytics)
    analytics.store = MagicMock()
    analytics.data_dir = tmp_path
    analytics.metrics_file = tmp_path / "typefully_metrics.json"
    analytics.max_retries = 1
    analytics.retry_delay = 0.0
    return analytics


def _make_draft(i: int) -> dict:
    return {"id": str(i), "preview": f"post {i}"}


def test_collect_all_recent_posts_never_requests_limit_over_50(tmp_path: Path):
    analytics = _bare_analytics(tmp_path)

    calls = []

    def fake_api_call(method, endpoint, **kwargs):
        params = kwargs["params"]
        calls.append((endpoint, dict(params)))
        # Two full pages of 50 per (status), then an empty page; the empty
        # page also proves paging stops when results run out.
        offset = params.get("offset", 0)
        page_limit = params["limit"]
        start = 1000 + (100 if params["status"] == "published" else 0) + offset
        if offset >= 100:
            return {"results": [], "count": 100, "next": None, "offset": offset}
        drafts = [_make_draft(start + i) for i in range(page_limit)]
        nxt = f"/social-sets/1/drafts?offset={offset + page_limit}"
        return {"results": drafts, "count": 200, "next": nxt, "offset": offset}

    analytics._api_call = MagicMock(side_effect=fake_api_call)

    posts = analytics.collect_all_recent_posts(limit=100, social_set_ids=["1"])

    # 100 total across scheduled+published, honoring the caller's limit
    assert len(posts) == 100

    drafts_calls = [c for c in calls if c[0].endswith("/drafts")]
    assert drafts_calls, "expected at least one drafts request"

    # Core regression: no request may exceed the API cap
    assert all(c[1]["limit"] <= DRAFTS_API_MAX_LIMIT for c in drafts_calls)

    # Offset pagination actually happened (second page used offset > 0)
    offsets = [c[1].get("offset", 0) for c in drafts_calls]
    assert any(o > 0 for o in offsets)


def test_collect_all_recent_posts_stops_at_caller_limit(tmp_path: Path):
    analytics = _bare_analytics(tmp_path)
    analytics._api_call = MagicMock(
        return_value={
            "results": [_make_draft(i) for i in range(DRAFTS_API_MAX_LIMIT)],
            "count": 500,
            "next": "/social-sets/1/drafts?offset=50",
            "offset": 0,
        }
    )

    posts = analytics.collect_all_recent_posts(limit=100, social_set_ids=["1"])

    assert len(posts) == 100
    drafts_calls = [
        c for c in analytics._api_call.call_args_list if c.args[1].endswith("/drafts")
    ]
    assert all(c.kwargs["params"]["limit"] <= DRAFTS_API_MAX_LIMIT for c in drafts_calls)
