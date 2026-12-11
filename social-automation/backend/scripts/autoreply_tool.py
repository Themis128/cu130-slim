#!/usr/bin/env python3
# ruff: noqa: E402
"""comment-autoreply ops CLI — status, evidence, and dry-run probing for the
full-auto inbound-comment-reply lane (PR #3625, owner directive 2026-12-12).

Run inside the social-api container:

    docker exec social-api python3 /app/scripts/autoreply_tool.py <cmd>

Commands:
    status        lane config + outcome breakdown (24h / 7d) per platform
    recent        the last N replies posted, newest first
    escalations   sensitive comments awaiting owner judgment (alerted, not answered)
    probe         dry-run: what the next sweep would see per platform (no writes)
    failures      post-failed / draft-failed rows with reasons (scope/permission triage)

Never prints tokens. Read-only except probe's API list calls.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta

for path in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if os.path.isdir(os.path.join(path, "app")) and path not in sys.path:
        sys.path.insert(0, path)


def _fmt_ts(dt) -> str:
    if not dt:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%m-%d %H:%MZ")


def _db():
    from app.db.session import async_session_maker

    return async_session_maker()


async def _events(db, hours: int):
    from sqlalchemy import select

    from app.models.analytics import AnalyticsEvent

    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    rows = (
        (
            await db.execute(
                select(AnalyticsEvent)
                .where(
                    AnalyticsEvent.event_type == "comment_autoreply",
                    AnalyticsEvent.created_at >= cutoff,
                )
                .order_by(AnalyticsEvent.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def cmd_status() -> None:
    from app.services import comment_autoreply as car

    print("== config ==")
    print(f"  enabled        : {car.autoreply_enabled()}")
    print(f"  platforms      : {sorted(car.autoreply_platforms())}")
    print(f"  caps           : {car.max_per_run()}/run, {car.max_per_hour()}/hour, posts<{car.max_post_age_days()}d")
    async with _db() as db:
        for hours, label in ((24, "24h"), (168, "7d")):
            events = await _events(db, hours)
            by: dict[tuple[str, str], int] = {}
            for e in events:
                key = (e.platform or "?", (e.meta_data or {}).get("outcome") or "?")
                by[key] = by.get(key, 0) + 1
            print(f"== outcomes {label} ==")
            if not by:
                print("  (no comment_autoreply events)")
            for (plat, outcome), n in sorted(by.items()):
                print(f"  {plat:<10} {outcome:<22} {n}")
            last = events[0].created_at if events else None
            print(f"  last event: {_fmt_ts(last)}")


async def cmd_recent(limit: int) -> None:
    async with _db() as db:
        events = await _events(db, 24 * 14)
    replied = [e for e in events if (e.meta_data or {}).get("outcome") == "replied"][:limit]
    print(f"== last {len(replied)} auto-replies ==")
    for e in replied:
        md = e.meta_data or {}
        print(f"  [{_fmt_ts(e.created_at)}] {e.platform} → {md.get('author', '?')} ({md.get('bucket', '?')})")
        print(f"    comment: {(md.get('comment') or '')[:110]}")
        print(f"    reply  : {(md.get('reply') or '')[:110]}")


async def cmd_escalations() -> None:
    async with _db() as db:
        events = await _events(db, 24 * 14)
    rows = [e for e in events if (e.meta_data or {}).get("outcome") == "alerted"]
    print(f"== sensitive comments awaiting owner ({len(rows)} in 14d) ==")
    for e in rows:
        md = e.meta_data or {}
        print(f"  [{_fmt_ts(e.created_at)}] {e.platform} {md.get('author', '?')}: {(md.get('text') or '')[:140]}")
    if not rows:
        print("  (none — clean)")


async def cmd_failures() -> None:
    async with _db() as db:
        events = await _events(db, 24 * 7)
    rows = [e for e in events if (e.meta_data or {}).get("outcome") in ("post-failed", "draft-failed")]
    print(f"== failures 7d ({len(rows)}) ==")
    for e in rows[:30]:
        md = e.meta_data or {}
        print(f"  [{_fmt_ts(e.created_at)}] {e.platform} {md.get('outcome')}: {(md.get('error') or md.get('reason') or '')[:150]}")
    if not rows:
        print("  (none — clean)")
    scope_hints = [e for e in rows if "permission" in str(e.meta_data).lower() or "403" in str(e.meta_data)]
    if scope_hints:
        print("  ⚠ permission/403 failures present — likely missing scope:")
        print("    instagram_manage_comments / pages_manage_engagement — check Meta App Review")


async def cmd_probe() -> None:
    """What would the next sweep see? Fetch-only, zero writes."""
    from sqlalchemy import select

    from app.models.social_account import SocialAccount
    from app.services import comment_autoreply as car

    if not car.autoreply_enabled():
        print("⚠ COMMENT_AUTOREPLY_ENABLED is false — the sweep no-ops until enabled")
    async with _db() as db:
        teams = (
            (
                await db.execute(
                    select(SocialAccount.team_id)
                    .where(
                        SocialAccount.platform.in_(["linkedin", "facebook", "instagram"]),
                        SocialAccount.status == "active",
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        for team_id in teams:
            for platform in ("linkedin", "facebook", "instagram"):
                if platform not in car.autoreply_platforms():
                    continue
                fetcher = car.FETCHERS.get(platform)
                try:
                    comments = await fetcher(db, team_id)
                except Exception as exc:
                    print(f"  {platform}: FETCH ERROR {exc!r}")
                    continue
                fresh = 0
                buckets: dict[str, int] = {}
                for c in comments:
                    if await car.already_processed(db, team_id, platform, c.get("comment_id") or ""):
                        continue
                    fresh += 1
                    b = car.classify_inbound(c.get("text") or "")
                    buckets[b] = buckets.get(b, 0) + 1
                print(f"  {platform}: {len(comments)} comments scanned, {fresh} unprocessed → {buckets or '{}'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status", "recent", "escalations", "probe", "failures"])
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()
    fn = {
        "status": cmd_status,
        "recent": lambda: cmd_recent(args.limit),
        "escalations": cmd_escalations,
        "probe": cmd_probe,
        "failures": cmd_failures,
    }[args.cmd]
    asyncio.run(fn())


if __name__ == "__main__":
    main()
