#!/usr/bin/env python3
"""meta_ops_task.py — enqueue / inspect Meta-brain tasks.

The Meta brain (app.services.meta_ops_orchestrator) drains the Redis inbox
``meta_ops:inbox`` every 15 min on the ``meta`` Celery queue, runs the
whitelisted handler, journals the outcome to the company brain and alerts
failures to Telegram #ops.

Run inside social-api:
    docker exec social-api python3 /app/scripts/meta_ops_task.py <cmd>

Commands:
    enqueue <kind> [--payload JSON] [--note "..."]   push a task, prints id
    pending [N]                                      list raw inbox entries
    kinds                                            list handler kinds
    dead [N]                                         list dead-lettered tasks
"""

import argparse
import asyncio
import json
import sys

sys.path.insert(0, "/app")

from app.services.meta_ops_orchestrator import (  # noqa: E402
    DEAD_KEY,
    HANDLERS,
    enqueue,
    pending,
)


async def _redis():
    import redis.asyncio as aioredis

    from app.core.config import get_settings

    return aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)


async def _dead(n: int) -> list[str]:
    r = await _redis()
    try:
        return list(await r.lrange(DEAD_KEY, -n, -1))
    finally:
        await r.aclose()


async def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("enqueue")
    p.add_argument("kind")
    p.add_argument("--payload", default="{}")
    p.add_argument("--note", default="")

    p = sub.add_parser("pending")
    p.add_argument("n", nargs="?", type=int, default=10)

    sub.add_parser("kinds")

    p = sub.add_parser("dead")
    p.add_argument("n", nargs="?", type=int, default=10)

    args = ap.parse_args()

    if args.cmd == "kinds":
        for kind, (script, argv) in sorted(HANDLERS.items()):
            print(f"{kind:22s} -> {script} {' '.join(argv)}")
        return 0

    if args.cmd == "enqueue":
        try:
            payload = json.loads(args.payload)
        except json.JSONDecodeError as e:
            print(f"bad --payload JSON: {e}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("--payload must be a JSON object", file=sys.stderr)
            return 2
        tid = await enqueue(args.kind, payload, args.note)
        print(tid)
        return 0

    if args.cmd == "pending":
        for raw in await pending(args.n):
            print(raw)
        return 0

    if args.cmd == "dead":
        for raw in await _dead(args.n):
            print(raw)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
