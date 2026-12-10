"""Real-time anomaly alerter for the Talk alerts room.

Pairs with the daily digest: the digest reports; this alerter interrupts.
Owner directive 2026-12-09 — anomaly alerts must carry data backing and
drill-down links, never bare "something broke" lines.

Detectors (every threshold in this file, every number from live tables):
  - engagement failure spike: failures in the last hour per (platform,
    action) >= ENG_FAILURE_FLOOR and >= 3x the trailing-24h hourly baseline
  - publish failure burst: posts failed in the last hour >= PUB_FAILURE_FLOOR

Dedup: a Redis key per anomaly signature with ALERT_COOLDOWN seconds TTL —
the same spike re-alerts at most once per cooldown window. Redis failure
fails open (alert posts) — a missed dedup beats a missed alert.

``render_alert`` is pure and unit-tested; detection + posting are the async
boundaries. Nothing in here raises into the beat.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

DASHBOARD_BASE = "https://social.cloudless.gr"
ENG_FAILURE_FLOOR = 5
PUB_FAILURE_FLOOR = 3
SPIKE_RATIO = 3.0
ALERT_COOLDOWN = 6 * 3600  # one alert per signature per 6h


def render_alert(anomaly: dict[str, Any]) -> str:
    """Pure renderer — one anomaly dict to an alert body with backing data."""
    kind = anomaly["kind"]
    if kind == "engagement_failure_spike":
        return (
            f"Anomaly: {anomaly['platform']} {anomaly['action']} failures spiking\n"
            f"- last hour: {anomaly['last_hour']} failed\n"
            f"- 24h baseline: {anomaly['baseline_hourly']:.1f}/hour\n"
            f"Drill down: {DASHBOARD_BASE}/analytics?platform={anomaly['platform']}"
        )
    if kind == "publish_failure_burst":
        return f"Anomaly: publish failures spiking\n- last hour: {anomaly['last_hour']} posts failed\nDrill down: {DASHBOARD_BASE}/posts?status=failed"
    return f"Anomaly: {kind}"


def _signature(anomaly: dict[str, Any]) -> str:
    raw = f"{anomaly['kind']}:{anomaly.get('platform', '')}:{anomaly.get('action', '')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


async def detect_anomalies(db: AsyncSession, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Query live tables for current anomalies. Read-only, section-fault-tolerant."""
    now = now or datetime.now(UTC)
    hour_ago = now - timedelta(hours=1)
    day_ago = now - timedelta(hours=24)
    out: list[dict[str, Any]] = []

    # Engagement failure spikes.
    try:
        rows = (
            await db.execute(
                text("""
            SELECT platform, action,
                   count(*) FILTER (WHERE created_at >= :hour_ago) AS last_hour,
                   count(*) FILTER (WHERE created_at < :hour_ago) AS trailing
            FROM engagement_actions
            WHERE created_at >= :day_ago AND status = 'failed'
            GROUP BY platform, action
        """),
                {"hour_ago": hour_ago, "day_ago": day_ago},
            )
        ).all()
        for platform, action, last_hour, trailing in rows:
            last_hour = int(last_hour or 0)
            baseline_hourly = (int(trailing or 0)) / 23.0
            if last_hour >= ENG_FAILURE_FLOOR and last_hour >= SPIKE_RATIO * max(baseline_hourly, 1.0):
                out.append(
                    {
                        "kind": "engagement_failure_spike",
                        "platform": platform,
                        "action": action,
                        "last_hour": last_hour,
                        "baseline_hourly": baseline_hourly,
                    }
                )
    except Exception as exc:  # noqa: BLE001 — detector failure never fatal
        logger.warning("engagement spike detection failed: %s", exc)

    # Publish failure bursts.
    try:
        count = (
            await db.execute(
                text("""
            SELECT count(*) FROM posts
            WHERE status = 'failed' AND updated_at >= :hour_ago
        """),
                {"hour_ago": hour_ago},
            )
        ).scalar()
        if int(count or 0) >= PUB_FAILURE_FLOOR:
            out.append(
                {
                    "kind": "publish_failure_burst",
                    "last_hour": int(count or 0),
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("publish burst detection failed: %s", exc)

    return out


async def _dedup_check_and_mark(signature: str) -> bool:
    """True when the signature is fresh (alert should post); marks it either way.
    Redis failure fails open — post the alert."""
    try:
        import redis.asyncio as aioredis

        from app.core.config import get_settings

        r = aioredis.from_url(get_settings().REDIS_URL)
        try:
            key = f"talk-anomaly:{signature}"
            already = await r.get(key)
            if already:
                return False
            await r.set(key, "1", ex=ALERT_COOLDOWN)
            return True
        finally:
            await r.aclose()
    except Exception as exc:  # noqa: BLE001 — fail open
        logger.warning("anomaly dedup unavailable (%s) — posting anyway", exc)
        return True


async def run_anomaly_alert_check(db: AsyncSession) -> dict[str, Any]:
    """Detect → dedup → post fresh anomalies to the Talk alerts room."""
    from app.services.nextcloud_talk import post_to_talk, talk_enabled

    if not talk_enabled():
        return {"posted": 0, "reason": "talk disabled"}

    anomalies = await detect_anomalies(db)
    posted = 0
    skipped = 0
    for anomaly in anomalies:
        if not await _dedup_check_and_mark(_signature(anomaly)):
            skipped += 1
            continue
        body = render_alert(anomaly)
        try:
            if await post_to_talk(body, purpose="alerts"):
                posted += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("anomaly alert post failed: %s", exc)
    return {"posted": posted, "skipped_dedup": skipped, "detected": len(anomalies)}
