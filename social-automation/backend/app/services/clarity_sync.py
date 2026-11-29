"""Microsoft Clarity sync — pull project live-insights into ``analytics_events``.

Clarity (consent-gated tag on cloudless.gr) is the UX-friction truth lane:
Swetrix sees every visitor cookieless, Clarity sees fewer sessions but adds
signals no other lane has — dead clicks, rage clicks, error clicks,
excessive scroll, script errors, quick-backs, scroll depth.

Budget discipline (hard API limits, verified in Microsoft Learn 2026-11-30):
10 requests/project/day, max 3 dimensions per request, numOfDays 1-3
(rolling 24/48/72h), 1000-row cap. So each beat makes exactly ONE call with
a fixed 3-dimension cross (PageURL x Device x Source — page-level friction
split by device and traffic origin, the funnel-actionable axes) and upserts
one ``clarity_insights`` event per day. This lane makes 1 call/day at
00:11 UTC; the cloudless.gr ETL spends the other 9 pulling every dimension
into the datalake. The ops tool shares the same wallet — ad-hoc pulls will
429 once the day's 10 are spent.

The generic ``datalake_export`` analytics-events pass carries the event to
the lake alongside every other event.

Token resolution: ``CLARITY_API_TOKEN`` env first (ops override), then the
canonical SecretStore key — the store is the durable home.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.analytics import AnalyticsEvent

logger = logging.getLogger(__name__)

_API_BASE = "https://www.clarity.ms/export-data/api/v1"
_HTTP_TIMEOUT = 20.0
# The one 3-dimension cross we can afford per call (API caps at 3 dims).
_DIMENSIONS = ("PageURL", "Device", "Source")


async def _token() -> str | None:
    """Env override first, then the canonical SecretStore key."""
    if settings.CLARITY_API_TOKEN:
        return settings.CLARITY_API_TOKEN
    try:
        from app.services.secret_store import SecretStore

        return await SecretStore().get("CLARITY_API_TOKEN")
    except Exception as exc:  # noqa: BLE001 — store outage must not kill the sweep
        logger.warning("clarity token read failed: %s", exc)
        return None


async def _fetch(token: str, days: int) -> list[dict[str, Any]]:
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{_API_BASE}/project-live-insights",
            params={
                "numOfDays": days,
                "dimension1": _DIMENSIONS[0],
                "dimension2": _DIMENSIONS[1],
                "dimension3": _DIMENSIONS[2],
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, list) else []


async def sync_clarity(db: AsyncSession, days: int | None = None) -> dict[str, Any]:
    """Pull the 3-dimension Clarity cross into one ``clarity_insights`` event.

    Upserts keyed ``clarity:live:{date}`` — each beat refreshes the rolling
    window rather than appending duplicates.
    """
    window = days or settings.CLARITY_NUM_DAYS
    token = await _token()
    if not token:
        return {"ok": False, "error": "CLARITY_API_TOKEN not configured"}
    try:
        team_id = uuid.UUID(settings.CLARITY_TEAM_ID)
    except (ValueError, AttributeError):
        return {"ok": False, "error": f"CLARITY_TEAM_ID invalid: {settings.CLARITY_TEAM_ID}"}

    today = date.today()
    try:
        rows = await _fetch(token, window)
    except Exception as exc:  # noqa: BLE001 — one failure never aborts the beat chain
        logger.warning("clarity fetch failed: %s", exc)
        return {"ok": False, "error": str(exc)[:200]}

    occurred = datetime.combine(today, datetime.min.time(), tzinfo=UTC)
    existing = (
        await db.execute(
            select(AnalyticsEvent).where(
                AnalyticsEvent.platform == "clarity",
                AnalyticsEvent.platform_event_id == f"clarity:live:{today.isoformat()}",
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = AnalyticsEvent(
            team_id=team_id,
            platform="clarity",
            event_type="clarity_insights",
            platform_event_id=f"clarity:live:{today.isoformat()}",
            occurred_at=occurred,
        )
        db.add(existing)
    existing.meta_data = {
        "project_id": settings.CLARITY_PROJECT_ID,
        "dimensions": list(_DIMENSIONS),
        "num_of_days": window,
        "rows": rows,
        "fetched_at": datetime.now(UTC).isoformat(),
    }
    await db.commit()
    return {"ok": True, "rows": len(rows), "event": existing.platform_event_id}
