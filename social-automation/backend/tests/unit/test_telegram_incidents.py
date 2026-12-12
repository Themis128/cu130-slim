"""telegram_incidents._classify skip rules — self-feed and GitHub relay."""

from app.worker.tasks.telegram_incidents import _classify


def test_agent_alert_post_is_skipped():
    text = "[ops-agent/critical] [ops] cloudless\n:warning: Worker task failed `app.worker.tasks.x.y`\n```the database system is starting up```"
    assert _classify("critical", text) is None


def test_severity_prefixed_agent_alert_post_is_skipped():
    """Regression: production control-plane posts start with [P1]/[P2], so
    anchoring the self-feed guard at `[ops-agent/` let them re-ingest."""
    text = "[P1] [ops-agent/critical] :warning: Worker task failed `app.worker.tasks.x.y`\n```[Errno -2] Name or service not known```"
    assert _classify("critical", text) is None


def test_eng_brain_delegation_notice_is_skipped():
    text = "[critical] cloudless\n🧠 eng-brain delegated #3726: Worker task failed `app.worker.tasks.x.y`"
    assert _classify("critical", text) is None


def test_gh_relay_pr_comment_is_skipped():
    text = (
        "[Themis128/cu130-slim] fix(publish): routing (PR #2440)\n"
        "@devin-ai-integration[bot] commented\n"
        "## [Codecov](https://app.codecov.io) Report :white_check_mark:"
    )
    assert _classify("critical", text) is None


def test_gh_relay_run_failure_classifies():
    text = "[Themis128/www] Run failed: Security - main (5ba73ec)"
    out = _classify("critical", text)
    assert out is not None


def test_worker_failure_still_classifies():
    text = "[ops] cloudless\n:warning: Worker task failed `app.worker.tasks.publish_retry.run_publish_retry_sweep`\n```the database system is starting up```"
    out = _classify("critical", text)
    assert out is not None
    assert out[0] == "infra_alert"


def test_recovered_post_is_skipped():
    text = "Worker task failed `x.y` — RECOVERED, all healthy again"
    assert _classify("critical", text) is None


def test_substring_false_positives_are_skipped():
    # @TelegramTips forwards: "download"/"zoom"/"room" contain the incident
    # needles "down"/"oom" — word-boundary matching must not classify them.
    for text in (
        "Pinch to Zoom Media. Instantly expand photos and videos in chats",
        "Download Manager. Control your media and file downloads",
        "Autoplaying videos and auto-download settings",
        "Storage Usage. Telegram needs zero extra space — make room",
    ):
        assert _classify("ops", text) is None, text


def test_real_oom_still_classifies():
    for text in ("container OOMKilled", "worker hit OOM", "oom kill detected"):
        out = _classify("ops", text)
        assert out is not None and out[0] == "oom_kill", text


def test_content_channels_in_skip_set():
    # telegram-tips forwards + technology-news relay produced ~19 false
    # infra_alert incidents on 2026-11-28 — they are content channels and
    # must be skipped at channel level before any post classifies.
    from app.worker.tasks.telegram_incidents import _SKIP_CHANNELS

    assert {"telegram-tips", "technology-news"} <= _SKIP_CHANNELS


def test_tips_post_no_longer_classifies_but_channel_gate_is_the_guard():
    # The tips posts themselves DO match incident needles ("alerts") — the
    # protection is the channel skip, not the regex, so this test documents
    # that _classify alone is expected to classify a tips-shaped text and the
    # channel gate in _run is what filters them.
    text = "Live Location Alerts. When you and another user are both sharing Live Locations"
    assert _classify("telegram-tips", text) is not None
