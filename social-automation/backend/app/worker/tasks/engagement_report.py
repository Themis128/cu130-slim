"""Daily engagement-strategy summary → owner email (cloudless.gr pipeline).

Owner directive 2026-12-10: engagement strategies run at different hours
every day (RotatingPhaseSchedule on celery lanes, daily-varying dispatcher
on host-cron lanes), and the owner wants a daily summary of what ran,
when, and what it did — delivered through the normal cloudless.gr email
pipeline like the other morning/eod reports.

Data sources (all live DB queries, no fabricated metrics):
  * engagement_actions  — acts executed/skipped/failed in the window
  * engagement_candidates — feed items ingested per platform
  * ops_watchers        — per-lane last run status for celery + cron lanes
  * RotatingPhaseSchedule.slots_for — today's scheduled hours per lane

Runs 23:50 Europe/Athens so it captures the full rotating window
(8-22) including the evening phone/PWA passes.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from celery import shared_task
from sqlalchemy import func, select

from app.models.engagement import EngagementAction, EngagementCandidate
from app.models.ops_watcher import OpsWatcher
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app
from app.worker.schedules import RotatingPhaseSchedule

logger = logging.getLogger(__name__)

# Celery lanes converted to RotatingPhaseSchedule — mirror the beat entries
# in celery_app.py. (name, period_hours, minute, salt, window_start, window_end)
CELERY_LANES: list[tuple[str, int, int, str, int, int]] = [
    ("engagement-scout-li-prospects", 6, 50, "engagement-scout-li-prospects", 0, 23),
    ("engagement-warm-li-prospects", 4, 55, "engagement-warm-li-prospects", 0, 23),
    ("engagement-tiers", 24, 30, "engagement-tiers", 8, 22),
    ("linkedin-community-moderation", 2, 7, "linkedin-community-moderation", 0, 23),
    ("send-linkedin-invites", 24, 30, "send-linkedin-invites", 8, 22),
    ("send-linkedin-profile-invites", 24, 15, "send-linkedin-profile-invites", 8, 22),
]

# Host-cron engagement lanes — same rotating-hours contract, implemented by
# ~/scripts/engagement_daily_vary.py (home-ops). runs_per_day picks that
# many distinct hours inside the window; minute is the cron fire minute.
CRON_LANES: list[tuple[str, int, int, int, int, str]] = [
    # name, runs_per_day, window_start, window_end, minute, command label
    ("ig-engage-pass", 1, 8, 22, 23, "instagram-engagement/scripts/ig_engage_pass.sh"),
    ("threads-engage-pass", 1, 8, 22, 47, "threads-engagement/scripts/threads_pwa_engage_pass.sh"),
    ("tiktok-engage-pass", 1, 8, 22, 7, "tiktok-engagement/scripts/tiktok_engage_pass.sh"),
    ("tiktok-pwa-engage", 3, 8, 22, 41, "tiktok-pwa-engage/scripts/tiktok_pwa_engage_pass.sh"),
    # bluesky-engage-pass removed 2026-12-10 — BLOCKED-COMPLIANCE (PR
    # #3341 draft: direct replies bypassed the SocialAuto pipeline); the
    # host-cron line is commented until a compliant lane lands.
    # fb-engage-pass removed 2026-12-10 — owner reverted the FB scheduled
    # engagement lane (cu130-slim PR #3347 closed unmerged).
]

WATCHER_NAMES = [n for n, *_ in CELERY_LANES] + [n for n, *_ in CRON_LANES]

_STATUS_MARK = {"ok": "✓", "error": "✗", "disabled": "off", "stale": "!"}


def _today_slots_celery(day: datetime) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name, period, minute, salt, ws, we in CELERY_LANES:
        sched = RotatingPhaseSchedule(
            period, minute, salt=salt, window_start=ws, window_end=we, app=celery_app,
        )
        out[name] = [s.strftime("%H:%M") for s in sched.slots_for(day.date())]
    return out


def _today_slots_cron(day: datetime) -> dict[str, list[str]]:
    """Mirror of engagement_daily_vary.py selection — keep in sync."""
    import hashlib
    import random

    out: dict[str, list[str]] = {}
    datestr = day.date().isoformat()
    for name, nruns, ws, we, minute, _label in CRON_LANES:
        hours = list(range(ws, we + 1))
        seed = int(hashlib.md5(f"cron:{name}:{datestr}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        rng.shuffle(hours)
        chosen = sorted(hours[:nruns])
        out[name] = [f"{h:02d}:{minute:02d}" for h in chosen]
    return out


def _fmt_slots(slots: list[str]) -> str:
    return ", ".join(slots) if slots else "—"


async def _build_report(now: datetime | None = None) -> tuple[str, str]:
    now = now or datetime.now().astimezone()
    since = now - timedelta(hours=24)

    async with task_session() as db:
        action_rows = (
            await db.execute(
                select(
                    EngagementAction.platform,
                    EngagementAction.action,
                    EngagementAction.status,
                    func.count(),
                )
                .where(EngagementAction.created_at >= since)
                .group_by(
                    EngagementAction.platform,
                    EngagementAction.action,
                    EngagementAction.status,
                )
            )
        ).all()
        candidate_rows = (
            await db.execute(
                select(EngagementCandidate.platform, func.count())
                .where(EngagementCandidate.ingested_at >= since)
                .group_by(EngagementCandidate.platform)
            )
        ).all()
        watcher_rows = (
            await db.execute(select(OpsWatcher).where(OpsWatcher.name.in_(WATCHER_NAMES)))
        ).scalars().all()

    actions: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for platform, action, status, n in action_rows:
        actions[platform][f"{action}:{status}"] = n

    candidates = {p: n for p, n in candidate_rows}

    watchers: dict[str, dict[str, Any]] = {}
    for w in watcher_rows:
        for lane in WATCHER_NAMES:
            if lane in w.name:
                watchers[lane] = {
                    "status": w.status,
                    "last_finished_at": w.last_finished_at,
                    "consecutive_failures": w.consecutive_failures,
                }
                break

    celery_slots = _today_slots_celery(now)
    cron_slots = _today_slots_cron(now)

    acted = sum(
        n
        for plat in actions.values()
        for k, n in plat.items()
        if k.endswith(":acted") or k.endswith(":done")
    )
    failed = sum(
        n for plat in actions.values() for k, n in plat.items() if "fail" in k or "error" in k
    )

    lines = [
        f"Engagement strategies — daily summary ({since:%Y-%m-%d %H:%M} → {now:%Y-%m-%d %H:%M})",
        "",
        "Scheduled hours today (rotating — different every day):",
    ]
    for name, *_ in CELERY_LANES:
        st = watchers.get(name, {})
        mark = _STATUS_MARK.get(st.get("status", ""), "·")
        lines.append(
            f"  {mark} celery {name}: {_fmt_slots(celery_slots.get(name, []))} "
            f"(last: {st.get('last_finished_at') or 'never'} {st.get('status', '?')})"
        )
    for name, *_ in CRON_LANES:
        st = watchers.get(name, {})
        mark = _STATUS_MARK.get(st.get("status", ""), "·")
        lines.append(
            f"  {mark} cron {name}: {_fmt_slots(cron_slots.get(name, []))} "
            f"(last: {st.get('last_finished_at') or 'never'} {st.get('status', '?')})"
        )

    lines += ["", "Acts executed (24h):"]
    if actions:
        for platform in sorted(actions):
            parts = ", ".join(f"{k}={v}" for k, v in sorted(actions[platform].items()))
            lines.append(f"  {platform}: {parts}")
    else:
        lines.append("  none recorded")
    lines.append(f"  TOTAL acted={acted} failed={failed}")

    lines += ["", "Candidates ingested (24h):"]
    if candidates:
        for platform in sorted(candidates):
            lines.append(f"  {platform}: {candidates[platform]}")
    else:
        lines.append("  none recorded")

    subject = f"Engagement daily summary — {now:%Y-%m-%d} ({acted} acts)"
    return subject, "\n".join(lines)


async def _run(send: bool) -> dict[str, Any]:
    from app.services.email_digest import send_email
    from app.services.report_dedupe import claim_report_send, redis_client, release_report_send

    subject, body = await _build_report()
    result: dict[str, Any] = {"subject": subject, "sent": False}
    if not send:
        result["body"] = body
        return result

    r = redis_client()
    claimed = claim_report_send(r, "engagement_daily", "owner")
    if not claimed:
        result["skipped"] = "already-sent-today"
        return result

    try:
        await send_email(subject=subject, text_body=body, category="digest")
        result["sent"] = True
    except Exception:
        release_report_send(r, "engagement_daily", "owner")
        raise
    return result


@shared_task(name="app.worker.tasks.engagement_report.run_engagement_daily_summary")
def run_engagement_daily_summary(send: bool = True) -> dict[str, Any]:
    """Build + email the daily engagement-strategy summary."""
    try:
        return run_async(_run(send))
    except Exception:
        logger.exception("engagement daily summary failed")
        raise
