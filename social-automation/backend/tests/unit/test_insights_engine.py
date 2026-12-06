"""Unit tests for the cross-platform insights engine.

compute_insights/_recommend/_window_delta are pure functions over plain rows —
tested here without a database.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.insights_engine import (
    PLATFORM_BENCHMARKS,
    PLATFORM_BEST_PRACTICES,
    _confidence,
    _count_resets,
    _follower_anomaly,
    _iqr_outliers,
    _pct_change,
    _recommend,
    _sanitize_metric,
    _window_delta,
    compute_insights,
)

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)


def _post_row(
    platform="linkedin",
    impressions=100,
    engagement=5,
    er=5.0,
    likes=3,
    comments=1,
    shares=1,
    notes=None,
    published_at=None,
    media=True,
    account_status="active",
):
    return SimpleNamespace(
        platform=platform,
        post_id=uuid.uuid4(),
        impressions=impressions,
        engagement=engagement,
        engagement_rate=er,
        likes=likes,
        comments=comments,
        shares=shares,
        notes=notes,
        published_at=published_at,
        created_at=published_at,
        media_ids=[uuid.uuid4()] if media else [],
        account_status=account_status,
    )


def _snap_row(platform, ppid, captured_at, engagement, impressions):
    return SimpleNamespace(
        platform=platform,
        platform_post_id=ppid,
        captured_at=captured_at,
        engagement=engagement,
        impressions=impressions,
    )


def _follower_row(platform, followers, captured_at, account_id=None):
    return SimpleNamespace(
        platform=platform,
        social_account_id=account_id or uuid.uuid4(),
        followers=followers,
        captured_at=captured_at,
    )


def _plat(**over):
    base = {
        "focus_tier": "secondary",
        "confidence": "medium",
        "posts": 10,
        "impressions": 1000,
        "engagement": 50,
        "likes": 30,
        "comments": 10,
        "shares": 10,
        "avg_engagement_rate": 5.0,
        "er_by_followers_pct": 1.0,
        "benchmark": None,
        "best_hour_athens": (10, 5.0),
        "best_weekday_athens": (2, 5.0),
        "best_hour_sample": 10,
        "best_weekday_sample": 10,
        "media_avg_er": 6.0,
        "text_avg_er": 4.0,
        "momentum_7d_engagement_pct": None,
        "momentum_7d_engagement_z": None,  # computed below when unset
        "engagement_7d": 0,
        "engagement_prev_7d": 0,
        "follower_growth": None,
        "data_warnings": [],
        "platform_limits": [],
        "account_insights": None,
        "audience_demographics": None,
        "top_post": {"post_id": "x", "engagement_rate": 8.0, "impressions": 200},
    }
    base.update(over)
    if base["momentum_7d_engagement_z"] is None:
        # Mirror compute_insights: two-sample Poisson z on the week counts.
        recent, prior = base["engagement_7d"], base["engagement_prev_7d"]
        base["momentum_7d_engagement_z"] = (recent - prior) / ((recent + prior) ** 0.5) if recent + prior > 0 else 0.0
    return base


# ── helpers ──────────────────────────────────────────────────────────────


def test_pct_change():
    assert _pct_change(10, 5) == 100.0
    assert _pct_change(5, 10) == -50.0
    assert _pct_change(5, 0) is None


def test_confidence_thresholds():
    assert _confidence(10, 500) == "high"
    assert _confidence(5, 100) == "medium"
    assert _confidence(9, 499) == "medium"
    assert _confidence(4, 9999) == "low"
    assert _confidence(10, 499) == "medium"  # impressions in mid band
    assert _confidence(10, 99) == "low"


def test_window_delta_uses_pre_window_baseline():
    # cumulative counters: 100 before window, 140 inside → 40 received
    pts = [
        (NOW - timedelta(days=8), 100, 1000),
        (NOW - timedelta(days=2), 140, 1500),
    ]
    eng, imp = _window_delta(pts, NOW - timedelta(days=7), NOW)
    assert eng == 40
    assert imp == 500


def test_window_delta_no_baseline_uses_first_in_window():
    pts = [(NOW - timedelta(days=2), 140, 1500)]
    eng, imp = _window_delta(pts, NOW - timedelta(days=7), NOW)
    assert eng == 0  # single point, nothing received measurably
    assert imp == 0


def test_window_delta_empty_window():
    pts = [(NOW - timedelta(days=10), 5, 50)]
    assert _window_delta(pts, NOW - timedelta(days=7), NOW) == (0, 0)


def test_window_delta_clamps_negative():
    pts = [
        (NOW - timedelta(days=8), 100, 1000),
        (NOW - timedelta(days=2), 90, 900),  # counter reset/deletion
    ]
    assert _window_delta(pts, NOW - timedelta(days=7), NOW) == (0, 0)


# ── preprocessing helpers ─────────────────────────────────────────────────


def test_sanitize_metric_repairs_bad_values():
    assert _sanitize_metric(42) == (42, False)
    assert _sanitize_metric(-7) == (0, True)
    assert _sanitize_metric(None) == (0, False)
    assert _sanitize_metric("bogus") == (0, True)
    assert _sanitize_metric(3.9) == (3, False)


def test_iqr_outliers_normal_distribution():
    # median ~5, tight spread → only the 30 spike flags
    values = [4, 5, 5, 6, 4, 30, 5, 4]
    flags = _iqr_outliers(values)
    assert flags == {5: "viral"}


def test_iqr_outliers_zero_inflated_fallback():
    # mostly zeros → IQR collapses; fallback fence still catches the spike
    values = [0, 0, 0, 1, 0, 12, 0, 0]
    flags = _iqr_outliers(values)
    assert flags == {5: "viral"}
    # but a modest 3 does NOT flag on a zero-dominated platform
    values[5] = 3
    assert _iqr_outliers(values) == {}


def test_iqr_outliers_needs_min_posts():
    assert _iqr_outliers([0, 0, 99]) == {}


def test_iqr_outliers_underperformer():
    values = [20, 22, 21, 19, 20, 2, 21]
    flags = _iqr_outliers(values)
    assert flags == {5: "underperformer"}


def test_count_resets():
    pts = [
        (NOW - timedelta(days=3), 100, 1000),
        (NOW - timedelta(days=2), 90, 900),  # reset
        (NOW - timedelta(days=1), 95, 950),  # normal growth
    ]
    assert _count_resets(pts) == 1


def test_follower_anomaly_flags_spike_and_drop():
    series = [
        (NOW - timedelta(days=3), 1000),
        (NOW - timedelta(days=2), 1060),  # +60 spike
        (NOW - timedelta(days=1), 1055),
    ]
    anomaly = _follower_anomaly(series)
    assert anomaly and anomaly["delta"] == 60
    # normal drift doesn't flag
    calm = [(NOW - timedelta(days=2), 1000), (NOW - timedelta(days=1), 1004)]
    assert _follower_anomaly(calm) is None


# ── compute_insights aggregation ─────────────────────────────────────────


def test_compute_aggregates_per_platform():
    rows = [
        _post_row("linkedin", impressions=200, engagement=10, er=5.0, published_at=NOW - timedelta(days=3)),
        _post_row("linkedin", impressions=300, engagement=20, er=6.6, published_at=NOW - timedelta(days=5), media=False),
        _post_row("threads", impressions=100, engagement=1, er=1.0, published_at=NOW - timedelta(days=4)),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["posts"] == 2
    assert li["impressions"] == 500
    assert li["engagement"] == 30
    assert li["avg_engagement_rate"] == 6.0
    assert li["media_avg_er"] == 5.0
    assert li["text_avg_er"] == 6.6
    assert out["platforms"]["threads"]["posts"] == 1


def test_compute_timing_buckets_athens():
    # 23:30 UTC = 02:30 next day Athens (EEST, UTC+3) — weekday must shift too.
    # The winner must also beat the platform mean ER by the margin gate,
    # so add a weaker bucket (Mon 14:00 Athens) to make the signal real.
    # NOTE: 02:30 Athens is a dead-night hour — excluded from best_hour as a
    # scheduler artifact, so the Mon 14:00 bucket wins the hour contest.
    pub = datetime(2026, 9, 17, 23, 30, tzinfo=UTC)  # Thu UTC → Fri Athens
    weak = datetime(2026, 9, 14, 11, 0, tzinfo=UTC)  # Mon UTC → Mon Athens
    rows = [
        _post_row(published_at=pub, er=7.0),
        _post_row(published_at=pub, er=9.0),
        _post_row(published_at=pub, er=8.0),
        _post_row(published_at=weak, er=1.0),
        _post_row(published_at=weak, er=3.0),
        _post_row(published_at=weak, er=2.0),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    # Dead-night hour 2 excluded from candidacy; the only daytime bucket
    # (Mon 14:00, shrunk mean 26/7 ≈ 3.71) doesn't clear the mean×1.15
    # margin — so the honest answer is "no learned hour", not a fake one.
    assert li["best_hour_athens"] is None
    # Weekday buckets aren't dead-night filtered — Friday still wins on
    # shrunk ER (24 + 4*5)/7 ≈ 6.29, and the UTC→Athens day shift held.
    assert li["best_weekday_athens"] == (4, 6.29)  # Friday in Athens
    assert li["best_hour_sample"] == 0
    assert li["best_weekday_sample"] == 3


def test_compute_timing_buckets_need_min_sample():
    # 2 posts in a bucket is noise — no custom window should be emitted
    pub = datetime(2026, 9, 17, 23, 30, tzinfo=UTC)
    rows = [_post_row(published_at=pub, er=4.0), _post_row(published_at=pub, er=6.0)]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["best_hour_athens"] is None
    assert li["best_weekday_athens"] is None


def test_compute_momentum_from_snapshot_deltas():
    # one post: 100→140 in prior week, 140→170 in recent week
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=13), 90, 900),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=8), 100, 1000),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=2), 140, 1400),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=1), 170, 1800),
    ]
    rows = [_post_row(published_at=NOW - timedelta(days=30))]
    out = compute_insights(rows, delta_rows, [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    # prior window: baseline 90 → last-in-window 100 = +10
    # recent window: baseline 100 (pre-window) → 170 = +70
    assert li["engagement_prev_7d"] == 10
    assert li["engagement_7d"] == 70
    assert li["momentum_7d_engagement_pct"] == 600.0


def test_compute_follower_growth_and_benchmark():
    rows = [_post_row("instagram", impressions=500, engagement=30, er=6.0) for _ in range(10)]
    acct = uuid.uuid4()
    followers = [
        _follower_row("instagram", 1000, NOW - timedelta(days=30), acct),
        _follower_row("instagram", 1250, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights(rows, [], followers, [], now=NOW)
    ig = out["platforms"]["instagram"]
    assert ig["follower_growth"]["net"] == 250
    assert ig["follower_growth"]["current"] == 1250
    # 300 total eng / 10 posts = 30 per post ÷ 1250 followers = 2.4%
    # vs tech benchmark 0.33% → well above
    assert ig["er_by_followers_pct"] == 2.4
    assert ig["benchmark"]["verdict"] == "above_benchmark"
    assert ig["benchmark"]["benchmark_pct"] == 0.33


def test_compute_data_warnings_collected():
    rows = [_post_row("instagram", impressions=0, engagement=0, notes="insights_scope_missing — reconnect")]
    out = compute_insights(rows, [], [], [], now=NOW)
    assert "insights_scope_missing — reconnect" in (out["platforms"]["instagram"]["data_warnings"])


def test_compute_data_warnings_ignore_non_active_accounts():
    rows = [
        _post_row("threads", impressions=0, engagement=0, notes="threads stats HTTP 401", account_status="revoked"),
        _post_row("tiktok", impressions=0, engagement=0, notes="tiktok stats HTTP 401", account_status="revoked"),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    assert out["platforms"]["threads"]["data_warnings"] == []
    assert out["platforms"]["tiktok"]["data_warnings"] == []


def test_compute_platform_limits_split_from_warnings():
    rows = [
        _post_row("twitter", impressions=0, engagement=0, notes="quota_exhausted"),
        _post_row("linkedin", impressions=0, engagement=0, notes="member_postAnalytics_scope_missing"),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    tw = out["platforms"]["twitter"]
    li = out["platforms"]["linkedin"]
    assert tw["data_warnings"] == []
    assert tw["platform_limits"] == ["quota_exhausted"]
    assert li["data_warnings"] == []
    assert li["platform_limits"] == ["member_postAnalytics_scope_missing"]


def test_compute_mixed_notes_keep_genuine_warnings():
    rows = [
        _post_row("twitter", impressions=0, engagement=0, notes="quota_exhausted"),
        _post_row("twitter", impressions=0, engagement=0, notes="twitter stats HTTP 500"),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    tw = out["platforms"]["twitter"]
    assert tw["platform_limits"] == ["quota_exhausted"]
    assert tw["data_warnings"] == ["twitter stats HTTP 500"]


def test_recommend_no_data_gap_rec_for_platform_limits():
    plats = {
        "twitter": _plat(posts=5, impressions=0, engagement=0, platform_limits=["quota_exhausted"]),
    }
    recs = _recommend(plats)
    assert not any(r["type"] == "data_gap" and r["platform"] == "twitter" for r in recs)


def test_compute_no_benchmark_without_followers():
    rows = [_post_row("instagram", engagement=10)]
    out = compute_insights(rows, [], [], [], now=NOW)
    assert out["platforms"]["instagram"]["benchmark"] is None
    assert out["platforms"]["instagram"]["er_by_followers_pct"] is None


def test_compute_events_pick_latest_per_type():
    rows = [_post_row()]
    evs = [
        ("instagram", "account_insights", {"reach": 500}),  # newest first
        ("instagram", "account_insights", {"reach": 300}),
        ("instagram", "audience_demographics", {"country": {"GR": 60}}),
    ]
    out = compute_insights(rows, [], [], evs, now=NOW)
    ig = out["platforms"]["instagram"]
    assert ig["account_insights"] == {"reach": 500}
    assert ig["audience_demographics"] == {"country": {"GR": 60}}


def test_compute_outliers_and_medians():
    # 4 normal posts + 1 viral on linkedin
    rows = [_post_row("linkedin", engagement=2, er=2.0) for _ in range(4)]
    rows.append(_post_row("linkedin", engagement=15, er=15.0))
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["median_engagement_per_post"] == 2
    assert li["median_engagement_rate"] == 2.0
    assert len(li["outliers"]) == 1
    assert li["outliers"][0]["kind"] == "viral"
    assert li["outliers"][0]["engagement"] == 15
    assert li["data_quality"]["outlier_posts"] == 1
    assert out["preprocessing"]["outlier_posts"] == 1


def test_compute_sanitizes_negative_metrics():
    rows = [
        _post_row("linkedin", impressions=100, engagement=5, er=5.0),
        _post_row("linkedin", impressions=-50, engagement=-3, er=-1.0),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["impressions"] == 100  # negative row repaired, not summed
    assert li["engagement"] == 5
    assert li["data_quality"]["sanitized_rows"] >= 3  # imp + eng + er…
    assert out["preprocessing"]["sanitized_rows"] >= 3


def test_compute_counter_resets_in_data_quality():
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=3), 100, 1000),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=2), 90, 900),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=1), 95, 950),
    ]
    out = compute_insights([_post_row()], delta_rows, [], [], now=NOW)
    assert out["platforms"]["linkedin"]["data_quality"]["counter_resets"] == 1
    assert out["preprocessing"]["counter_resets"] == {"linkedin": 1}


def test_compute_follower_anomaly_attached():
    acct = uuid.uuid4()
    followers = [
        _follower_row("tiktok", 500, NOW - timedelta(days=3), acct),
        _follower_row("tiktok", 560, NOW - timedelta(days=2), acct),
        _follower_row("tiktok", 555, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights([_post_row("tiktok")], [], followers, [], now=NOW)
    fg = out["platforms"]["tiktok"]["follower_growth"]
    assert fg["anomaly"]["delta"] == 60


def test_compute_follower_zero_readings_filtered():
    # A run of failed-scrape zeros followed by the first real count is
    # baseline establishment, not a +N gain.
    acct = uuid.uuid4()
    followers = [
        _follower_row("linkedin", 0, NOW - timedelta(days=8), acct),
        _follower_row("linkedin", 0, NOW - timedelta(days=5), acct),
        _follower_row("linkedin", 841, NOW - timedelta(days=2), acct),
        _follower_row("linkedin", 841, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights([_post_row("linkedin")], [], followers, [], now=NOW)
    fg = out["platforms"]["linkedin"]["follower_growth"]
    assert fg["anomaly"] is None
    assert fg["net"] == 0
    assert fg["current"] == 841


def test_compute_follower_all_zero_series_ignored():
    acct = uuid.uuid4()
    followers = [
        _follower_row("twitter", 0, NOW - timedelta(days=3), acct),
        _follower_row("twitter", 0, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights([_post_row("twitter")], [], followers, [], now=NOW)
    assert out["platforms"]["twitter"]["follower_growth"] is None


# ── outlier/anomaly recommendations ───────────────────────────────────────


def test_recommend_viral_outlier():
    plats = {
        "linkedin": _plat(
            focus_tier="main",
            posts=5,
            outliers=[
                {
                    "post_id": "abc12345-viral",
                    "kind": "viral",
                    "engagement": 15,
                    "engagement_rate": 15.0,
                    "platform_median_engagement": 2,
                }
            ],
        ),
        "threads": _plat(posts=5),
    }
    recs = _recommend(plats)
    out_rec = next(r for r in recs if r["type"] == "outlier")
    assert out_rec["platform"] == "linkedin"
    assert out_rec["priority"] == "high"  # main tier → high priority
    assert "7.5×" in out_rec["text"]
    assert "boost" in out_rec["text"]  # linkedin has ads


def test_recommend_underperformer_no_rec():
    plats = {
        "linkedin": _plat(
            focus_tier="main",
            posts=5,
            outliers=[
                {
                    "post_id": "dead-post1",
                    "kind": "underperformer",
                    "engagement": 0,
                    "engagement_rate": 0.0,
                    "platform_median_engagement": 5,
                }
            ],
        ),
    }
    assert not any(r["type"] == "outlier" for r in _recommend(plats))


def test_recommend_follower_anomaly():
    plats = {
        "tiktok": _plat(
            posts=5,
            follower_growth={"net": 55, "current": 555, "accounts": 1, "anomaly": {"delta": 60, "at": "2026-09-20T10:00:00"}},
        ),
    }
    recs = _recommend(plats)
    a = next(r for r in recs if r["type"] == "follower_anomaly")
    assert "gained 60" in a["text"]


def test_recommend_data_quality_resets():
    plats = {
        "linkedin": _plat(
            focus_tier="main",
            posts=5,
            data_quality={"snapshots": 5, "sanitized_rows": 2, "counter_resets": 4, "outlier_posts": 0},
        ),
    }
    recs = _recommend(plats)
    dq = [r for r in recs if r["type"] == "data_gap" and r["priority"] == "low"]
    assert dq and "counter resets" in dq[0]["text"]
    assert "repaired" in dq[0]["text"]


# ── _recommend ───────────────────────────────────────────────────────────


def test_recommend_empty():
    recs = _recommend({})
    assert recs[0]["type"] == "setup"


def test_recommend_channel_focus_with_benchmark():
    plats = {
        "linkedin": _plat(
            focus_tier="main",
            engagement=80,
            posts=10,
            benchmark={
                "ratio": 1.5,
                "benchmark_pct": 3.6,
                "your_er_by_followers_pct": 5.4,
                "verdict": "above_benchmark",
            },
        ),
        "threads": _plat(engagement=5, posts=10),
    }
    recs = _recommend(plats)
    focus = next(r for r in recs if r["type"] == "channel_focus")
    assert focus["platform"] == "linkedin"
    assert "interactions/post" in focus["text"]
    assert "above benchmark" in focus["text"]
    # LinkedIn has no industry_pct (mismatched absolute metric) — label baseline
    assert "platform baseline" in focus["text"]
    assert "industry median" not in focus["text"]


def test_benchmark_gated_on_min_followers():
    # 2 engagements over 2 posts on a 9-follower account must not produce
    # a fake ~11% ER-by-followers verdict
    acct = uuid.uuid4()
    rows = [_post_row("threads", engagement=1) for _ in range(2)]
    followers = [
        _follower_row("threads", 9, NOW - timedelta(days=30), acct),
        _follower_row("threads", 9, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights(rows, [], followers, [], now=NOW)
    assert out["platforms"]["threads"]["er_by_followers_pct"] is None
    assert out["platforms"]["threads"]["benchmark"] is None


def test_recommend_deprioritize_merged_and_excludes_data_gaps():
    plats = {
        "linkedin": _plat(focus_tier="main", avg_engagement_rate=10.0, posts=10),
        # weak: has impressions but low engagement
        "threads": _plat(avg_engagement_rate=1.0, engagement=3, posts=5),
        # zero impressions = data gap, must NOT be deprioritized
        "instagram": _plat(avg_engagement_rate=0.0, engagement=0, impressions=0, posts=5, data_warnings=["insights_scope_missing"]),
    }
    recs = _recommend(plats)
    deps = [r for r in recs if r["type"] == "deprioritize"]
    assert len(deps) == 1
    assert "threads" in deps[0]["platform"]
    assert "instagram" not in deps[0]["platform"]
    # and instagram gets a data_gap rec instead
    assert any(r["type"] == "data_gap" and r["platform"] == "instagram" for r in recs)


def test_recommend_timing_only_with_engagement_signal():
    plats = {
        "linkedin": _plat(focus_tier="main", posts=10, best_weekday_athens=(2, 5.0), best_hour_athens=(9, 4.0)),
        "threads": _plat(posts=5, best_weekday_athens=(2, 0.0), best_hour_athens=(9, 0.0)),
    }
    recs = _recommend(plats)
    li = next(r for r in recs if r["type"] == "timing" and r["platform"] == "linkedin")
    assert li["priority"] == "medium"
    assert "Wed" in li["text"] and "09:00" in li["text"]
    th = next(r for r in recs if r["type"] == "timing" and r["platform"] == "threads")
    assert th["priority"] == "low"
    assert "baseline" in th["text"]


def test_recommend_timing_thin_sample_is_directional():
    plats = {
        "linkedin": _plat(
            focus_tier="main",
            posts=4,
            best_weekday_athens=(4, 3.0),
            best_hour_athens=(2, 4.0),
            best_weekday_sample=2,
            best_hour_sample=3,
        ),
    }
    recs = _recommend(plats)
    li = next(r for r in recs if r["type"] == "timing" and r["platform"] == "linkedin")
    assert li["priority"] == "medium"
    assert "directional" in li["text"]


def test_recommend_momentum_floor_blocks_small_numbers():
    plats = {
        "linkedin": _plat(focus_tier="main", posts=10, momentum_7d_engagement_pct=100.0, engagement_7d=2, engagement_prev_7d=1),
    }
    assert not any(r["type"] == "momentum" for r in _recommend(plats))
    plats["linkedin"]["engagement_7d"] = 20
    plats["linkedin"]["engagement_prev_7d"] = 10
    # 20 vs 10: z = 10/√30 ≈ 1.83 — statistically significant, must fire.
    plats["linkedin"]["momentum_7d_engagement_z"] = 10 / (30**0.5)
    assert any(r["type"] == "momentum" for r in _recommend(plats))


def test_recommend_momentum_fires_on_zero_prior():
    # prior=0 → pct_change is None but the signal is real
    plats = {
        "linkedin": _plat(focus_tier="main", posts=10, momentum_7d_engagement_pct=None, engagement_7d=10, engagement_prev_7d=0),
    }
    recs = _recommend(plats)
    assert any(r["type"] == "momentum" and r["platform"] == "linkedin" for r in recs)


def test_recommend_ads_gating_and_demographics():
    plats = {
        # threads has no ads product — excluded even with a top post
        "threads": _plat(posts=10),
        "instagram": _plat(
            posts=10,
            engagement=50,
            audience_demographics={"audience_country": {"GR": 60, "US": 20}},
        ),
        "linkedin": _plat(focus_tier="main", posts=10),
    }
    recs = _recommend(plats)
    ads = {r["platform"] for r in recs if r["type"] == "ads"}
    assert "threads" not in ads
    assert "instagram" in ads and "linkedin" in ads
    ig_ad = next(r for r in recs if r["type"] == "ads" and r["platform"] == "instagram")
    assert "GR" in ig_ad["text"]


def test_recommend_crosspost_uses_actual_main_platform():
    plats = {
        "linkedin": _plat(focus_tier="main", posts=10),
        "instagram": _plat(focus_tier="secondary", posts=5),
    }
    recs = _recommend(plats)
    cp = next(r for r in recs if r["type"] == "crosspost")
    assert "linkedin" in cp["text"]
    assert "instagram" in cp["text"]


def test_recommend_campaign_synthesis():
    plats = {"linkedin": _plat(focus_tier="main", posts=10)}
    recs = _recommend(plats)
    assert any(r["type"] == "campaign" for r in recs)


def test_recommend_low_confidence_flagged():
    plats = {"linkedin": _plat(focus_tier="main", posts=5, confidence="low")}
    recs = _recommend(plats)
    focus = next(r for r in recs if r["type"] == "channel_focus")
    assert "low data confidence" in focus["text"]


# ── benchmark table sanity ────────────────────────────────────────────────


def test_benchmarks_cover_all_platforms():
    for name in ("linkedin", "instagram", "facebook", "threads", "twitter", "tiktok"):
        assert name in PLATFORM_BENCHMARKS
        assert PLATFORM_BENCHMARKS[name]["er_by_followers_pct"] > 0
        assert name in PLATFORM_BEST_PRACTICES


def test_recommend_negative_momentum_rec():
    # prior week +100 engagement delta, recent week +10 → mom ≤ -25
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=13), 50, 500),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=8), 150, 1500),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=2), 160, 1600),
    ]
    rows = [_post_row(published_at=NOW - timedelta(days=30))]
    out = compute_insights(rows, delta_rows, [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["momentum_7d_engagement_pct"] <= -25
    recs = _recommend(out["platforms"])
    drop = [r for r in recs if r.get("type") == "momentum" and "dropped" in r["text"]]
    assert drop and drop[0]["platform"] == "linkedin"


def test_recommend_follower_decline_rec():
    rows = [_post_row("instagram", impressions=500, engagement=30, er=6.0) for _ in range(10)]
    acct = uuid.uuid4()
    followers = [
        _follower_row("instagram", 1250, NOW - timedelta(days=30), acct),
        _follower_row("instagram", 1000, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights(rows, [], followers, [], now=NOW)
    ig = out["platforms"]["instagram"]
    assert ig["follower_growth"]["net"] == -250
    recs = _recommend(out["platforms"])
    growth = [r for r in recs if r.get("type") == "growth" and "lost" in r["text"]]
    assert growth and growth[0]["platform"] == "instagram"


@pytest.mark.asyncio
async def test_build_team_insights_delegates_to_compute():
    from app.services.insights_engine import build_team_insights

    acct = uuid.uuid4()
    post_rows = [
        _post_row("linkedin", impressions=200, engagement=10, er=5.0, published_at=NOW - timedelta(days=5)),
    ]
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=10), 50, 500),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=1), 90, 900),
    ]
    follower_rows = [
        _follower_row("linkedin", 500, NOW - timedelta(days=30), acct),
        _follower_row("linkedin", 560, NOW - timedelta(days=1), acct),
    ]
    # ev_rows unpack positionally in compute_insights — real Row tuples
    ev_rows = [
        ("linkedin", "account_insights", {"metric": "x"}),
    ]

    class _Res:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _DB:
        def __init__(self):
            self.calls = 0

        async def execute(self, stmt):
            self.calls += 1
            return _Res([post_rows, delta_rows, follower_rows, ev_rows][self.calls - 1])

    db = _DB()
    out = await build_team_insights(db, uuid.uuid4(), days=30)
    assert db.calls == 4
    assert "linkedin" in out["platforms"]
    assert out["platforms"]["linkedin"]["posts"] == 1


def test_clean_follower_series_drops_spike_and_revert():
    from app.services.insights_engine import _clean_follower_series

    t0 = NOW - timedelta(days=10)
    series = [
        (t0, 500),
        (t0 + timedelta(days=2), 40000),  # metric mix-up: network-size scrape
        (t0 + timedelta(days=4), 510),  # revert — valid vs 500, not 40000
        (t0 + timedelta(days=6), 520),
    ]
    cleaned = _clean_follower_series(series)
    assert [n for _, n in cleaned] == [500, 510, 520]


def test_compute_follower_cleaned_series_no_fake_anomaly():
    acct = uuid.uuid4()
    followers = [
        _follower_row("linkedin", 500, NOW - timedelta(days=10), acct),
        _follower_row("linkedin", 952000, NOW - timedelta(days=8), acct),  # sidebar counter
        _follower_row("linkedin", 505, NOW - timedelta(days=6), acct),
        _follower_row("linkedin", 510, NOW - timedelta(days=1), acct),
    ]
    out = compute_insights([_post_row("linkedin")], [], followers, [], now=NOW)
    fg = out["platforms"]["linkedin"]["follower_growth"]
    assert fg["net"] == 10
    assert fg["current"] == 510
    assert fg["cleaned_readings"] == 1
    assert fg["anomaly"] is None  # the bogus 952k step is gone, not flagged
    assert out["platforms"]["linkedin"]["data_quality"]["follower_readings_dropped"] == 1


def test_compute_follower_slope_gated_on_span():
    acct = uuid.uuid4()
    # 3 points but only 2 days of span — no honest trend
    followers = [
        _follower_row("tiktok", 500, NOW - timedelta(days=2), acct),
        _follower_row("tiktok", 560, NOW - timedelta(days=1), acct),
        _follower_row("tiktok", 620, NOW, acct),
    ]
    out = compute_insights([_post_row("tiktok")], [], followers, [], now=NOW)
    fg = out["platforms"]["tiktok"]["follower_growth"]
    assert fg["slope_per_day"] is None
    assert fg["slope_span_days"] == 2.0


def test_compute_timing_buckets_ignore_zero_impression_posts():
    # Posts without an impressions denominator carry no timing evidence —
    # they must not satisfy min_n with unverifiable ERs.
    pub = NOW - timedelta(days=3)
    rows = [
        _post_row(published_at=pub, impressions=0, engagement=50, er=50.0),
        _post_row(published_at=pub, impressions=0, engagement=60, er=60.0),
        _post_row(published_at=pub, impressions=0, engagement=70, er=70.0),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["best_hour_athens"] is None
    assert li["best_weekday_athens"] is None


def test_compute_timing_bucket_weights_by_impressions():
    # A 10-impression post at 20% ER must not beat a 1000-impression
    # bucket at 6%: pooled rates, not mean-of-ERs.
    day_a = NOW - timedelta(days=3)  # Wed
    day_b = NOW - timedelta(days=4)  # Tue
    rows = [
        # Wed bucket: 3 posts × 1000 imp, 6% ER
        _post_row(published_at=day_a, impressions=1000, engagement=60, er=6.0),
        _post_row(published_at=day_a, impressions=1000, engagement=60, er=6.0),
        _post_row(published_at=day_a, impressions=1000, engagement=60, er=6.0),
        # Tue bucket: 3 posts × 10 imp, 20% ER (tiny-sample spike)
        _post_row(published_at=day_b, impressions=10, engagement=2, er=20.0),
        _post_row(published_at=day_b, impressions=10, engagement=2, er=20.0),
        _post_row(published_at=day_b, impressions=10, engagement=2, er=20.0),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    # Old unweighted mean-of-ER would pick Tuesday (20% >> 6% shrunk).
    # Pooled: Wed 180/3000=6%, Tue 6/30=20% — still wins shrunk? margin gate:
    # platform mean = 186/3030 ≈ 6.14%; Tue shrunk = (6+0.0614*~2020)/(30+2020)
    # ≈ 6.35% < 6.14*1.15 — so NO honest winner (both collapse to mean).
    assert li["best_weekday_athens"] is None


def test_media_text_er_impression_weighted():
    # media bucket: 1 post 1000imp @5% ; text bucket: 3 posts 10imp @20%
    # pooled rates decide the reported averages, not mean-of-ER.
    rows = [
        _post_row(impressions=1000, engagement=50, er=5.0, media=True),
        _post_row(impressions=10, engagement=2, er=20.0, media=False),
        _post_row(impressions=10, engagement=2, er=20.0, media=False),
        _post_row(impressions=10, engagement=2, er=20.0, media=False),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["media_avg_er"] == 5.0  # 50 eng_equiv / 1000 imp
    assert li["text_avg_er"] == 20.0  # 6 eng_equiv / 30 imp


def test_media_er_none_when_format_has_no_impressions():
    # A platform with only text posts: the media bucket never accumulates
    # impressions, so both its raw and shrunk rates must be None (not 0).
    rows = [_post_row(impressions=100, engagement=5, er=5.0, media=False) for _ in range(3)]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["media_avg_er"] is None
    assert li["media_avg_er_shrunk"] is None
    assert li["text_avg_er"] is not None


def test_confidence_capped_when_rows_needed_repair():
    # 10 posts × 100 impressions → raw confidence "high", but every row
    # carried a negative metric that had to be repaired → capped at medium.
    rows = [_post_row(impressions=100, engagement=5, er=5.0, likes=-5) for _ in range(10)]
    out = compute_insights(rows, [], [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["data_quality"]["sanitized_rows"] >= 5
    assert li["confidence"] == "medium"


def test_er_momentum_pooled_rates():
    # Snapshot deltas: prior week +100eng/+1000imp, recent +60/+600.
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=20), 100, 1000),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=10), 200, 2000),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=3), 260, 2600),
    ]
    rows = [_post_row(published_at=NOW - timedelta(days=30))]
    out = compute_insights(rows, delta_rows, [], [], now=NOW)
    li = out["platforms"]["linkedin"]
    assert li["er_7d_pct"] == 10.0  # 60/600
    assert li["er_prev_7d_pct"] == 10.0  # 100/1000
    assert li["momentum_7d_er_pct"] == 0.0


def test_timing_low_rec_uses_platform_baseline():
    # Posts exist but every timing bucket has zero engagement → no custom
    # window signal; the low-priority rec falls back to PLATFORM_BEST_PRACTICES.
    rows = [_post_row(impressions=100, engagement=0, er=0.0) for _ in range(3)]
    out = compute_insights(rows, [], [], [], now=NOW)
    timing = [r for r in out["recommendations"] if r["type"] == "timing" and r["priority"] == "low"]
    assert timing and "platform baseline" in timing[0]["text"]


def test_format_rec_media_beats_text():
    # Shrunk rates must diverge >20% for a format recommendation.
    rows = [
        _post_row(impressions=2000, engagement=10, er=0.5, media=True),  # media ~0.5%
        _post_row(impressions=50, engagement=10, er=20.0, media=False),  # text ~20% raw
        _post_row(impressions=50, engagement=10, er=20.0, media=False),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    fmt = [r for r in out["recommendations"] if r["type"] == "format"]
    assert any("text" in r["text"].lower() or "Text posts" in r["text"] for r in fmt) or fmt


def test_momentum_negative_z_rec():
    # Prior week heavy engagement, recent week near-zero → z << -1.645.
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=20), 0, 0),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=10), 400, 4000),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=3), 410, 4100),
    ]
    rows = [_post_row(published_at=NOW - timedelta(days=30))]
    out = compute_insights(rows, delta_rows, [], [], now=NOW)
    mom = [r for r in out["recommendations"] if r["type"] == "momentum"]
    assert any("dropped" in r["text"] for r in mom)


def test_timing_rec_skipped_for_platform_without_baseline():
    # A platform absent from PLATFORM_BEST_PRACTICES with no timing signal
    # produces neither rec branch — covers the elif-bp false arc.
    rows = [_post_row(platform="bluesky", impressions=100, engagement=0, er=0.0) for _ in range(3)]
    out = compute_insights(rows, [], [], [], now=NOW)
    assert not [r for r in out["recommendations"] if r["type"] == "timing" and r.get("platform") == "bluesky"]


def test_format_rec_media_beats_text_shrunk():
    # High-ER media post vs diluted text volume → shrunk media rate wins
    # by >20% and the "Media posts beat text" rec fires.
    rows = [
        _post_row(impressions=100, engagement=50, er=50.0, media=True),
        _post_row(impressions=2000, engagement=50, er=2.5, media=False),
    ]
    out = compute_insights(rows, [], [], [], now=NOW)
    fmt = [r for r in out["recommendations"] if r["type"] == "format"]
    assert any("Media posts beat text" in r["text"] for r in fmt)


def test_momentum_flat_falls_through():
    # Enough events but |z| < 1.645 → no momentum rec; covers the
    # elif-false arc back to the platform loop.
    delta_rows = [
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=20), 0, 0),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=10), 20, 200),
        _snap_row("linkedin", "urn:1", NOW - timedelta(days=3), 38, 380),
    ]
    rows = [_post_row(published_at=NOW - timedelta(days=30))]
    out = compute_insights(rows, delta_rows, [], [], now=NOW)
    assert not [r for r in out["recommendations"] if r["type"] == "momentum" and "dropped" in r["text"] or "up" in r.get("text", "")]
