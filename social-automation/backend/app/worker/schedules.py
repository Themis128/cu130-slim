"""Daily-rotating beat schedules — "different hours every day" (owner directive 2026-12-10).

Engagement strategies must not fire at fixed clock times: fixed-hour
automation is a bot signature and every lane stacking on the same hours
looks synthetic. ``RotatingPhaseSchedule`` picks, deterministically per
calendar day, which residue class of hours the schedule occupies — same
day always resolves to the same slots (auditable), but the hours never
repeat day-over-day.

Slot math: on a given day, hours ``h`` in ``[window_start, window_end]``
fire when ``(h - window_start) % period_hours == phase(day)`` with
``phase(day) = md5(salt + ISO-date) % min(period_hours, window_len)``.

- ``period_hours=24``, window 8-22 → exactly one run/day at a rotating
  daytime hour (15 possible slots).
- ``period_hours=N<24``, window 0-23 → ``24/N`` runs/day whose hour
  residue class rotates daily (e.g. a */6h scout picks one of six
  lattices: {p, p+6, p+12, p+18}).

The class subclasses ``celery.schedules.schedule`` and only overrides
``remaining_estimate`` — ``is_due``/``now``/tz handling stay stock.
Pass ``app=celery_app`` (or a ``nowfun``) so ``self.now()`` is
timezone-aware (Europe/Athens via ``app.conf.timezone``).
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta

from celery.schedules import schedule


class RotatingPhaseSchedule(schedule):
    """Beat schedule whose firing hours rotate deterministically per day."""

    def __init__(
        self,
        period_hours: int,
        minute: int,
        salt: str,
        window_start: int = 0,
        window_end: int = 23,
        nowfun=None,
        app=None,
    ) -> None:
        if not 0 <= window_start <= window_end <= 23:
            raise ValueError("window must satisfy 0 <= start <= end <= 23")
        if period_hours < 1:
            raise ValueError("period_hours must be >= 1")
        super().__init__(run_every=timedelta(hours=period_hours), nowfun=nowfun, app=app)
        self.period_hours = period_hours
        self.minute = minute
        self.salt = salt
        self.window_start = window_start
        self.window_end = window_end
        self._phase_mod = min(period_hours, window_end - window_start + 1)

    def __reduce__(self):
        """Pickle with the REAL constructor args.

        celery's stock ``schedule.__reduce__`` returns
        ``(type(self), (self.run_every,))`` — unpickling then passes a
        ``timedelta`` as ``period_hours`` and ``period_hours < 1`` raises
        TypeError, which crash-loops celery-beat on every restart
        (first hit 2026-12-10 after a host reboot).
        """
        return (
            type(self),
            (self.period_hours, self.minute, self.salt,
             self.window_start, self.window_end),
        )

    def _phase(self, day: date) -> int:
        seed = hashlib.md5(f"{self.salt}:{day.isoformat()}".encode()).hexdigest()
        return int(seed[:8], 16) % self._phase_mod

    def _slot_hours(self, day: date) -> list[int]:
        phase = self._phase(day)
        hours = []
        h = self.window_start + phase
        while h <= self.window_end:
            hours.append(h)
            h += self.period_hours
        return hours

    def slots_for(self, day: date) -> list[datetime]:
        """Aware datetimes for every slot on ``day`` (tz from self.now())."""
        tz = self.now().tzinfo
        return [
            datetime(day.year, day.month, day.day, h, self.minute, tzinfo=tz)
            for h in self._slot_hours(day)
        ]

    def _next_after(self, now: datetime) -> datetime:
        day = now.date()
        for _ in range(3):  # today + tomorrow covers every window shape
            for slot in self.slots_for(day):
                if slot > now:
                    return slot
            day += timedelta(days=1)
        # Unreachable for valid windows; keeps the type checker honest.
        return now + timedelta(days=1)

    def remaining_estimate(self, last_run_at: datetime) -> timedelta:
        # Celery's schedule.is_due fires only when this returns <= 0, so
        # measure against the first slot AFTER last_run_at (not after now):
        # due exactly when now reaches that slot, and a missed slot fires
        # once as soon as beat notices.
        last = self.maybe_make_aware(last_run_at)
        now = self.maybe_make_aware(self.now())
        return self._next_after(last) - now
