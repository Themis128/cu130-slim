#!/usr/bin/env python3
"""bluesky_engage.py — scheduled Bluesky engagement pass as the
@cloudless.gr account via the AT Protocol API (app-password session).

Reads a niche query (or the timeline), then performs a small human-paced
quota of likes / reposts / replies / follows on OTHER users' posts.
Mirrors the phone-lane wrappers' semantics: one query per run, genuine
per-post reply texts, JSON summary on stdout for the log.

Run inside the stack:
    docker exec social-api python3 /app/scripts/bluesky_engage.py \
        --searches "cloud computing|smarthomes" --likes 4 --reposts 1 \
        --replies 1 --follows 1 --dry

Env: none required — creds come from social_accounts.access_token_enc.
"""

import argparse
import asyncio
import json
import random
import sys
import time
from datetime import UTC, datetime

sys.path.insert(0, "/app")

QUERIES_DEFAULT = "cloud computing|smarthomes|homelab|micro business greece|greek startups|digital marketing|cloud costs|web3 greece"
REPLIES_DEFAULT = "Good point — saving this for later|Thanks for sharing, interesting take|Agreed, this is often overlooked|Useful breakdown, appreciate it"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _accounts():
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.social_account import SocialAccount

    async def _load():
        async with async_session_maker() as db:
            result = await db.execute(select(SocialAccount).where(SocialAccount.platform == "bluesky"))
            return list(result.scalars().all())

    return _load()


def _client_for(account):
    from app.core.security import decrypt_token
    from app.services.bluesky_api import BSKY_PDS_DEFAULT, BlueskyClient

    enc = account.access_token_enc
    app_password = decrypt_token(enc if isinstance(enc, bytes) else enc.encode())
    pds = (account.meta_data or {}).get("pds_url") or BSKY_PDS_DEFAULT
    return BlueskyClient(account.username or "", app_password, pds_url=pds)


async def _persist_session(account, client) -> None:
    from app.db.session import async_session_maker
    from app.services.bluesky_api import persist_session

    async with async_session_maker() as db:
        acc = await db.get(type(account), account.id)
        if acc is not None:
            persist_session(acc, client)
            await db.commit()


async def _llm_reply(post_text: str) -> str | None:
    """Generate a short genuine reply to a post via the stack's chat helper.

    Falls back to None on any failure — caller uses the canned pool.
    """
    try:
        from app.services.ai_functions import _chat

        prompt = (
            "You are the Cloudless account (@cloudless.gr) engaging on "
            "Bluesky — a cloud infrastructure / SME digitalization voice. "
            "Write ONE short reply (max 180 chars, plain text, no hashtags, "
            "no emoji spam, no links) to this post. Be genuine and specific "
            "to what it says; if it is off-topic or empty, reply with a "
            "brief appreciative one-liner.\n\nPost:\n" + post_text[:300]
        )
        out = await _chat(prompt, max_tokens=80)
        out = (out or "").strip().strip('"')
        return out[:280] if out else None
    except Exception as exc:  # noqa: BLE001
        print(f"llm reply failed: {exc}", file=sys.stderr)
        return None


async def _create_record(client, collection: str, record: dict) -> dict:
    return await client.xrpc(
        "com.atproto.repo.createRecord",
        json_body={
            "repo": client.did,
            "collection": collection,
            "record": record,
        },
    )


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--likes", type=int, default=4)
    ap.add_argument("--reposts", type=int, default=1)
    ap.add_argument("--replies", type=int, default=1)
    ap.add_argument("--follows", type=int, default=1)
    ap.add_argument("--searches", default=QUERIES_DEFAULT)
    ap.add_argument("--reply-texts", default=REPLIES_DEFAULT)
    ap.add_argument("--reply-llm", action="store_true", help="generate per-post reply text via DMR/CF chat instead of the canned pool")
    ap.add_argument("--feed", action="store_true", help="use timeline instead of a search query")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=420)
    args = ap.parse_args()

    accounts = await _accounts()
    if not accounts:
        print("no bluesky account", file=sys.stderr)
        return 2
    account = accounts[0]
    client = _client_for(account)

    try:
        from app.services.bluesky_api import ensure_session

        await ensure_session(client, (account.meta_data or {}).get("bsky_session"))
    except Exception as exc:  # noqa: BLE001
        print(f"session failed: {exc}", file=sys.stderr)
        return 3
    await _persist_session(account, client)

    queries = [q.strip() for q in args.searches.split("|") if q.strip()]
    replies = [r.strip() for r in args.reply_texts.split("|") if r.strip()]
    query = None if args.feed else random.choice(queries)

    # ---- collect candidate posts -------------------------------------
    posts = []
    if query:
        data = await client.xrpc(
            "app.bsky.feed.searchPosts",
            params={"q": query, "limit": 30, "sort": "latest"},
        )
        posts = data.get("posts", [])
    else:
        data = await client.xrpc("app.bsky.feed.getTimeline", params={"limit": 30})
        posts = data.get("feed", [])
        posts = [item["post"] for item in posts if item.get("post")]

    own = client.did
    candidates = []
    seen_uri = set()
    for p in posts:
        uri, cid = p.get("uri"), p.get("cid")
        author = (p.get("author") or {}).get("did")
        if not uri or not cid or not author or author == own:
            continue
        if uri in seen_uri:
            continue
        seen_uri.add(uri)
        viewer = p.get("viewer") or {}
        candidates.append(
            {
                "uri": uri,
                "cid": cid,
                "author": author,
                "liked": bool(viewer.get("like")),
                "reposted": bool(viewer.get("repost")),
                "text": ((p.get("record") or {}).get("text") or "")[:300],
            }
        )

    print(f"query={query!r} candidates={len(candidates)}")
    if args.dry:
        for c in candidates[:8]:
            print(f"  [dry] {c['uri'][:60]} author={c['author'][:30]} liked={c['liked']} text={c['text'][:80]!r}")
        print(json.dumps({"likes": 0, "reposts": 0, "replies": 0, "follows": 0, "posts": len(candidates), "dry": True}))
        return 0

    # ---- act ----------------------------------------------------------
    deadline = time.time() + args.max_seconds
    likes = reposts = replies_done = follows = 0
    followed_authors = set()

    def budget() -> bool:
        return time.time() < deadline and (likes < args.likes or reposts < args.reposts or replies_done < args.replies or follows < args.follows)

    for c in candidates:
        if not budget():
            break
        acted = False

        if replies_done < args.replies and random.random() < 0.4 and replies:
            text = None
            if args.reply_llm:
                text = await _llm_reply(c["text"])
            text = text or random.choice(replies)
            try:
                await _create_record(
                    client,
                    "app.bsky.feed.post",
                    {
                        "text": text,
                        "reply": {
                            "root": {"uri": c["uri"], "cid": c["cid"]},
                            "parent": {"uri": c["uri"], "cid": c["cid"]},
                        },
                        "createdAt": _now(),
                    },
                )
                replies_done += 1
                acted = True
                print(f"reply -> OK {c['uri'][:50]}")
            except Exception as exc:  # noqa: BLE001
                print(f"reply failed: {exc}", file=sys.stderr)
            time.sleep(random.uniform(15, 30))
            continue

        if likes < args.likes and not c["liked"]:
            try:
                await _create_record(
                    client,
                    "app.bsky.feed.like",
                    {
                        "subject": {"uri": c["uri"], "cid": c["cid"]},
                        "createdAt": _now(),
                    },
                )
                likes += 1
                acted = True
                print(f"like -> OK {c['uri'][:50]}")
            except Exception as exc:  # noqa: BLE001
                print(f"like failed: {exc}", file=sys.stderr)
            time.sleep(random.uniform(10, 25))

        if reposts < args.reposts and not c["reposted"] and budget():
            try:
                await _create_record(
                    client,
                    "app.bsky.feed.repost",
                    {
                        "subject": {"uri": c["uri"], "cid": c["cid"]},
                        "createdAt": _now(),
                    },
                )
                reposts += 1
                acted = True
                print(f"repost -> OK {c['uri'][:50]}")
            except Exception as exc:  # noqa: BLE001
                print(f"repost failed: {exc}", file=sys.stderr)
            time.sleep(random.uniform(15, 30))

        if follows < args.follows and c["author"] not in followed_authors and budget():
            followed_authors.add(c["author"])
            try:
                await _create_record(
                    client,
                    "app.bsky.graph.follow",
                    {
                        "subject": c["author"],
                        "createdAt": _now(),
                    },
                )
                follows += 1
                acted = True
                print(f"follow -> OK {c['author'][:50]}")
            except Exception as exc:  # noqa: BLE001
                print(f"follow failed: {exc}", file=sys.stderr)
            time.sleep(random.uniform(15, 30))

        if acted:
            time.sleep(random.uniform(5, 15))

    print(json.dumps({"likes": likes, "reposts": reposts, "replies": replies_done, "follows": follows, "posts": len(candidates), "query": query}))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
