"""Per-report send claims shared by the notebook and code-path report lanes.

The task-level ``nbreport:running``/``done`` locks serialize whole
``run_notebook_report`` executions, but the code-path fallback
(``run_strategy_report_for_all_teams`` / ``run_monetization_report_for_all_teams``)
emails every active team with no dedupe of its own — repeated task
invocations (watcher resend, dedupe requeues, acks_late redelivery, dead-owner
lock steal) each delivered the full set. These claims key on
``(report, Athens day, team)`` so whichever lane delivers first wins and a
sibling run's delivery counts as ours — claimed before send, released only
when the send itself fails.

Fail-open on Redis errors: the run-level locks are the primary guard and a
missed report is worse than the rare double-send this covers.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Same horizon as the ``nbreport:done`` key — a claim must outlive any
# same-day rerun but expire before the next Athens day's report.
_CLAIM_TTL = 20 * 3600


def _day() -> str:
    return datetime.now(ZoneInfo("Europe/Athens")).date().isoformat()


def team_claim_key(team_id: object) -> str:
    """Stable per-team claim key — shared by the notebook manifest lane and
    the code-path report runners so either lane's delivery blocks the other."""
    return hashlib.sha1(str(team_id).encode()).hexdigest()[:16]


def redis_client() -> object | None:
    """Standalone sync Redis client for send claims outside
    ``run_notebook_report`` (code-path report runners). None when unavailable."""
    try:
        import redis

        from app.core.config import get_settings

        return redis.Redis.from_url(get_settings().REDIS_URL, decode_responses=True)
    except Exception:  # noqa: BLE001
        return None


def _key(report: str, team_key: str) -> str:
    return f"nbreport:sent:{report}:{_day()}:{team_key}"


def claim_report_send(r: object | None, report: str, team_key: str, *, owner: str = "") -> bool:
    """Atomically claim this report's send slot. False = already delivered."""
    if r is None:
        return True
    try:
        return bool(r.set(_key(report, team_key), owner or "1", nx=True, ex=_CLAIM_TTL))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        logger.warning("report send claim failed — allowing send", exc_info=True)
        return True


def release_report_send(r: object | None, report: str, team_key: str) -> None:
    """Drop the claim after a failed send so a later run can retry it."""
    if r is None:
        return
    try:
        r.delete(_key(report, team_key))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        logger.warning("report send claim release failed", exc_info=True)
