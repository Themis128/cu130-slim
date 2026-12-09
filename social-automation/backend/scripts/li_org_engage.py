#!/usr/bin/env python3
# ruff: noqa: E402
"""LinkedIn org-page (cloudless.gr) + member engagement ops — manual pass
over the LINKEDIN_ENGAGE_AUTHORS watchlist via the Community Management
REST API (no browser, no sidecar).

Mirrors the ``engage_linkedin_watchlist`` worker's safety contract:
same dedup ledger (``analytics_events.linkedin_engagement``), same daily
caps (``LINKEDIN_ENGAGE_MAX_REACTIONS_DAY`` default 10 member /
``LINKEDIN_ENGAGE_ORG_MAX_REACTIONS_DAY`` default 3 org /
``LINKEDIN_ENGAGE_MAX_COMMENTS_DAY`` default 3), same 72h age skip,
same warmup gate (skips writes while the sidecar circuit is armed).

    python scripts/li_org_engage.py status
    python scripts/li_org_engage.py posts [--authors urn:li:organization:X,...]
    python scripts/li_org_engage.py engage [--actor org|member|both]
                                        [--max N] [--reaction LIKE]
                                        [--dry] [--force]
    python scripts/li_org_engage.py react <post_urn> [--actor org]
                                        [--reaction APPRECIATION]
    python scripts/li_org_engage.py comment <post_urn> "text" [--actor member]

Error semantics (verified 2026-11-29):
  - ``react`` → 409 = already reacted by this actor (counts as done, not
    a failure). ``has_reaction`` 403s for the org actor — treat None as
    "unknown", rely on the journal + 409.
  - Only ``share``/``ugcPost``/``activity`` (non-group) URNs are actable;
    ``groupPost`` objects 422 — those are sidecar-lane-only.
  - ``--force`` bypasses the warmup gate; don't use it during a live
    restriction unless you are deliberately testing the lane.
"""

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

DEFAULT_WATCHLIST = (
    "urn:li:organization:407222",  # Cloudflare
    "urn:li:organization:1301808",  # Docker
    "urn:li:organization:1418841",  # GitHub
    "urn:li:organization:3477522",  # Databricks
    "urn:li:organization:11130470",  # OpenAI
    "urn:li:organization:7936402",  # Anthropic
    "urn:li:organization:16181286",  # Vercel
    "urn:li:organization:31546644",  # Supabase
)

ORG_NAMES = {
    "407222": "Cloudflare",
    "1301808": "Docker",
    "1418841": "GitHub",
    "3477522": "Databricks",
    "11130470": "OpenAI",
    "7936402": "Anthropic",
    "16181286": "Vercel",
    "31546644": "Supabase",
    "108614163": "cloudless.gr",
}

MAX_AGE_H = int(os.getenv("LINKEDIN_ENGAGE_MAX_AGE_H", "72"))


def _watchlist(args) -> list[str]:
    if args.authors:
        return [u.strip() for u in args.authors.split(",") if u.strip().startswith("urn:li:")]
    from app.worker.tasks.linkedin_engagement import _watchlist as _env_watchlist

    wl = _env_watchlist()
    return wl or list(DEFAULT_WATCHLIST)


def _post_urn(post: dict) -> str | None:
    from app.worker.tasks.linkedin_engagement import _post_urn as _f

    return _f(post)


def _post_age_h(post: dict) -> float | None:
    from app.worker.tasks.linkedin_engagement import _post_age_h as _f

    return _f(post)


def _name(author_urn: str) -> str:
    return ORG_NAMES.get(author_urn.rsplit(":", 1)[-1], author_urn)


async def _db_ctx():
    """(db, team_id, accounts{account_type: id}) — caller must db.close()."""
    from app.db.session import async_session_maker
    from app.models.social_account import SocialAccount
    from app.models.user import Team

    db = async_session_maker()
    team = (await db.execute(select(Team).limit(1))).scalars().first()
    accounts = {a.account_type: a.id for a in (await db.execute(select(SocialAccount).where(SocialAccount.platform == "linkedin"))).scalars().all()}
    return db, (team.id if team else None), accounts


async def _record(db, team_id, account_id, post_urn, action, detail):
    from app.worker.tasks.linkedin_engagement import _record as _r

    await _r(db, team_id, account_id, post_urn, action, detail)


async def _already_acted(db, team_id, urn) -> bool:
    from app.worker.tasks.linkedin_engagement import _already_acted as _f

    return await _f(db, team_id, urn)


async def _actions_today(db, team_id):
    from app.worker.tasks.linkedin_engagement import _actions_today as _f

    return await _f(db, team_id)


def _warmup() -> float:
    from app.worker.tasks.linkedin_engagement import _warmup_factor

    return _warmup_factor()


def _caps() -> tuple[int, int, int]:
    from app.worker.tasks import linkedin_engagement as t

    return t.MAX_REACTIONS_DAY, t.ORG_MAX_REACTIONS_DAY, t.MAX_COMMENTS_DAY


def _org_rx_today(db_events: list[dict]) -> int:
    return sum(1 for m in db_events if (m or {}).get("action") == "reaction" and (m or {}).get("actor") == "organization")


async def _org_events_today(db, team_id) -> list[dict]:
    from app.models.analytics import AnalyticsEvent

    day_ago = datetime.now(UTC) - timedelta(hours=24)
    rows = (
        (
            await db.execute(
                select(AnalyticsEvent.meta_data).where(
                    AnalyticsEvent.event_type == "linkedin_engagement",
                    AnalyticsEvent.team_id == team_id,
                    AnalyticsEvent.occurred_at >= day_ago,
                )
            )
        )
        .scalars()
        .all()
    )
    return [m or {} for m in rows]


async def cmd_status(args) -> int:
    from app.services import linkedin_feed

    db, team_id, _accounts = await _db_ctx()
    try:
        reactions, comments = await _actions_today(db, team_id)
        events = await _org_events_today(db, team_id)
        org_rx = _org_rx_today(events)
        max_rx, max_org_rx, max_cx = _caps()
        warmup = _warmup()
        ctx_org = await linkedin_feed._write_ctx("organization")
        ctx_member = await linkedin_feed._write_ctx("member")
        print("watchlist:", ", ".join(_name(u) for u in _watchlist(args)) or "(empty)")
        print(f"org actor:   {ctx_org[1] if ctx_org else 'NONE'}")
        print(f"member actor:{ctx_member[1] if ctx_member else 'NONE'}")
        print(f"writes gate: LINKEDIN_FEED_WRITES={os.getenv('LINKEDIN_FEED_WRITES', '?')} warmup={warmup}")
        print(
            f"today: member_reactions={reactions}/{int(max_rx * warmup)} "
            f"org_reactions={org_rx}/{int(max_org_rx * warmup)} comments={comments}/{int(max_cx * warmup)}"
        )
    finally:
        await db.close()
    return 0


async def cmd_posts(args) -> int:
    from app.services import linkedin_feed

    db, team_id, _accounts = await _db_ctx()
    try:
        for author in _watchlist(args):
            listing = await linkedin_feed.list_posts(author, count=args.count)
            posts = listing.get("posts") or []
            print(f"== {_name(author)} ({len(posts)} posts)")
            for p in posts:
                urn = _post_urn(p)
                age = _post_age_h(p)
                acted = await _already_acted(db, team_id, urn) if urn and team_id else False
                kind = (urn or "?").split(":")[-2] if urn and ":" in urn else "?"
                print(f"  {kind:8} {(age if age is not None else -1):6.1f}h {'acted' if acted else '     '} {urn}")
    finally:
        await db.close()
    return 0


async def _do_react(actor: str, urn: str, rtype: str, dry: bool) -> dict[str, Any]:
    if dry:
        return {"dry": True, "actor": actor, "root": urn, "reactionType": rtype}
    from app.services import linkedin_feed

    return await linkedin_feed.react(actor, urn, rtype)


async def cmd_engage(args) -> int:
    max_rx, max_org_rx, _max_cx = _caps()
    warmup = _warmup()
    if warmup <= 0 and not args.force:
        print("warmup_factor=0.0 — sidecar circuit armed; writes gated off (use --force to override)")
        return 0

    eff_warmup = 1.0 if args.force else warmup
    budget_member = int(max_rx * eff_warmup)
    budget_org = int(max_org_rx * eff_warmup)
    if args.max:
        budget_member = min(budget_member, args.max)
        budget_org = min(budget_org, args.max)

    db, team_id, accounts = await _db_ctx()
    try:
        reactions_today, _comments = await _actions_today(db, team_id)
        org_rx_today = _org_rx_today(await _org_events_today(db, team_id))
        stats: dict[str, Any] = {"scanned": 0, "member_rx": 0, "org_rx": 0, "dedup": 0, "age": 0, "cap": 0, "errors": []}
        actors = {"member"} if args.actor == "member" else ({"organization"} if args.actor == "org" else {"member", "organization"})

        for author in _watchlist(args):
            listing = await (await _feed()).list_posts(author, count=args.count)
            posts = listing.get("posts") or []
            if listing.get("status") not in (None, 200):
                stats["errors"].append(f"{author}: list_posts {listing.get('status')}")
                continue
            for post in posts:
                urn = _post_urn(post)
                if not urn:
                    continue
                stats["scanned"] += 1
                age = _post_age_h(post)
                if age is not None and age > MAX_AGE_H:
                    stats["age"] += 1
                    continue
                if await _already_acted(db, team_id, urn):
                    stats["dedup"] += 1
                    continue
                did = False
                if "member" in actors and reactions_today < budget_member:
                    r = await _do_react("member", urn, args.reaction, args.dry)
                    if r.get("ok") or r.get("dry"):
                        reactions_today += 1
                        stats["member_rx"] += 1
                        did = True
                        if not args.dry:
                            await _record(db, team_id, accounts.get("person"), urn, "reaction", {"actor": "member", "type": args.reaction, "result": r})
                    elif r.get("status") == 409:
                        did = True  # already reacted — journal to stop rescanning
                        await _record(db, team_id, accounts.get("person"), urn, "reaction", {"actor": "member", "type": args.reaction, "result": r})
                    else:
                        stats["errors"].append(f"member react {urn[:60]}: {r.get('error') or r.get('status')}")
                if "organization" in actors and org_rx_today < budget_org:
                    r = await _do_react("organization", urn, "LIKE", args.dry)
                    if r.get("ok") or r.get("dry"):
                        org_rx_today += 1
                        stats["org_rx"] += 1
                        did = True
                        if not args.dry:
                            await _record(db, team_id, accounts.get("organization"), urn, "reaction", {"actor": "organization", "type": "LIKE", "result": r})
                    elif r.get("status") == 409:
                        did = True
                        await _record(db, team_id, accounts.get("organization"), urn, "reaction", {"actor": "organization", "type": "LIKE", "result": r})
                    else:
                        stats["errors"].append(f"org react {urn[:60]}: {r.get('error') or r.get('status')}")
                if not did:
                    stats["cap"] += 1
        print(stats)
    finally:
        await db.close()
    return 0


async def _feed():
    from app.services import linkedin_feed

    return linkedin_feed


async def cmd_react(args) -> int:
    r = await _do_react(args.actor, args.urn, args.reaction, args.dry)
    print(r)
    return 0 if (r.get("ok") or r.get("dry") or r.get("status") == 409) else 1


async def cmd_comment(args) -> int:
    from app.services import linkedin_feed

    r = {"dry": True, "text": args.text[:80]} if args.dry else await linkedin_feed.comment(args.actor, args.urn, args.text)
    print(r)
    return 0 if (r.get("ok") or r.get("dry")) else 1


def main() -> int:
    p = argparse.ArgumentParser(description="LinkedIn org/member engagement ops CLI")
    p.add_argument("--authors", help="comma list of urn:li:organization:/person URNs (default: env or built-in watchlist)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("posts")
    s.add_argument("--count", type=int, default=5)
    s = sub.add_parser("engage")
    s.add_argument("--actor", choices=["org", "member", "both"], default="both")
    s.add_argument("--max", type=int, default=0, help="cap total reactions this run")
    s.add_argument("--count", type=int, default=5, help="posts to scan per author")
    s.add_argument("--reaction", default="LIKE", choices=["LIKE", "PRAISE", "INTEREST", "APPRECIATION"])
    s.add_argument("--dry", action="store_true")
    s.add_argument("--force", action="store_true", help="bypass warmup gate")
    s = sub.add_parser("react")
    s.add_argument("urn")
    s.add_argument("--actor", choices=["org", "member"], default="org")
    s.add_argument("--reaction", default="LIKE")
    s.add_argument("--dry", action="store_true")
    s = sub.add_parser("comment")
    s.add_argument("urn")
    s.add_argument("text")
    s.add_argument("--actor", choices=["org", "member"], default="member")
    s.add_argument("--dry", action="store_true")
    args = p.parse_args()

    if args.cmd == "react" and args.actor == "org":
        args.actor = "organization"
    if args.cmd == "comment" and args.actor == "org":
        args.actor = "organization"

    fn = {"status": cmd_status, "posts": cmd_posts, "engage": cmd_engage, "react": cmd_react, "comment": cmd_comment}[args.cmd]
    return asyncio.run(fn(args))


if __name__ == "__main__":
    sys.exit(main())
