"""Coverage for the funnel_reports durable outbox + exec-digest Slack path.

_outbox_write/_outbox_drain backstop the dedupe requeue when the broker
itself (Redis) is down; _run_report's Slack hop mirrors the exec digest to
the ops room. Both were coverage-gate misses on master.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock


def _task():
    from app.worker.tasks import funnel_reports as T

    return T


# ── _outbox_write ─────────────────────────────────────────────────────────


def test_outbox_write_persists_record(tmp_path, monkeypatch):
    T = _task()
    monkeypatch.setattr(T, "_OUTBOX_DIR", str(tmp_path))

    T._outbox_write("lead_pulse", True, 2)

    out = tmp_path / "lead_pulse.json"
    assert json.loads(out.read_text()) == {
        "key": "lead_pulse",
        "send": True,
        "retries": 2,
    }
    assert not list(tmp_path.glob("*.tmp"))


def test_outbox_write_failure_is_silent(tmp_path, monkeypatch):
    T = _task()
    monkeypatch.setattr(T, "_OUTBOX_DIR", str(tmp_path))

    import os

    monkeypatch.setattr(
        os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(OSError("ro"))
    )

    T._outbox_write("lead_pulse", True, 0)  # must not raise
    assert not list(tmp_path.iterdir())


# ── _outbox_drain ─────────────────────────────────────────────────────────


def test_outbox_drain_requeues_valid_record(tmp_path, monkeypatch):
    T = _task()
    monkeypatch.setattr(T, "_OUTBOX_DIR", str(tmp_path))
    sent = []
    monkeypatch.setattr(
        T.celery_app, "send_task", lambda name, **kw: sent.append((name, kw))
    )

    (tmp_path / "lead_pulse.json").write_text(
        json.dumps({"key": "lead_pulse", "send": True, "retries": 1})
    )

    T._outbox_drain()

    assert sent == [
        (
            "app.worker.tasks.funnel_reports.run_lead_pulse",
            {
                "kwargs": {"send": True, "_dedupe_retries": 2},
                "countdown": T._DEDUPE_RETRY_COUNTDOWN,
            },
        )
    ]
    assert not (tmp_path / "lead_pulse.json").exists()


def test_outbox_drain_prunes_unknown_and_exhausted(tmp_path, monkeypatch):
    T = _task()
    monkeypatch.setattr(T, "_OUTBOX_DIR", str(tmp_path))
    sent = []
    monkeypatch.setattr(
        T.celery_app, "send_task", lambda name, **kw: sent.append(name)
    )

    (tmp_path / "bogus.json").write_text(
        json.dumps({"key": "bogus", "send": False, "retries": 0})
    )
    (tmp_path / "spent.json").write_text(
        json.dumps({"key": "exec_digest", "send": False, "retries": 999})
    )
    (tmp_path / "corrupt.json").write_text("{not-json")

    T._outbox_drain()

    assert sent == []
    assert (tmp_path / "corrupt.json").exists()  # unparsed records stay
    assert not (tmp_path / "bogus.json").exists()
    assert not (tmp_path / "spent.json").exists()


def test_outbox_drain_broker_still_down_keeps_record(tmp_path, monkeypatch):
    T = _task()
    monkeypatch.setattr(T, "_OUTBOX_DIR", str(tmp_path))
    monkeypatch.setattr(
        T.celery_app,
        "send_task",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("broker down")),
    )

    (tmp_path / "lead_pulse.json").write_text(
        json.dumps({"key": "lead_pulse", "send": False, "retries": 0})
    )

    T._outbox_drain()

    assert (tmp_path / "lead_pulse.json").exists()


# ── _run_report Slack mirror path ─────────────────────────────────────────


def test_run_report_exec_digest_mirrors_to_slack(monkeypatch):
    T = _task()

    report = SimpleNamespace(
        emailed=True,
        email_error=None,
        sections=[1, 2, 3],
        to_text=lambda: "digest body",
    )
    builder = AsyncMock(return_value=report)
    sender = AsyncMock(return_value=report)

    import app.services.funnel_reports as S

    monkeypatch.setattr(S, "BUILDERS", {"exec_digest": builder})
    monkeypatch.setattr(S, "_send", sender)

    import app.services.nextcloud_export as NC

    monkeypatch.setattr(NC, "nextcloud_export_enabled", lambda: False)

    import app.services.slack_notifications as SN

    slack = AsyncMock()
    tg = AsyncMock()
    monkeypatch.setattr(SN, "post_digest_text_to_slack", slack)
    monkeypatch.setattr(SN, "send_telegram_alert", tg)

    out = asyncio.run(T._run_report("exec_digest", True))

    builder.assert_awaited_once()
    sender.assert_awaited_once_with(report)
    slack.assert_awaited_once_with("digest body")
    tg.assert_awaited_once_with("funnel", "digest body")
    assert out == {
        "report": "exec_digest",
        "emailed": True,
        "email_error": None,
        "sections": 3,
    }
