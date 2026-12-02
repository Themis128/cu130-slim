#!/usr/bin/env python3
# ruff: noqa: E402
"""Seed Instagram business-growth candidates into the engagement pipeline.

Run inside the social-api container:

    docker exec social-api python3 /app/scripts/ig_growth_orchestrator.py --dry-run
    docker exec social-api python3 /app/scripts/ig_growth_orchestrator.py --execute

Defaults to a dry run. ``--execute`` only seeds engagement_candidates; the
existing 10-minute engagement-dispatch beat applies scoring, quality gates,
caps, human approval, actor dispatch, and audit rows. Official API likes are
the only automatic IG act; follows/comments remain phone/manual lane acts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

for path in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if path not in sys.path and os.path.isdir(os.path.join(path, "app")):
        sys.path.insert(0, path)

# Ops scripts must emit parseable JSON even when the API container runs with
# DEBUG=true (which otherwise echoes every SQLAlchemy statement to stdout).
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def _csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


async def _instagram_accounts() -> list:
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.social_account import SocialAccount

    async with async_session_maker() as db:
        result = await db.execute(select(SocialAccount).where(SocialAccount.platform == "instagram"))
        return list(result.scalars().all())


def _client_for(account):
    from app.core.security import decrypt_token
    from app.services.instagram_api import InstagramAPIClient

    enc = account.access_token_enc
    token = decrypt_token(enc if isinstance(enc, bytes) else enc.encode())
    return InstagramAPIClient(
        access_token=token,
        ig_user_id=account.account_id,
        use_business_login_api=(account.meta_data or {}).get("login_type") == "business_login",
    )


async def run(args: argparse.Namespace) -> dict:
    from app.db.session import async_session_maker
    from app.services.instagram_growth import (
        DEFAULT_ADJACENT_ACCOUNTS,
        DEFAULT_HASHTAGS,
        choose_growth_account,
        collect_business_candidates,
        collect_hashtag_candidates,
        seed_candidates,
    )

    accounts = await _instagram_accounts()
    account = choose_growth_account(accounts, username=args.username)
    if account is None:
        return {
            "status": "blocked",
            "reason": "no active Facebook-login/Unified Login Instagram row with instagram_manage_engagement",
            "accounts": [
                {
                    "id": str(a.id),
                    "username": a.username,
                    "status": a.status,
                    "login_type": (a.meta_data or {}).get("login_type"),
                    "scopes": (a.meta_data or {}).get("scopes"),
                }
                for a in accounts
            ],
        }

    client = _client_for(account)
    profile = await client.get_profile()
    hashtags = _csv(args.hashtags) or list(DEFAULT_HASHTAGS)
    adjacent = _csv(args.accounts) or list(DEFAULT_ADJACENT_ACCOUNTS)

    # Meta allows 30 unique hashtag queries per rolling 7 days. Use the
    # authoritative recently_searched_hashtags edge as a conservative
    # pre-check (ids are opaque, so overlap cannot be proven locally).
    hashtag_budget = {"limit": 30}
    try:
        recent_tags = await client.get_recently_searched_hashtags(limit=30)
        used = len(recent_tags)
        available = max(0, 30 - used)
        hashtag_budget.update({"used_7d": used, "available_conservative": available})
        if len(hashtags) > available:
            hashtag_budget["trimmed"] = hashtags[available:]
            hashtags = hashtags[:available]
    except Exception as exc:
        hashtag_budget["check_error"] = str(exc)[:240]

    tag_candidates, tag_errors = await collect_hashtag_candidates(client, hashtags, per_hashtag=args.per_hashtag)
    biz_candidates, biz_errors = await collect_business_candidates(client, adjacent, per_account=args.per_account)
    candidates = tag_candidates + biz_candidates

    result = {
        "status": "ok",
        "account": {"id": str(account.id), "username": account.username, "account_id": account.account_id},
        "profile": {"username": profile.get("username"), "followers_count": profile.get("followers_count")},
        "hashtags": hashtags,
        "hashtag_budget": hashtag_budget,
        "adjacent_accounts": adjacent,
        "candidate_count": len(candidates),
        "candidates": [
            {
                "post_id": c.post_id,
                "author": c.author_handle,
                "posted_at": c.posted_at.isoformat(),
                "permalink": c.meta_data.get("permalink"),
                "source": c.meta_data.get("discovery_source"),
                "caption_chars": len(c.post_text),
            }
            for c in candidates[: args.show]
        ],
        "errors": {"hashtags": tag_errors, "accounts": biz_errors},
        "mode": "execute" if args.execute else "dry-run",
    }
    if args.execute:
        async with async_session_maker() as db:
            result["seed"] = await seed_candidates(db, candidates)
        result["next"] = "engagement-dispatch beat scores seeded candidates within ~10 minutes"
    else:
        result["next"] = "rerun with --execute to insert candidates"
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--username", default="cloudless.gr", help="IG username to use; empty disables filtering")
    ap.add_argument("--hashtags", default="", help="comma list; default selfhosted,homelab,smallbusiness")
    ap.add_argument("--accounts", default="", help="comma list of adjacent accounts for business_discovery")
    ap.add_argument("--per-hashtag", type=int, default=5)
    ap.add_argument("--per-account", type=int, default=3)
    ap.add_argument("--show", type=int, default=12)
    ap.add_argument("--execute", action="store_true", help="insert candidates; omitted means dry-run")
    ap.add_argument("--dry-run", action="store_true", help="explicit dry-run (default)")
    args = ap.parse_args()
    try:
        result = asyncio.run(run(args))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)[:400]}, indent=2))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if result.get("status") == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
