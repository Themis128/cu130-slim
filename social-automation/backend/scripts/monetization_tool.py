#!/usr/bin/env python3
# ruff: noqa: E402
"""Monetization-readiness report — evaluates every connected social account
against its platform's creator-program thresholds (FB Stars, TikTok Creator
Rewards, X Ads Revenue Share, IG Subscriptions/Gifts).

Metrics come from live platform API calls where possible and from
follower_snapshots for counts APIs can't reach (personal FB profile) and
for the 30-day-hold / trend calculations.

Run inside the social-api container:

    docker exec social-api python3 /app/scripts/monetization_tool.py <cmd>

Commands:
    report      full per-platform monetization-readiness table
    growth      follower-snapshot trend per account (last 30d, net/day)

Never prints tokens.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta

for path in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if path not in sys.path and os.path.isdir(os.path.join(path, "app")):
        sys.path.insert(0, path)


async def _accounts() -> list:
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.social_account import SocialAccount

    async with async_session_maker() as db:
        result = await db.execute(select(SocialAccount).where(SocialAccount.status == "active"))
        return list(result.scalars().all())


async def _snapshots(account, days: int = 60) -> list[tuple[datetime, int]]:
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.analytics import FollowerSnapshot

    cutoff = datetime.now(UTC) - timedelta(days=days)
    async with async_session_maker() as db:
        rows = await db.execute(
            select(FollowerSnapshot.captured_at, FollowerSnapshot.followers)
            .where(
                FollowerSnapshot.social_account_id == account.id,
                FollowerSnapshot.captured_at >= cutoff,
            )
            .order_by(FollowerSnapshot.captured_at)
        )
        return [(r[0], r[1]) for r in rows.all()]


def _daily_gain(snaps: list[tuple[datetime, int]], days: int = 14) -> float:
    recent = [(t, n) for t, n in snaps if t >= datetime.now(UTC) - timedelta(days=days)]
    if len(recent) < 2:
        return 0.0
    span = max((recent[-1][0] - recent[0][0]).days, 1)
    return (recent[-1][1] - recent[0][1]) / span


async def cmd_report() -> None:
    from app.db.session import async_session_maker
    from app.services.monetization import (
        FUNNEL_ONLY,
        days_to_goal,
        evaluate_program,
        gather_account_metrics,
    )

    accounts = await _accounts()
    async with async_session_maker() as db:
        for a in accounts:
            platform = a.platform
            handle = f"@{a.username}" if a.username else a.account_id[:12]
            print(f"\n{platform.upper()}  {handle}  ({str(a.id)[:8]})")

            # Same gather path as the gates.json export — scope guards and
            # all, so the tool can't drift into guaranteed-401 calls.
            metrics = await gather_account_metrics(db, a)
            followers = metrics.get("followers")
            live_followers = metrics.get("followers_live")
            gain = metrics.get("gain_per_day") or 0.0

            report = evaluate_program(platform, metrics, account_type=a.account_type)
            if report is None:
                print(f"  {FUNNEL_ONLY.get(platform, 'no monetization program')}")
                if followers is not None:
                    print(f"  followers: {followers}  ({'live' if live_followers else 'snapshot'}, +{gain:.1f}/day)")
                continue

            print(f"  program: {report.program}")
            for c in report.criteria:
                mark = "✓" if c.met is True else ("✗" if c.met is False else "?")
                cur = c.current if c.current is not None else "—"
                print(f"  {mark} {c.name}: {cur} (needs {c.target})  {c.note}")
            eta = days_to_goal(followers or 0, 500, gain) if platform == "facebook" else None
            if followers is not None:
                eta_txt = f"  ~{eta}d to goal at current pace" if eta else "  (not growing at current pace)"
                print(f"  followers: {followers}  ({'live' if live_followers else 'snapshot'}, {gain:+.1f}/day){eta_txt}")


async def cmd_growth() -> None:
    for a in await _accounts():
        snaps = await _snapshots(a, days=30)
        handle = f"@{a.username}" if a.username else a.account_id[:12]
        if not snaps:
            print(f"{a.platform:10s} {handle:24s} no snapshots")
            continue
        first, last = snaps[0], snaps[-1]
        gain = _daily_gain(snaps)
        print(f"{a.platform:10s} {handle:24s} {first[1]:>6} → {last[1]:>6} ({gain:+.2f}/day over {len(snaps)} snapshots)")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cmd", choices=("report", "growth"))
    args = parser.parse_args()
    if args.cmd == "report":
        await cmd_report()
    elif args.cmd == "growth":
        await cmd_growth()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
