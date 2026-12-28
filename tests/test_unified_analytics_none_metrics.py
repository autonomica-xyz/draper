"""Smoke: None-valued metrics must not crash the unified analytics view.

Regression for the live sync_analytics failures:
TypeError: '>' not supported between instances of 'NoneType' and 'int'
when engagement_rate exists but is explicitly null (dict.get default
does not apply to present-but-None keys). Same for None metric sums.

Covers the trend-analysis path (TypefullyAnalytics.collect_engagement_trends
/ get_top_posts), UnifiedAnalytics.get_top_posts_across_platforms, and
AnalyticsOptimizer._identify_trending_topics.
"""

from __future__ import annotations

from pathlib import Path

from data.atomic_io import atomic_write_json


def _make_unified(project_data_dir: Path, monkeypatch):
    from analytics.unified_analytics import UnifiedAnalytics

    monkeypatch.delenv("TYPEFULLY_API_KEY", raising=False)
    return UnifiedAnalytics(data_dir=str(project_data_dir))


def _make_typefully(tmp_path: Path):
    """Build a TypefullyAnalytics without running __init__ (no API key)."""
    from analytics.typefully_analytics import TypefullyAnalytics

    analytics = object.__new__(TypefullyAnalytics)
    analytics.store = None
    analytics.data_dir = tmp_path
    analytics.metrics_file = tmp_path / "typefully_metrics.json"
    analytics.trends_file = tmp_path / "typefully_trends.json"
    return analytics


def _metrics_with_nulls() -> dict:
    """Metrics snapshot mixing real, null, and missing engagement rates."""
    return {
        "good": {
            "post_id": "good",
            "posted_at": "2026-01-01T00:00:00+00:00",
            "metrics": {"impressions": 100, "likes": 4},
            "calculated_metrics": {"engagement_rate": 4.0},
        },
        "nulls": {
            "post_id": "nulls",
            "posted_at": "2026-01-02T00:00:00+00:00",
            "metrics": {"impressions": None, "likes": None},
            "calculated_metrics": {"engagement_rate": None},
        },
        "missing": {
            "post_id": "missing",
            "posted_at": "2026-01-03T00:00:00+00:00",
            "calculated_metrics": {},
        },
    }


def test_average_engagement_treats_none_and_non_numeric_as_zero(
    project_data_dir: Path, monkeypatch
):
    unified = _make_unified(project_data_dir, monkeypatch)

    posts = {
        "a": {"calculated_metrics": {"engagement_rate": 2.5}},
        "b": {"calculated_metrics": {"engagement_rate": None}},
        "c": {"calculated_metrics": {}},  # key missing
        "d": {"calculated_metrics": {"engagement_rate": "n/a"}},
    }
    assert unified._calculate_average_engagement(posts) == 2.5

    only_bad = {"b": {"calculated_metrics": {"engagement_rate": None}}}
    assert unified._calculate_average_engagement(only_bad) == 0.0


def test_create_unified_view_with_none_metrics_does_not_crash(
    project_data_dir: Path, monkeypatch
):
    unified = _make_unified(project_data_dir, monkeypatch)

    atomic_write_json(
        project_data_dir / "typefully_metrics.json",
        {
            "good": {
                "post_id": "good",
                "posted_at": "2026-01-01T00:00:00+00:00",
                "metrics": {"impressions": 100, "likes": 5, "retweets": 2,
                            "replies": 1, "bookmarks": 1},
                "calculated_metrics": {"engagement_rate": 3.0},
            },
            "nulls": {
                "post_id": "nulls",
                "posted_at": "2026-01-02T00:00:00+00:00",
                "metrics": {"impressions": None, "likes": None, "retweets": None,
                            "replies": None, "bookmarks": None},
                "calculated_metrics": {"engagement_rate": None},
            },
        },
    )

    unified._create_unified_view()  # must not raise
    view = unified.get_unified_dashboard()  # reads back the persisted view

    combined = view["combined_metrics"]
    assert combined["total_posts"] == 2
    assert combined["total_impressions"] == 100
    assert combined["total_engagement"] == 9
    assert view["platforms"]["twitter"]["average_engagement"] == 3.0


def test_collect_engagement_trends_with_null_engagement_rate(tmp_path: Path):
    """Trend analysis must not raise on present-but-None engagement_rate.

    Simulates the live sync_analytics twitter path that surfaced
    "Trend analysis failed: '>' not supported between instances of
    'NoneType' and 'int'" from collect_engagement_trends.
    """
    analytics = _make_typefully(tmp_path)
    atomic_write_json(analytics.metrics_file, _metrics_with_nulls())

    trends = analytics.collect_engagement_trends(days=7)  # must not raise

    assert "error" not in trends
    assert trends["total_posts"] == 3
    assert trends["average_engagement_rate"] == 4.0  # only the real rate counts
    assert trends["top_performing_posts"][0]["post_id"] == "good"

    top = analytics.get_top_posts(limit=3)  # sort key must tolerate None too
    assert top[0]["post_id"] == "good"
    assert len(top) == 3


def test_get_top_posts_across_platforms_with_null_engagement_rate(
    project_data_dir: Path, monkeypatch
):
    unified = _make_unified(project_data_dir, monkeypatch)
    atomic_write_json(
        project_data_dir / "typefully_metrics.json", _metrics_with_nulls()
    )

    top = unified.get_top_posts_across_platforms(min_engagement_rate=1.0)

    assert [p["post_id"] for p in top] == ["good"]
    assert top[0]["engagement_rate"] == 4.0


def test_analyze_performance_patterns_with_null_engagement_rate(
    project_data_dir: Path, monkeypatch
):
    unified = _make_unified(project_data_dir, monkeypatch)
    atomic_write_json(
        project_data_dir / "typefully_metrics.json", _metrics_with_nulls()
    )

    patterns = unified.analyze_performance_patterns()  # must not raise

    assert "trends" in patterns
    assert isinstance(patterns["insights"], list)


def test_optimizer_trending_topics_with_null_engagement_rate(tmp_path: Path):
    from analytics.analytics_optimizer import AnalyticsOptimizer

    optimizer = AnalyticsOptimizer(
        analytics_data={}, preference_data={}, data_dir=str(tmp_path)
    )
    atomic_write_json(tmp_path / "typefully_metrics.json", _metrics_with_nulls())

    topics = optimizer._identify_trending_topics()  # must not raise

    assert len(topics) == 1  # only the post with a real rate qualifies
    assert topics[0]["engagement_rate"] == 4.0
    assert "None" not in topics[0]["reason"]

    # Full recommendation path (pillar/hook accumulators) must tolerate nulls too
    recommendations = optimizer.generate_content_recommendations()  # must not raise
    assert isinstance(recommendations, dict)
