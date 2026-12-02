"""Tests for recurring-posts and notebook-report celery tasks.

DB sessions, notebook runner, and email sender are faked at boundaries;
the recurrence math, clone bookkeeping, and manifest delivery are real.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.models.content import RecurrencePattern
from app.worker.tasks import notebook_reports as NR
from app.worker.tasks import recurring as RC

# ── recurring._next_recurrence_dt ────────────────────────────────────


def test_next_recurrence_dt():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert (RC._next_recurrence_dt(RecurrencePattern.DAILY, 2, base) - base).days == 2
    assert (RC._next_recurrence_dt(RecurrencePattern.WEEKLY, 1, base) - base).days == 7
    assert (RC._next_recurrence_dt(RecurrencePattern.MONTHLY, 1, base) - base).days == 30
    assert RC._next_recurrence_dt(RecurrencePattern.NONE, 5, base) == base


# ── recurring._process_recurring_posts_async ─────────────────────────


class _Res:
    def __init__(self, all_=None):
        self._all = all_ or []

    def scalars(self):
        return self

    def all(self):
        return self._all


class _DB:
    def __init__(self, posts, targets_by_post=None, fail_on=None):
        self.posts = posts
        self.targets_by_post = targets_by_post or {}
        self.added = []
        self.commits = 0
        self.rollbacks = 0
        self._q = list(posts)
        self._fail_on = fail_on

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt):
        # First call = post query; subsequent = target queries per post
        if self._q is not None:
            posts, self._q = self._q, None
            return _Res(posts)
        return _Res(self.targets_by_post.pop(0) if self.targets_by_post else [])

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        # simulate id assignment
        for o in self.added:
            if getattr(o, "id", None) is None:
                try:
                    o.id = uuid.uuid4()
                except Exception:
                    pass

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _parent(**kw):
    base = dict(
        id=uuid.uuid4(),
        team_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status=None,
        content_text="hi",
        media_ids=["m1"],
        platform_specific={},
        hashtags=["a"],
        mention_accounts=[],
        link_url=None,
        music_asset_id=None,
        pillar_id=None,
        content_brief_id=None,
        is_recurring=True,
        recurrence_pattern=RecurrencePattern.WEEKLY,
        recurrence_interval=1,
        recurrence_count=0,
        recurrence_max=0,
        next_recurrence_at=datetime.now(UTC),
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_recurring_clones_due_post(monkeypatch):
    parent = _parent()
    target = SimpleNamespace(post_id=parent.id, social_account_id=uuid.uuid4())
    db = _DB([parent], targets_by_post=[[target]])
    monkeypatch.setattr(RC, "_worker_db", lambda: db)

    out = await RC._process_recurring_posts_async()
    assert out["cloned"] == 1 and out["skipped"] == 0 and not out["errors"]
    # clone + 1 target + 1 queue entry added
    assert len(db.added) == 3
    assert parent.recurrence_count == 1
    assert parent.next_recurrence_at is not None
    assert db.commits == 1


@pytest.mark.asyncio
async def test_recurring_skips_maxed_post(monkeypatch):
    parent = _parent(recurrence_count=5, recurrence_max=5)
    db = _DB([parent])
    monkeypatch.setattr(RC, "_worker_db", lambda: db)

    out = await RC._process_recurring_posts_async()
    assert out["skipped"] == 1 and out["cloned"] == 0
    assert parent.is_recurring is False
    assert parent.next_recurrence_at is None
    assert not db.added  # nothing cloned


@pytest.mark.asyncio
async def test_recurring_error_rolls_back(monkeypatch):
    parent = _parent()

    class _ExplodingDB(_DB):
        async def commit(self):
            raise RuntimeError("db gone")

    db = _ExplodingDB([parent], targets_by_post=[[]])
    monkeypatch.setattr(RC, "_worker_db", lambda: db)

    out = await RC._process_recurring_posts_async()
    assert out["cloned"] == 0
    assert out["errors"] == [str(parent.id)]
    assert db.rollbacks == 1


def test_recurring_task_wrapper(monkeypatch):
    monkeypatch.setattr(RC, "run_async", lambda c: (c.close(), {"cloned": 1})[1])
    assert RC.process_recurring_posts() == {"cloned": 1}


# ── notebook_reports ────────────────────────────────────────────────


def _manifest(tmp_path: Path, **kw):
    html = tmp_path / "r.html"
    txt = tmp_path / "r.txt"
    html.write_text("<b>x</b>")
    txt.write_text("x")
    m = {"subject": "S", "html_file": "r.html", "text_file": "r.txt"}
    m.update(kw)
    return m, tmp_path


class _NullRedis:
    """In-memory lock store — send=True paths require a working dedupe lock."""

    def __init__(self):
        self.kv: dict = {}

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    def delete(self, k):
        self.kv.pop(k, None)


def test_notebook_report_success_send_off(monkeypatch, tmp_path):
    import app.services.notebook_runner as runner

    man, _ = _manifest(tmp_path)
    mp = tmp_path / "manifest.json"
    mp.write_text(json.dumps(man))
    monkeypatch.setattr(runner, "run_report_notebook", lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1.5, "notebook": "nb.ipynb"})
    out = NR.run_notebook_report("nb-off", send=False)
    assert out["executed"] and out["emailed"] == 0 and out["duration_s"] == 1.5


def test_notebook_report_success_send_on(monkeypatch, tmp_path):
    import app.services.email_digest as ed
    import app.services.notebook_runner as runner

    man, _ = _manifest(tmp_path)
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    monkeypatch.setattr(runner, "run_report_notebook", lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"})
    monkeypatch.setattr(NR, "_report_lock", lambda: _NullRedis())
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(ed, "send_email", sent)
    out = NR.run_notebook_report("nb-on", send=True)
    assert out["executed"] and out["emailed"] == 1
    sent.assert_awaited_once()


def test_notebook_report_multi_manifest(monkeypatch, tmp_path):
    import app.services.email_digest as ed
    import app.services.notebook_runner as runner

    (tmp_path / "a").mkdir(exist_ok=True)
    m1, _ = _manifest(tmp_path / "a")
    m2 = {"subject": "no files"}  # missing html/text → delivery error path
    mp = tmp_path / "m.json"
    mp.write_text("{}")
    monkeypatch.setattr(
        runner,
        "run_report_notebook",
        lambda nb, p: {"manifest": {"reports": [m1, m2]}, "manifest_path": str(tmp_path / "a" / "x"), "duration_s": 1, "notebook": "n"},
    )
    monkeypatch.setattr(NR, "_report_lock", lambda: _NullRedis())
    monkeypatch.setattr(ed, "send_email", AsyncMock(return_value=True))
    out = NR.run_notebook_report("nb-multi", send=True)
    assert out["emailed"] == 1 and "missing html_file" in out["email_error"]


def test_notebook_report_failure_fallback(monkeypatch):
    import app.services.notebook_runner as runner

    monkeypatch.setattr(runner, "run_report_notebook", lambda nb, p: (_ for _ in ()).throw(RuntimeError("kernel died")))
    monkeypatch.setattr(NR, "_report_lock", lambda: _NullRedis())
    monkeypatch.setattr(NR, "run_async", lambda c: (c.close(), {"sent": 1})[1])
    out = NR.run_notebook_report("nb-fail", fallback_to_code=True)
    assert out["executed"] is False and "kernel died" in out["error"]
    assert out["fallback"] == {"sent": 1}


def test_notebook_report_failure_no_fallback(monkeypatch):
    import app.services.notebook_runner as runner

    monkeypatch.setattr(runner, "run_report_notebook", lambda nb, p: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(NR, "_report_lock", lambda: _NullRedis())
    with pytest.raises(RuntimeError):
        NR.run_notebook_report("nb-nofail", fallback_to_code=False)


def test_notebook_report_same_day_dedupe(monkeypatch, tmp_path):
    """A delivered report must not re-run the same Athens day (worker
    redelivery / watcher resend produced duplicate emails 2026-11-13)."""
    import app.services.email_digest as ed
    import app.services.notebook_runner as runner

    class _FakeRedis:
        def __init__(self):
            self.kv: dict = {}

        def get(self, k):
            return self.kv.get(k)

        def set(self, k, v, nx=False, ex=None):
            if nx and k in self.kv:
                return None
            self.kv[k] = v
            return True

        def delete(self, k):
            self.kv.pop(k, None)

    fake = _FakeRedis()
    monkeypatch.setattr(NR, "_report_lock", lambda: fake)

    man, _ = _manifest(tmp_path)
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    calls = []

    def _run(nb, p):
        calls.append(nb)
        return {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"}

    monkeypatch.setattr(runner, "run_report_notebook", _run)
    monkeypatch.setattr(ed, "send_email", AsyncMock(return_value=True))

    first = NR.run_notebook_report("nb-dedupe", send=True)
    second = NR.run_notebook_report("nb-dedupe", send=True)
    assert first["emailed"] == 1
    assert second["executed"] is False and second["skipped"] == "already-delivered-today"
    assert calls == ["nb-dedupe"]  # notebook ran once


# ── report_dedupe per-report send claims ─────────────────────────────


def test_report_send_claim_release():
    from app.services import report_dedupe as RD

    r = _NullRedis()
    team_key = RD.team_claim_key("team-a")
    assert RD.claim_report_send(r, "nb", team_key, owner="t1") is True
    # Second claim loses — the sibling run already delivered this report.
    assert RD.claim_report_send(r, "nb", team_key, owner="t2") is False
    RD.release_report_send(r, "nb", team_key)
    assert RD.claim_report_send(r, "nb", team_key, owner="t2") is True
    # No client → fail open.
    assert RD.claim_report_send(None, "nb", team_key) is True
    RD.release_report_send(None, "nb", team_key)


def test_notebook_report_skips_already_claimed_send(monkeypatch, tmp_path):
    """A stolen running-lock lets a sibling run reach the send loop; the
    per-report claim must stop it re-emailing a report already delivered."""
    import app.services.email_digest as ed
    import app.services.notebook_runner as runner
    from app.services import report_dedupe as RD

    fake = _NullRedis()
    monkeypatch.setattr(NR, "_report_lock", lambda: fake)

    man, _ = _manifest(tmp_path)  # subject "S" is the team ident
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    monkeypatch.setattr(
        runner,
        "run_report_notebook",
        lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"},
    )
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(ed, "send_email", sent)

    fake.kv[RD._key("nb-claimed", RD.team_claim_key("S"))] = "sibling-task"

    out = NR.run_notebook_report("nb-claimed", send=True)
    assert out["executed"] and out["emailed"] == 1
    sent.assert_not_awaited()


def test_notebook_report_failed_send_releases_claim(monkeypatch, tmp_path):
    """A failed delivery must drop its claim so a later run can retry."""
    import app.services.email_digest as ed
    import app.services.notebook_runner as runner
    from app.services import report_dedupe as RD

    fake = _NullRedis()
    monkeypatch.setattr(NR, "_report_lock", lambda: fake)

    man = {"subject": "S"}  # no html_file/text_file → delivery fails
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    monkeypatch.setattr(
        runner,
        "run_report_notebook",
        lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"},
    )
    monkeypatch.setattr(ed, "send_email", AsyncMock(return_value=True))

    out = NR.run_notebook_report("nb-release", send=True)
    assert out["executed"] and out["emailed"] == 0
    assert "manifest missing" in out["email_error"]
    assert RD._key("nb-release", RD.team_claim_key("S")) not in fake.kv


@pytest.mark.asyncio
async def test_deliver_manifest_send_error(monkeypatch, tmp_path):
    import app.services.email_digest as ed

    man, base = _manifest(tmp_path)
    monkeypatch.setattr(ed, "send_email", AsyncMock(side_effect=RuntimeError("smtp")))
    ok, err = await NR._deliver_manifest(man, base)
    assert ok is False and "smtp" in err


@pytest.mark.asyncio
async def test_deliver_manifest_attachments(monkeypatch, tmp_path):
    import app.services.email_digest as ed

    att = tmp_path / "chart.png"
    att.write_bytes(b"png")
    man, base = _manifest(tmp_path, attachments=[{"file": "chart.png", "cid": "c1", "mime": "image/png"}])
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(ed, "send_email", sent)
    ok, err = await NR._deliver_manifest(man, base)
    assert ok and err is None
    kwargs = sent.await_args.kwargs
    assert kwargs["attachments"][0]["data"] == b"png"
    assert kwargs["attachments"][0]["cid"] == "c1"


def test_notebook_fallback_mapping_uses_monetization_code_path():
    # A monetization notebook failure must fall back to the monetization
    # code path — never silently substitute a strategy brief.
    assert NR._CODE_FALLBACKS["monetization_daily"] is NR._fallback_monetization
    assert NR._CODE_FALLBACKS["daily_strategy_brief"] is NR._fallback_strategy


def test_notebook_report_monetization_fallback(monkeypatch):
    import app.services.notebook_runner as runner

    monkeypatch.setattr(runner, "run_report_notebook", lambda nb, p: (_ for _ in ()).throw(RuntimeError("kernel died")))
    seen = {}

    def _fake_run_async(coro):
        seen["coro"] = coro
        coro.close()
        return {"ok": True}

    monkeypatch.setattr(NR, "_report_lock", lambda: _NullRedis())
    monkeypatch.setattr(NR, "run_async", _fake_run_async)
    out = NR.run_notebook_report("monetization_daily", fallback_to_code=True)
    assert out["executed"] is False
    assert seen["coro"].cr_code == NR._fallback_monetization.__code__


def test_notebook_report_run_in_progress_skip(monkeypatch):
    """A second concurrent run must skip while the running lock is held."""

    class _BusyRedis:
        def get(self, k):
            return None

        def set(self, k, v, nx=False, ex=None):
            return None  # key already held

    monkeypatch.setattr(NR, "_report_lock", lambda: _BusyRedis())
    out = NR.run_notebook_report("nb-busy", send=False)
    assert out["executed"] is False and out["skipped"] == "run-in-progress"


class _LockRedis:
    """Minimal lock-store for owner-validation tests."""

    def __init__(self, owner=None):
        self.kv = {}
        if owner:
            day = datetime.now(ZoneInfo("Europe/Athens")).date().isoformat()
            self.kv[f"nbreport:running:nb-lock:{day}"] = owner

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    def delete(self, k):
        self.kv.pop(k, None)


def test_notebook_report_live_owner_still_skips(monkeypatch):
    """A lock owned by a task that is actually running must still skip."""

    monkeypatch.setattr(NR, "_report_lock", lambda: _LockRedis(owner="task-alive"))
    monkeypatch.setattr(NR, "_lock_owner_alive", lambda task, owner: True)
    out = NR.run_notebook_report("nb-lock", send=False)
    assert out["executed"] is False and out["skipped"] == "run-in-progress"


def test_notebook_report_steals_dead_owner_lock(monkeypatch, tmp_path):
    """A worker killed mid-run leaves a zombie running-lock; the next run
    must steal it instead of skipping the day's report for 3h."""
    import app.services.notebook_runner as runner

    fake = _LockRedis(owner="task-killed-mid-run")
    monkeypatch.setattr(NR, "_report_lock", lambda: fake)
    monkeypatch.setattr(NR, "_lock_owner_alive", lambda task, owner: False)
    man, _ = _manifest(tmp_path)
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    monkeypatch.setattr(
        runner,
        "run_report_notebook",
        lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"},
    )
    out = NR.run_notebook_report("nb-lock", send=False)
    assert out["executed"] is True


def test_lock_owner_alive_helper(monkeypatch):
    """STARTED tombstones are confirmed against worker active+reserved."""

    class _Result:
        def __init__(self, state):
            self.state = state

    def _task_with(state, active=None, reserved=None, boom=False):
        class _Insp:
            def active(self):
                if boom:
                    raise RuntimeError("no workers")
                return {"w@h": [{"id": t} for t in (active or [])]}

            def reserved(self):
                if boom:
                    raise RuntimeError("no workers")
                return {"w@h": [{"id": t} for t in (reserved or [])]}

        class _Control:
            def inspect(self, timeout=0):
                return _Insp()

        return SimpleNamespace(app=SimpleNamespace(control=_Control()))

    monkeypatch.setattr(NR, "AsyncResult", lambda owner, app=None: _Result("FAILURE"))
    assert NR._lock_owner_alive(_task_with("FAILURE"), "t1") is False

    monkeypatch.setattr(NR, "AsyncResult", lambda owner, app=None: _Result("STARTED"))
    assert NR._lock_owner_alive(_task_with("STARTED", active=["t1"]), "t1") is True
    assert NR._lock_owner_alive(_task_with("STARTED", reserved=["t1"]), "t1") is True
    assert NR._lock_owner_alive(_task_with("STARTED", active=["other"]), "t1") is False
    # Unverifiable liveness → assume alive, never steal blind.
    assert NR._lock_owner_alive(_task_with("STARTED", boom=True), "t1") is True


def test_notebook_report_lock_check_failure_proceeds(monkeypatch, tmp_path):
    """Redis errors during the lock check fail open — the report still runs."""
    import app.services.notebook_runner as runner

    class _ExplodingRedis:
        def get(self, k):
            raise ConnectionError("redis down")

        def set(self, *a, **kw):
            raise ConnectionError("redis down")

        def delete(self, k):
            pass

    monkeypatch.setattr(NR, "_report_lock", lambda: _ExplodingRedis())
    man, _ = _manifest(tmp_path)
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    monkeypatch.setattr(
        runner,
        "run_report_notebook",
        lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"},
    )
    out = NR.run_notebook_report("nb-lockfail", send=False)
    assert out["executed"] is True


def test_report_lock_returns_none_on_import_failure(monkeypatch):
    """_report_lock fails open when redis/settings are unavailable."""
    import builtins

    real_import = builtins.__import__

    def _blocked(name, *a, **kw):
        if name == "redis":
            raise ImportError("no redis")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    assert NR._report_lock() is None


@pytest.mark.asyncio
async def test_fallback_strategy_body(monkeypatch):
    import app.worker.tasks.digest as digest

    seen = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(digest, "_send_strategy_async", seen)
    out = await NR._fallback_strategy({"insight_days": 7}, send=True)
    assert out == {"ok": True}
    seen.assert_awaited_once_with(insight_days=7, send=True)


@pytest.mark.asyncio
async def test_fallback_monetization_body(monkeypatch):
    import app.db.session as dbs
    import app.services.monetization_report as mr

    class _Sess:
        async def __aenter__(self):
            return "db"

        async def __aexit__(self, *a):
            return False

    def _api_pool_boom():
        raise AssertionError("worker code hit the API pool (async_session_maker)")

    monkeypatch.setattr(dbs, "async_session_maker", _api_pool_boom)
    monkeypatch.setattr("app.worker._async.task_session", lambda: _Sess())
    run = AsyncMock(return_value={"reports": 2})
    monkeypatch.setattr(mr, "run_monetization_report_for_all_teams", run)
    out = await NR._fallback_monetization({"insight_days": 14}, send=False)
    assert out == {"reports": 2}
    run.assert_awaited_once_with(
        "db", insight_days=14, send=False, execute=True, dedupe_report="monetization_daily"
    )


def test_notebook_report_finally_swallows_redis_errors(monkeypatch, tmp_path):
    """A Redis failure while releasing the lock must not fail the report."""
    import app.services.notebook_runner as runner

    class _FlakyRedis:
        def get(self, k):
            return None

        def set(self, k, v, nx=False, ex=None):
            return True

        def delete(self, k):
            raise ConnectionError("redis gone")

    monkeypatch.setattr(NR, "_report_lock", lambda: _FlakyRedis())
    man, _ = _manifest(tmp_path)
    mp = tmp_path / "manifest.json"
    mp.write_text("{}")
    monkeypatch.setattr(
        runner,
        "run_report_notebook",
        lambda nb, p: {"manifest": man, "manifest_path": str(mp), "duration_s": 1, "notebook": "n"},
    )
    out = NR.run_notebook_report("nb-flaky", send=False)
    assert out["executed"] is True


def test_notebook_report_send_requires_dedupe(monkeypatch):
    """send=True with no lock store must skip — a duplicate email is worse
    than a missed one (delivery watcher resends once Redis recovers)."""
    monkeypatch.setattr(NR, "_report_lock", lambda: None)
    out = NR.run_notebook_report("nb-noredis", send=True)
    assert out["executed"] is False and out["skipped"] == "dedupe-unavailable"


def test_notebook_report_lock_error_send_skips(monkeypatch):
    """A Redis error mid-check fails closed for sends, open for renders."""

    class _ExplodingRedis:
        def get(self, k):
            raise ConnectionError("redis down")

        def set(self, *a, **kw):
            raise ConnectionError("redis down")

        def delete(self, k):
            pass

    monkeypatch.setattr(NR, "_report_lock", lambda: _ExplodingRedis())
    out = NR.run_notebook_report("nb-err", send=True)
    assert out["executed"] is False and out["skipped"] == "dedupe-unavailable"


def test_fallback_delivered_shapes():
    assert NR._fallback_delivered({"emailed": 2}, True) is True
    assert NR._fallback_delivered({"emailed": 0}, True) is False
    assert NR._fallback_delivered([{"emailed": False}, {"emailed": True}], True) is True
    assert NR._fallback_delivered([{"emailed": False}], True) is False
    assert NR._fallback_delivered({"emailed": 5}, False) is False
    assert NR._fallback_delivered({"sent": 1}, True) is False
    assert NR._fallback_delivered("opaque", True) is True


# ── code-path report runners share the same send claims ─────────────


@pytest.mark.asyncio
async def test_strategy_report_deduped_send(monkeypatch):
    """The fallback/concurrent code path must not re-email a team the
    notebook lane (or a sibling run) already delivered today."""
    import app.services.strategy_report as SR
    from app.services import report_dedupe as RD

    fake = _NullRedis()
    monkeypatch.setattr(RD, "redis_client", lambda: fake)

    report = SimpleNamespace(emailed=False, email_error=None)
    team = SimpleNamespace(id=uuid.uuid4())
    send = AsyncMock(side_effect=lambda r: SimpleNamespace(emailed=True, email_error=None))
    monkeypatch.setattr(SR, "email_strategy_report", send)

    first = await SR._email_strategy_report_deduped(report, team, "daily_strategy_brief")
    assert first.emailed is True
    second = await SR._email_strategy_report_deduped(report, team, "daily_strategy_brief")
    assert second.email_error == "already delivered today"
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_strategy_report_failed_send_releases_claim(monkeypatch):
    import app.services.strategy_report as SR
    from app.services import report_dedupe as RD

    fake = _NullRedis()
    monkeypatch.setattr(RD, "redis_client", lambda: fake)

    report = SimpleNamespace(emailed=False, email_error=None)
    team = SimpleNamespace(id=uuid.uuid4())
    send = AsyncMock(side_effect=lambda r: SimpleNamespace(emailed=False, email_error="smtp down"))
    monkeypatch.setattr(SR, "email_strategy_report", send)

    await SR._email_strategy_report_deduped(report, team, "daily_strategy_brief")
    # Claim was released — a retry run may send again.
    claim_key = RD.team_claim_key(team.id)
    assert RD._key("daily_strategy_brief", claim_key) not in fake.kv
    await SR._email_strategy_report_deduped(report, team, "daily_strategy_brief")
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_strategy_report_dedupe_disabled_sends_every_time(monkeypatch):
    """dedupe_report=None keeps the legacy always-send behaviour for
    on-demand report sends."""
    import app.services.strategy_report as SR

    report = SimpleNamespace(emailed=False, email_error=None)
    team = SimpleNamespace(id=uuid.uuid4())
    send = AsyncMock(side_effect=lambda r: SimpleNamespace(emailed=True, email_error=None))
    monkeypatch.setattr(SR, "email_strategy_report", send)

    await SR._email_strategy_report_deduped(report, team, None)
    await SR._email_strategy_report_deduped(report, team, None)
    assert send.await_count == 2


# ── report_dedupe internals + monetization dedupe gate ──────────────


def test_report_dedupe_redis_client_paths(monkeypatch):
    """redis_client() returns a client when importable, None on failure."""
    import sys
    import types

    from app.services import report_dedupe as RD

    fake_redis = types.SimpleNamespace(Redis=types.SimpleNamespace(from_url=lambda *a, **k: "client"))
    monkeypatch.setitem(sys.modules, "redis", fake_redis)
    assert RD.redis_client() == "client"

    def boom(*a, **k):
        raise ConnectionError("no redis")

    fake_redis.Redis.from_url = boom
    assert RD.redis_client() is None


def test_report_claim_release_fail_open_on_redis_errors():
    """Redis errors must never block a send — claim fails open."""
    from app.services import report_dedupe as RD

    class _BoomRedis:
        def set(self, *a, **k):
            raise ConnectionError("down")

        def delete(self, *a, **k):
            raise ConnectionError("down")

    r = _BoomRedis()
    assert RD.claim_report_send(r, "nb", "k") is True
    RD.release_report_send(r, "nb", "k")
    assert RD.claim_report_send(None, "nb", "k") is True
    RD.release_report_send(None, "nb", "k")


@pytest.mark.asyncio
async def test_monetization_report_deduped_send(monkeypatch):
    """Second monetization send of the day is claimed, not re-emailed."""
    import app.services.monetization_report as mr
    from app.services import report_dedupe as RD

    fake = _NullRedis()
    monkeypatch.setattr(RD, "redis_client", lambda: fake)

    report = SimpleNamespace(emailed=False, email_error=None)
    team = SimpleNamespace(id=uuid.uuid4())
    send = AsyncMock(side_effect=lambda r: SimpleNamespace(emailed=True, email_error=None))
    monkeypatch.setattr(mr, "email_monetization_report", send)

    first = await mr._email_monetization_report_deduped(report, team, "monetization_daily")
    assert first.emailed is True
    second = await mr._email_monetization_report_deduped(report, team, "monetization_daily")
    assert second.email_error == "already delivered today"
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_monetization_report_failed_send_releases_claim(monkeypatch):
    import app.services.monetization_report as mr
    from app.services import report_dedupe as RD

    fake = _NullRedis()
    monkeypatch.setattr(RD, "redis_client", lambda: fake)

    report = SimpleNamespace(emailed=False, email_error=None)
    team = SimpleNamespace(id=uuid.uuid4())
    send = AsyncMock(side_effect=lambda r: SimpleNamespace(emailed=False, email_error="smtp down"))
    monkeypatch.setattr(mr, "email_monetization_report", send)

    await mr._email_monetization_report_deduped(report, team, "monetization_daily")
    claim_key = RD.team_claim_key(team.id)
    assert RD._key("monetization_daily", claim_key) not in fake.kv
    await mr._email_monetization_report_deduped(report, team, "monetization_daily")
    # dedupe_report=None keeps the legacy always-send behaviour
    await mr._email_monetization_report_deduped(report, team, None)
    assert send.await_count == 3
