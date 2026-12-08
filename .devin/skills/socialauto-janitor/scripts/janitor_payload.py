#!/usr/bin/env python3
"""janitor_payload.py — executed INSIDE the social-api container.

Usage: docker exec -i -w /app social-api python - <command> [args]

Commands:
  media-orphans [--pattern REGEX] [--older-than-hours H] [--apply]
  queue-status
  queue-requeue <post_id_prefix> [--delay-minutes M] [--apply]
  zombie-targets [--apply]
  stale-drafts [--apply] [--older-than-hours H]
  fixtures [--apply]
  accounts
  test-tenants [--apply]   # purge E2E/test teams + users + their team-scoped rows
"""
from __future__ import annotations

import asyncio
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app")

from sqlalchemy import func, select, cast, String, update
from app.db.session import async_session_maker
from app.models.content import Post, MediaAsset, PostTarget
from app.models.queue import PublishQueue
from app.models.social_account import SocialAccount


def _args():
    return sys.argv[1:]


def _flag(args, name):
    return name in args


def _opt(args, name, default):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return default


async def media_orphans(args):
    pattern = _opt(args, "--pattern", "")
    hours = float(_opt(args, "--older-than-hours", "24"))
    apply_ = _flag(args, "--apply")
    rx = re.compile(pattern) if pattern else None
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with async_session_maker() as db:
        referenced = set(
            (await db.execute(
                select(func.unnest(Post.media_ids)).where(Post.media_ids.isnot(None))
            )).scalars().all()
        )
        rows = (await db.execute(
            select(MediaAsset).where(
                MediaAsset.is_archived.is_(False),
                MediaAsset.created_at < cutoff,
            )
        )).scalars().all()
        orphans = []
        for a in rows:
            if a.id in referenced:
                continue
            if rx and not rx.search(a.filename or ""):
                continue
            orphans.append(a)
        print(f"unreferenced assets older than {hours}h matching /{pattern or '.*'}/: {len(orphans)}")
        for a in orphans[:50]:
            print(f"  {a.id}  {a.filename}  {a.created_at}  {(a.public_url or '')[:70]}")
        if len(orphans) > 50:
            print(f"  ... and {len(orphans) - 50} more")
        if apply_ and orphans:
            ids = [a.id for a in orphans]
            await db.execute(
                update(MediaAsset).where(MediaAsset.id.in_(ids)).values(is_archived=True)
            )
            await db.commit()
            print(f"ARCHIVED {len(ids)} assets")
        elif orphans:
            print("dry-run — pass --apply to archive")


async def queue_status(_args):
    async with async_session_maker() as db:
        rows = (await db.execute(
            select(PublishQueue.status, func.count())
            .group_by(PublishQueue.status)
        )).all()
        for st, n in rows:
            print(f"  {st}: {n}")
        stuck = (await db.execute(
            select(PublishQueue, SocialAccount.platform)
            .join(SocialAccount, SocialAccount.id == PublishQueue.social_account_id)
            .where(PublishQueue.status.in_(["pending", "processing", "failed"]))
            .order_by(PublishQueue.scheduled_at)
        )).all()
        print("open rows:")
        for q, plat in stuck[:40]:
            print(f"  {str(q.id)[:8]} post={str(q.post_id)[:8]} {plat} "
                  f"{q.status} att={q.attempts} sched={q.scheduled_at}")


async def queue_requeue(args):
    prefix = args[0] if args else ""
    delay = float(_opt(args, "--delay-minutes", "60"))
    apply_ = _flag(args, "--apply")
    async with async_session_maker() as db:
        posts = (await db.execute(
            select(Post).where(cast(Post.id, String).like(f"{prefix}%"))
        )).scalars().all()
        if not posts:
            print("no post matching prefix"); return
        p = posts[0]
        rows = (await db.execute(
            select(PublishQueue)
            .where(PublishQueue.post_id == p.id, PublishQueue.status == "failed")
            .order_by(PublishQueue.scheduled_at.desc())
        )).scalars().all()
        if not rows:
            print(f"post {p.id} has no failed queue rows"); return
        latest = rows[0]
        when = datetime.now(timezone.utc) + timedelta(minutes=delay)
        print(f"post={p.id} queue_row={latest.id} -> pending at {when.isoformat()}")
        if apply_:
            await db.execute(
                update(PublishQueue)
                .where(PublishQueue.id == latest.id)
                .values(status="pending", scheduled_at=when, attempts=0,
                        locked_at=None, locked_by=None)
            )
            await db.commit()
            print("requeued")
        else:
            print("dry-run — pass --apply")


_FIXTURE_RE = re.compile(r"(e2e|fixture|seeded|test post|dummy|lorem)", re.I)


async def fixtures(args):
    apply_ = _flag(args, "--apply")
    async with async_session_maker() as db:
        posts = (await db.execute(
            select(Post).where(Post.status.in_(["draft", "scheduled", "failed", "review"]))
        )).scalars().all()
        hits = []
        for p in posts:
            text = p.content_text or ""
            if not _FIXTURE_RE.search(text):
                continue
            n_targets = (await db.execute(
                select(func.count()).select_from(PostTarget)
                .where(PostTarget.post_id == p.id)
            )).scalar_one()
            if n_targets == 0:
                hits.append(p)
        print(f"targetless fixture-like posts: {len(hits)}")
        for p in hits:
            print(f"  {p.id} status={p.status} sched={p.scheduled_at} "
                  f"head={(p.content_text or '')[:50]!r}")
        if apply_ and hits:
            ids = [p.id for p in hits]
            await db.execute(
                update(Post).where(Post.id.in_(ids)).values(status="archived")
            )
            await db.commit()
            print(f"ARCHIVED {len(ids)} posts")
        elif hits:
            print("dry-run — pass --apply to archive")


async def zombie_targets(args):
    """pending post_targets on dead posts with no open queue row -> skipped.

    Signature: posts.status IN ('failed','archived') while post_targets stay
    'pending' — they re-appear in every sweep as work that can never finish.
    A pending/processing publish_queue row means a retry is in flight —
    those targets are live, not zombies, and are left alone.
    """
    apply_ = _flag(args, "--apply")
    async with async_session_maker() as db:
        dead_posts = (await db.execute(
            select(Post.id).where(Post.status.in_(["failed", "archived"]))
        )).scalars().all()
        open_posts = set((await db.execute(
            select(PublishQueue.post_id).where(
                PublishQueue.status.in_(["pending", "processing"]))
        )).scalars().all())
        zombie_ids = set(dead_posts) - open_posts
        rows = (await db.execute(
            select(PostTarget, SocialAccount.platform)
            .join(SocialAccount, SocialAccount.id == PostTarget.social_account_id)
            .where(PostTarget.post_id.in_(zombie_ids), PostTarget.status == "pending")
        )).all() if zombie_ids else []
        print(f"zombie pending targets on dead posts: {len(rows)}")
        for t, plat in rows[:50]:
            print(f"  target={t.id} post={str(t.post_id)[:8]} {plat}")
        if apply_ and rows:
            ids = [t.id for t, _ in rows]
            await db.execute(
                update(PostTarget).where(PostTarget.id.in_(ids)).values(
                    status="skipped",
                    error_message="skipped by janitor zombie-targets: post is "
                                  "failed/archived with no open queue row",
                )
            )
            await db.commit()
            print(f"SKIPPED {len(ids)} targets")
        elif rows:
            print("dry-run — pass --apply to skip")


_STALE_RE = re.compile(
    r"\b(today|tonight|this morning|yesterday|right now|happening now|"
    r"this week|day\s+\d+)\b", re.I)


async def stale_drafts(args):
    """Draft posts carrying day-relative copy that has already gone stale.

    'Today's challenge…'/'Day 20…' drafts left unscheduled publish wrong
    content if picked up later. --apply flips status to 'review' (UI
    review lane — needs fresh copy or a human sign-off, not deletion).
    """
    apply_ = _flag(args, "--apply")
    hours = float(_opt(args, "--older-than-hours", "24"))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with async_session_maker() as db:
        posts = (await db.execute(
            select(Post).where(Post.status == "draft", Post.created_at < cutoff)
        )).scalars().all()
        hits = [p for p in posts if _STALE_RE.search(p.content_text or "")]
        print(f"day-stamped drafts older than {hours}h: {len(hits)}")
        for p in hits[:50]:
            m = _STALE_RE.search(p.content_text or "")
            print(f"  {p.id} marker={m.group(0)!r} head={(p.content_text or '')[:50]!r}")
        if apply_ and hits:
            ids = [p.id for p in hits]
            await db.execute(
                update(Post).where(Post.id.in_(ids)).values(status="review")
            )
            await db.commit()
            print(f"MOVED {len(ids)} posts to review")
        elif hits:
            print("dry-run — pass --apply to move to review")


async def accounts(_args):
    async with async_session_maker() as db:
        rows = (await db.execute(select(SocialAccount))).scalars().all()
        bad = [a for a in rows if (a.status or "") not in ("active", "connected", "ok")]
        print(f"accounts: {len(rows)} total, {len(bad)} non-active")
        for a in bad:
            print(f"  {a.platform:12s} {a.username or a.account_id} status={a.status} id={a.id}")


TEST_TEAM_WHERE = "name LIKE '%E2E%' OR name LIKE '%Test%'"

# Team-scoped tables audited 2026-12-08 against information_schema — every table
# carrying a team_id column where test artifacts can accumulate.
TEST_TENANT_TABLES = [
    "ai_usage_logs", "analytics_events", "audit_logs", "ai_providers", "brands",
    "email_campaigns", "email_logs", "email_recipients", "prompt_templates",
    "posts", "media_assets", "media_collections", "generated_workflows",
    "content_briefs", "content_prompt_templates", "digital_cards", "pillars",
    "ad_campaign_snapshots", "ad_daily_metrics", "ad_demographic_segments",
    "agency_audits", "agency_projects", "agency_proposals", "billing_events",
    "follower_snapshots", "funnel_decisions", "funnel_persons",
    "funnel_stage_snapshots", "inbox_snapshots", "leads", "linkedin_ad_intel",
    "post_analytics_snapshots", "site_traffic_daily", "social_accounts",
    "survey_responses", "talk_rooms", "telegram_channel_messages",
    "web_analytics_configs", "web_analytics_events", "whatsapp_messages",
    "email_suppressions",
]


async def test_tenants(args):
    """Report/purge E2E+Test teams, their memberships, users, and team-scoped rows.

    Test artifacts are disposable by definition (re-running the suite regenerates
    them) — unlike other janitor commands this DELETEs rather than archives,
    because teams/users have no archive flag. Dry-run prints exact counts.
    Safety: users that also belong to a non-test team are never deleted.
    """
    apply_ = _flag(args, "--apply")
    from sqlalchemy import text
    tt = f"SELECT id FROM teams WHERE {TEST_TEAM_WHERE}"
    async with async_session_maker() as db:
        teams = (await db.execute(
            text(f"SELECT id, name FROM teams WHERE {TEST_TEAM_WHERE}")
        )).all()
        if not teams:
            print("test-tenants: clean — no E2E/test teams found")
            return
        print(f"test-tenants: {len(teams)} test teams found")
        counts = {}
        for tbl in TEST_TENANT_TABLES:
            try:
                n = (await db.execute(text(
                    f"SELECT count(*) FROM {tbl} WHERE team_id IN ({tt})"
                ))).scalar()
                if n:
                    counts[tbl] = n
            except Exception as exc:  # table may not exist in older schemas
                print(f"  (skip {tbl}: {type(exc).__name__})")
                await db.rollback()
        members = (await db.execute(text(
            f"SELECT count(*) FROM team_members WHERE team_id IN ({tt})"
        ))).scalar()
        users = (await db.execute(text(
            f"SELECT count(DISTINCT user_id) FROM team_members WHERE team_id IN ({tt})"
        ))).scalar()
        entangled = (await db.execute(text(
            f"SELECT count(*) FROM team_members tm WHERE tm.user_id IN "
            f"(SELECT DISTINCT user_id FROM team_members WHERE team_id IN ({tt})) "
            f"AND tm.team_id NOT IN ({tt})"
        ))).scalar()
        for tbl in sorted(counts):
            print(f"  {tbl}: {counts[tbl]}")
        print(f"  team_members: {members}")
        print(f"  teams: {len(teams)}  users: {users}  entangled-in-real-teams: {entangled}")
        if not apply_:
            print("DRY RUN — pass --apply to purge")
            return
        if entangled:
            print("REFUSING: test users hold memberships in non-test teams — inspect manually")
            return
        # capture test user ids BEFORE memberships go away
        test_user_ids = [str(r[0]) for r in (await db.execute(text(
            f"SELECT DISTINCT user_id FROM team_members WHERE team_id IN ({tt})"
        ))).all()]
        for tbl in TEST_TENANT_TABLES:
            try:
                await db.execute(text(f"DELETE FROM {tbl} WHERE team_id IN ({tt})"))
            except Exception:
                await db.rollback()
        await db.execute(text(f"DELETE FROM team_members WHERE team_id IN ({tt})"))
        if test_user_ids:
            # ids originate from the DB itself; validate uuid shape before interpolating
            assert all(re.fullmatch(r"[0-9a-fA-F-]{36}", u) for u in test_user_ids)
            arr = ",".join(f"'{u}'" for u in test_user_ids)
            await db.execute(text(f"DELETE FROM users WHERE id = ANY(ARRAY[{arr}]::uuid[])"))
        await db.execute(text(f"DELETE FROM teams WHERE {TEST_TEAM_WHERE}"))
        await db.commit()
        print("test-tenants: purge applied")


async def main():
    args = _args()
    cmd = args[0] if args else "help"
    rest = args[1:]
    if cmd == "media-orphans":
        await media_orphans(rest)
    elif cmd == "queue-status":
        await queue_status(rest)
    elif cmd == "queue-requeue":
        await queue_requeue(rest)
    elif cmd == "zombie-targets":
        await zombie_targets(rest)
    elif cmd == "stale-drafts":
        await stale_drafts(rest)
    elif cmd == "fixtures":
        await fixtures(rest)
    elif cmd == "accounts":
        await accounts(rest)
    elif cmd == "test-tenants":
        await test_tenants(rest)
    else:
        print(__doc__)


asyncio.run(main())
