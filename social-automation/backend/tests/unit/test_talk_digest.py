"""Unit tests for the Talk datalake digest renderer (pure-function core)."""

from datetime import UTC, datetime

from app.services.talk_digest import render_digest

NOW = datetime(2026, 12, 9, 7, 45, tzinfo=UTC)


def test_render_full_digest():
    data = {
        "follower_deltas": [
            {"platform": "linkedin", "followers": 1200, "delta7d": 35},
            {"platform": "twitter", "followers": 800, "delta7d": -4},
        ],
        "engagement_24h": {"linkedin": {"like": 5, "comment": 2}, "instagram": {"like": 7}},
        "published_24h": 3,
        "published_7d": 18,
        "queue_depth": 12,
        "failures_24h": [{"platform": "twitter", "action": "like", "count": 9}],
    }
    out = render_digest(data, now=NOW)
    assert "2026-12-09" in out
    assert "linkedin 1200 (+35 7d)" in out
    assert "twitter 800 (-4 7d)" in out
    assert "Engagement acts 24h: 14" in out
    assert "Published: 3 posts 24h · 18 posts 7d" in out
    assert "queue depth: 12" in out.lower() or "Queue depth: 12" in out
    assert "twitter like: 9 failed" in out
    assert "social.cloudless.gr/analytics" in out


def test_render_empty_sections_omitted():
    out = render_digest({}, now=NOW)
    assert "2026-12-09" in out
    assert "Followers:" not in out
    assert "Published:" not in out
    assert "Anomalies 24h: none" in out


def test_render_no_failures():
    out = render_digest({"failures_24h": []}, now=NOW)
    assert "Anomalies 24h: none" in out
    assert "drill down" not in out


def test_render_failure_cap_at_five():
    data = {
        "failures_24h": [
            {"platform": f"p{i}", "action": "like", "count": 100 - i} for i in range(8)
        ]
    }
    out = render_digest(data, now=NOW)
    anomaly_lines = [line for line in out.splitlines() if line.startswith("- ")]
    assert len(anomaly_lines) == 5
    # sorted by count desc — p0 (100) first
    assert anomaly_lines[0].startswith("- p0")
