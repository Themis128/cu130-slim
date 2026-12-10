"""RotatingPhaseSchedule — daily-varying engagement hours (owner directive)."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.worker.schedules import RotatingPhaseSchedule

TZ = timezone(timedelta(hours=2))
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=TZ)


def _sched(*args, **kw):
    kw.setdefault("nowfun", lambda: NOW)
    return RotatingPhaseSchedule(*args, **kw)


def test_daily_window_single_slot_per_day():
    s = _sched(24, 30, "tiers", window_start=8, window_end=22)
    slots = s.slots_for(date(2026, 12, 10))
    assert len(slots) == 1
    assert 8 <= slots[0].hour <= 22
    assert slots[0].minute == 30
    assert slots[0].tzinfo is not None


def test_daily_hours_differ_across_days():
    s = _sched(24, 30, "tiers", window_start=8, window_end=22)
    hours = {s.slots_for(date(2026, 12, d))[0].hour for d in range(10, 20)}
    assert len(hours) > 1  # rotating, not fixed


def test_deterministic_same_day():
    s = _sched(24, 30, "tiers", window_start=8, window_end=22)
    day = date(2026, 12, 10)
    assert s.slots_for(day) == s.slots_for(day)


def test_six_hour_lattice_has_four_slots():
    s = _sched(6, 50, "scout")
    slots = s.slots_for(date(2026, 12, 10))
    assert len(slots) == 4
    residues = {h.hour % 6 for h in slots}
    assert len(residues) == 1  # all slots share the day's residue class


def test_period_lattice_rotates_daily():
    s = _sched(6, 50, "scout")
    residues = {s.slots_for(date(2026, 12, d))[0].hour % 6 for d in range(10, 17)}
    assert len(residues) > 1


def test_remaining_estimate_is_timedelta():
    s = _sched(24, 30, "tiers", window_start=8, window_end=22)
    rem = s.remaining_estimate(NOW - timedelta(days=1))
    assert isinstance(rem, timedelta)


def test_is_due_before_slot_not_after():
    s = _sched(24, 30, "tiers", window_start=8, window_end=22)
    slot = s.slots_for(date(2026, 12, 10))[0]
    now = slot - timedelta(minutes=1)
    s.nowfun = lambda: now
    due, _next = s.is_due(now - timedelta(hours=25))
    assert due is True
    due2, _ = s.is_due(now - timedelta(seconds=30))
    assert due2 is False


def test_window_validation():
    with pytest.raises(ValueError):
        _sched(24, 0, "x", window_start=22, window_end=8)
    with pytest.raises(ValueError):
        _sched(0, 0, "x")


def test_pickle_roundtrip_via_shelve_rebuilds_schedule(tmp_path):
    """PersistentScheduler shelve stores pickled ScheduleEntry objects —
    unpickling must rebuild RotatingPhaseSchedule with its own __init__
    signature, not celery's base (run_every, relative, nowfun)."""
    import pickle

    s = RotatingPhaseSchedule(24, 30, "tiers", window_start=8, window_end=22)
    s2 = pickle.loads(pickle.dumps(s))
    assert (s2.period_hours, s2.minute, s2.salt) == (24, 30, "tiers")
    assert (s2.window_start, s2.window_end) == (8, 22)
    assert s2.slots_for(date(2026, 12, 10)) == s.slots_for(date(2026, 12, 10))
    # is_due must return the (due, seconds) tuple celery's tick expects.
    due, nxt = s2.is_due(NOW - timedelta(days=1))
    assert isinstance(nxt, float)
