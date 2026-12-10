"""Unit tests for the rotating-hours engagement daily summary."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.email_digest as email_digest
import app.services.report_dedupe as report_dedupe
from app.worker.tasks import engagement_report as er

NOW = datetime(2026, 12, 10, 23, 50, tzinfo=UTC)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalars(self):
        return self


class _DB:
    def __init__(self, results):
        self._results = list(results)

    async def execute(self, _stmt):
        return self._results.pop(0)


class _ACM:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *_exc):
        return False


def _use_db(monkeypatch, db):
    monkeypatch.setattr(er, "task_session", lambda: _ACM(db))


def _report_db(action_rows, candidate_rows, watcher_rows):
    return _DB([_Result(action_rows), _Result(candidate_rows), _Result(watcher_rows)])


def test_today_slots_celery_covers_every_lane():
    slots = er._today_slots_celery(NOW)

    assert set(slots) == {name for name, *_ in er.CELERY_LANES}
    assert all(slots[name] for name in slots)
    assert all(len(part) == 5 and part[2] == ":" for parts in slots.values() for part in parts)


def test_today_slots_cron_is_deterministic_and_in_window():
    first = er._today_slots_cron(NOW)
    second = er._today_slots_cron(NOW)

    assert first == second
    assert set(first) == {name for name, *_ in er.CRON_LANES}
    for name, nruns, ws, we, minute, _label in er.CRON_LANES:
        parts = first[name]
        assert len(parts) == nruns
        assert len(set(parts)) == nruns
        for part in parts:
            hour, got_minute = map(int, part.split(":"))
            assert ws <= hour <= we
            assert got_minute == minute


def test_fmt_slots_empty_and_nonempty():
    assert er._fmt_slots([]) == "—"
    assert er._fmt_slots(["08:30", "14:30"]) == "08:30, 14:30"


@pytest.mark.asyncio
async def test_build_report_with_actions_candidates_and_watcher(monkeypatch):
    watcher = SimpleNamespace(
        name="engagement-tiers",
        status="ok",
        last_finished_at="2026-12-10T20:30:00+02:00",
        consecutive_failures=0,
    )
    _use_db(
        monkeypatch,
        _report_db(
            [
                ("linkedin", "like", "acted", 3),
                ("linkedin", "comment", "failed", 1),
                ("tiktok", "follow", "done", 2),
            ],
            [("linkedin", 7), ("tiktok", 4)],
            [watcher],
        ),
    )

    subject, body = await er._build_report(NOW)

    assert subject == "Engagement daily summary — 2026-12-10 (5 acts)"
    assert "TOTAL acted=5 failed=1" in body
    assert "linkedin: comment:failed=1, like:acted=3" in body
    assert "tiktok: follow:done=2" in body
    assert "linkedin: 7" in body
    assert "✓ celery engagement-tiers" in body


@pytest.mark.asyncio
async def test_build_report_empty_sections(monkeypatch):
    _use_db(monkeypatch, _report_db([], [], []))

    subject, body = await er._build_report(NOW)

    assert subject == "Engagement daily summary — 2026-12-10 (0 acts)"
    assert "Acts executed (24h):\n  none recorded" in body
    assert "Candidates ingested (24h):\n  none recorded" in body
    assert "TOTAL acted=0 failed=0" in body
    assert "never ?" in body


def _patch_report_imports(monkeypatch, *, claimed=True, send_error=None):
    redis = object()
    release = []
    monkeypatch.setattr(er, "_build_report", AsyncMock(return_value=("subject", "body")))
    monkeypatch.setattr(report_dedupe, "redis_client", lambda: redis)
    monkeypatch.setattr(report_dedupe, "claim_report_send", lambda *_args: claimed)
    monkeypatch.setattr(
        report_dedupe,
        "release_report_send",
        lambda *_args: release.append(_args),
    )
    send = AsyncMock(side_effect=send_error)
    monkeypatch.setattr(email_digest, "send_email", send)
    return send, release, redis


@pytest.mark.asyncio
async def test_run_dry_returns_body_without_claiming(monkeypatch):
    monkeypatch.setattr(er, "_build_report", AsyncMock(return_value=("subject", "body")))

    out = await er._run(send=False)

    assert out == {"subject": "subject", "sent": False, "body": "body"}


@pytest.mark.asyncio
async def test_run_send_success(monkeypatch):
    send, _release, _redis = _patch_report_imports(monkeypatch)

    out = await er._run(send=True)

    assert out == {"subject": "subject", "sent": True}
    send.assert_awaited_once_with(subject="subject", text_body="body", category="digest")


@pytest.mark.asyncio
async def test_run_send_already_claimed(monkeypatch):
    send, _release, _redis = _patch_report_imports(monkeypatch, claimed=False)

    out = await er._run(send=True)

    assert out["skipped"] == "already-sent-today"
    assert out["sent"] is False
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_send_failure_releases_claim(monkeypatch):
    send, release, redis = _patch_report_imports(monkeypatch, send_error=RuntimeError("smtp down"))

    with pytest.raises(RuntimeError, match="smtp down"):
        await er._run(send=True)

    send.assert_awaited_once()
    assert release == [(redis, "engagement_daily", "owner")]


def test_shared_task_success(monkeypatch):
    monkeypatch.setattr(er, "_run", lambda send: {"send": send})
    monkeypatch.setattr(er, "run_async", lambda value: {"ran": value})

    assert er.run_engagement_daily_summary(send=False) == {"ran": {"send": False}}


def test_shared_task_logs_and_reraises(monkeypatch):
    monkeypatch.setattr(er, "_run", lambda send: object())

    def raise_boom(_value):
        raise RuntimeError("boom")

    monkeypatch.setattr(er, "run_async", raise_boom)
    with pytest.raises(RuntimeError, match="boom"):
        er.run_engagement_daily_summary()
