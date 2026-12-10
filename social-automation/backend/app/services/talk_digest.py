"""Datalake → Nextcloud Talk reporting lane.

Owner directive 2026-12-09: datalake insights must surface into the Talk
rooms — the owner reads reports where the comms layer lives, not in email
alone. This service renders a compact daily digest from the live tables
(the same source the lake snapshots export) and posts it to the Talk ops
room. Anomaly lines always carry their data backing; nothing is fabricated —
every number comes from a query in this module.

Pure-function core (``render_digest``) is unit-testable without a DB;
``collect_digest_data`` / ``post_talk_digest`` are the async boundaries.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Drill-down base — the dashboard the owner opens from a digest line.
DASHBOARD_BASE = "https://social.cloudless.gr"


def render_digest(data: dict[str, Any], *, now: datetime | None = None) -> str:
    """Render the digest text from collected data. Pure — no I/O.

    ``data`` keys (all optional, missing sections are omitted):
      follower_deltas: [{platform, followers, delta7d}]
      engagement_24h: {platform: {action: count}}
      published_24h / published_7d: int
      failures_24h: [{platform, action, count}]
      queue_depth: int
    """
    now = now or datetime.now(UTC)
    lines: list[str] = []
    lines.append(f"Cloudless datalake digest — {now:%Y-%m-%d}")

    deltas = data.get("follower_deltas") or []
    if deltas:
        parts = []
        for d in sorted(deltas, key=lambda x: x.get("platform") or ""):
            delta = d.get("delta7d")
            sign = "+" if (delta or 0) >= 0 else ""
            parts.append(f"{d['platform']} {d.get('followers', '?')} ({sign}{delta} 7d)")
        lines.append("Followers: " + " · ".join(parts))

    eng = data.get("engagement_24h") or {}
    if eng:
        total = sum(sum(actions.values()) for actions in eng.values())
        per = ", ".join(f"{p} {sum(a.values())}" for p, a in sorted(eng.items()))
        lines.append(f"Engagement acts 24h: {total} ({per})")

    p24 = data.get("published_24h")
    p7 = data.get("published_7d")
    if p24 is not None or p7 is not None:
        lines.append(f"Published: {p24 or 0} posts 24h · {p7 or 0} posts 7d")

    qd = data.get("queue_depth")
    if qd is not None:
        lines.append(f"Publish queue depth: {qd}")

    failures = data.get("failures_24h") or []
    if failures:
        lines.append("Anomalies 24h:")
        for f in sorted(failures, key=lambda x: -(x.get("count") or 0))[:5]:
            lines.append(f"- {f['platform']} {f['action']}: {f['count']} failed — drill down {DASHBOARD_BASE}/analytics")
    else:
        lines.append("Anomalies 24h: none")

    return "\n".join(lines)


async def collect_digest_data(db: AsyncSession, team_id: UUID) -> dict[str, Any]:
    """Collect the digest inputs from live tables. Read-only."""
    now = datetime.now(UTC)
    day_ago = now - timedelta(hours=24)
    week_ago = now - timedelta(days=7)
    data: dict[str, Any] = {}

    # Follower deltas — latest snapshot per account vs the snapshot closest
    # to 7 days ago, grouped to platform level.
    try:
        rows = (
            await db.execute(
                text("""
            WITH latest AS (
                SELECT DISTINCT ON (social_account_id)
                    social_account_id, followers, captured_at
                FROM follower_snapshots
                WHERE team_id = :team
                ORDER BY social_account_id, captured_at DESC
            ),
            week AS (
                SELECT DISTINCT ON (social_account_id)
                    social_account_id, followers
                FROM follower_snapshots
                WHERE team_id = :team AND captured_at <= :week_ago
                ORDER BY social_account_id, captured_at DESC
            )
            SELECT sa.platform, l.followers, l.followers - COALESCE(w.followers, l.followers) AS delta
            FROM latest l
            JOIN social_accounts sa ON sa.id = l.social_account_id
            LEFT JOIN week w ON w.social_account_id = l.social_account_id
        """),
                {"team": team_id, "week_ago": week_ago},
            )
        ).all()
        per_platform: dict[str, dict[str, int]] = {}
        for platform, followers, delta in rows:
            agg = per_platform.setdefault(platform, {"followers": 0, "delta7d": 0})
            agg["followers"] += int(followers or 0)
            agg["delta7d"] += int(delta or 0)
        data["follower_deltas"] = [{"platform": p, **v} for p, v in per_platform.items()]
    except Exception as exc:  # noqa: BLE001 — section omitted, never fatal
        logger.warning("talk digest follower section failed: %s", exc)

    # Engagement acts 24h.
    try:
        rows = (
            await db.execute(
                text("""
            SELECT platform, action, count(*) FROM engagement_actions
            WHERE acted_at >= :since AND status = 'acted'
            GROUP BY platform, action
        """),
                {"since": day_ago},
            )
        ).all()
        eng: dict[str, dict[str, int]] = {}
        for platform, action, count in rows:
            eng.setdefault(platform, {})[action] = int(count)
        data["engagement_24h"] = eng
    except Exception as exc:  # noqa: BLE001
        logger.warning("talk digest engagement section failed: %s", exc)

    # Failure anomalies 24h.
    try:
        rows = (
            await db.execute(
                text("""
            SELECT platform, action, count(*) FROM engagement_actions
            WHERE created_at >= :since AND status = 'failed'
            GROUP BY platform, action
        """),
                {"since": day_ago},
            )
        ).all()
        data["failures_24h"] = [{"platform": p, "action": a, "count": int(c)} for p, a, c in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("talk digest failure section failed: %s", exc)

    # Publish counts.
    try:
        for key, since in (("published_24h", day_ago), ("published_7d", week_ago)):
            count = (
                await db.execute(
                    text("""
                SELECT count(*) FROM posts
                WHERE team_id = :team AND status = 'published' AND published_at >= :since
            """),
                    {"team": team_id, "since": since},
                )
            ).scalar()
            data[key] = int(count or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("talk digest publish section failed: %s", exc)

    # Queue depth.
    try:
        count = (
            await db.execute(
                text("""
            SELECT count(*) FROM publish_queue WHERE status IN ('pending', 'scheduled')
        """)
            )
        ).scalar()
        data["queue_depth"] = int(count or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("talk digest queue section failed: %s", exc)

    return data


async def post_talk_digest(db: AsyncSession, team_id: UUID) -> dict[str, Any]:
    """Collect, render, post to the Talk ops room. Never raises — the digest
    is advisory and must never take down the beat."""
    from app.core.config import get_settings
    from app.services.nextcloud_talk import post_to_room, talk_enabled

    if not talk_enabled():
        return {"posted": False, "reason": "talk disabled"}

    data = await collect_digest_data(db, team_id)
    body = render_digest(data)
    room = (get_settings().NEXTCLOUD_TALK_ROOM or "").strip()
    if not room:
        return {"posted": False, "reason": "no ops room configured", "preview": body[:200]}

    posted = await post_to_room(room, body)
    return {"posted": posted, "sections": sorted(data.keys()), "chars": len(body)}


async def run_talk_digest_for_all_teams(db: AsyncSession) -> list[dict[str, Any]]:
    """Fan-out over teams — mirrors the other digest lanes."""
    from app.models.user import Team

    teams = (await db.execute(select(Team.id))).scalars().all()
    results = []
    for team_id in teams:
        try:
            results.append({"team_id": str(team_id), **await post_talk_digest(db, team_id)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("talk digest failed for team %s: %s", team_id, exc)
            results.append({"team_id": str(team_id), "posted": False, "error": str(exc)[:120]})
    return results
