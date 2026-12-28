"""Smoke: None-valued metrics must not crash the dashboard analytics read path.

Regression for the live dashboard 500 on ``/?tab=analytics``:
TypeError: unsupported operand type(s) for +: 'int' and 'NoneType'
in ``dashboard.analytics_runtime._get_typefully_analytics`` when metric
snapshots store explicit nulls (impressions: None, etc.) — dict.get()'s
default does not apply to present-but-None keys. Same class of bug as
PRs #28/#29 (unified_analytics / typefully trends).
"""

from __future__ import annotations

import math
from pathlib import Path

from data.atomic_io import atomic_write_json


def _metrics_with_nulls() -> dict:
    """Snapshot mixing real, null, missing-key, and null-metrics posts."""
    return {
        "good": {
            "post_id": "good",
            "posted_at": "2026-01-01T00:00:00+00:00",
            "metrics": {"impressions": 100, "likes": 4, "retweets": 2},
            "calculated_metrics": {"engagement_rate": 4.0},
        },
        "nulls": {
            "post_id": "nulls",
            "posted_at": "2026-01-02T00:00:00+00:00",
            "metrics": {"impressions": None, "likes": None, "retweets": None},
            "calculated_metrics": {"engagement_rate": None},
        },
        "missing": {
            "post_id": "missing",
            "posted_at": "2026-01-03T00:00:00+00:00",
        },
        "null_metrics": {
            "post_id": "null_metrics",
            "posted_at": "2026-01-04T00:00:00+00:00",
            "metrics": None,
            "calculated_metrics": None,
        },
    }


def test_get_typefully_analytics_treats_none_metrics_as_zero(tmp_path: Path):
    from dashboard.analytics_runtime import _get_typefully_analytics

    metrics_file = tmp_path / "typefully_metrics.json"
    atomic_write_json(metrics_file, _metrics_with_nulls())

    result = _get_typefully_analytics(tmp_path, store=None)  # must not raise

    assert result["status"] == "ok"
    assert result["total_posts"] == 4
    # Only the real post contributes; nulls and missing keys count as 0.
    assert result["total_impressions"] == 100
    assert result["total_likes"] == 4
    assert result["total_retweets"] == 2
    assert isinstance(result["avg_engagement_rate"], (int, float))
    assert not isinstance(result["avg_engagement_rate"], bool)
    assert result["avg_engagement_rate"] == 1.0  # 4.0 / 4 posts
    # Sort key must tolerate None too; the real post ranks first.
    assert result["top_posts"][0]["post_id"] == "good"
    assert len(result["top_posts"]) == 4


def test_collect_analytics_data_with_none_metrics_does_not_raise(tmp_path: Path):
    from dashboard.analytics_runtime import collect_analytics_data

    atomic_write_json(tmp_path / "typefully_metrics.json", _metrics_with_nulls())

    data = collect_analytics_data(tmp_path, store=None)  # must not raise

    assert data["typefully"]["status"] == "ok"
    assert data["typefully"]["total_impressions"] == 100
    unified = data["unified"]
    assert unified["total_engagement"] == 6  # 4 likes + 2 retweets
    assert isinstance(unified["total_engagement"], (int, float))
    assert not isinstance(unified["total_engagement"], bool)
    assert math.isfinite(float(unified["total_engagement"]))
