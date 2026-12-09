"""Unit tests for the Talk anomaly alerter pure cores."""

from app.services.talk_anomaly_alerter import _signature, render_alert


def test_render_engagement_spike():
    out = render_alert({
        "kind": "engagement_failure_spike",
        "platform": "linkedin",
        "action": "like",
        "last_hour": 14,
        "baseline_hourly": 0.6,
    })
    assert "linkedin like failures spiking" in out
    assert "last hour: 14 failed" in out
    assert "baseline: 0.6/hour" in out
    assert "social.cloudless.gr/analytics?platform=linkedin" in out


def test_render_publish_burst():
    out = render_alert({"kind": "publish_failure_burst", "last_hour": 5})
    assert "publish failures spiking" in out
    assert "last hour: 5 posts failed" in out
    assert "/posts?status=failed" in out


def test_render_unknown_kind_falls_back():
    assert render_alert({"kind": "mystery"}) == "Anomaly: mystery"


def test_signature_stable_and_kind_scoped():
    a = {"kind": "engagement_failure_spike", "platform": "linkedin", "action": "like"}
    b = {"kind": "engagement_failure_spike", "platform": "linkedin", "action": "like"}
    c = {"kind": "publish_failure_burst"}
    assert _signature(a) == _signature(b)
    assert _signature(a) != _signature(c)
    assert len(_signature(a)) == 16
