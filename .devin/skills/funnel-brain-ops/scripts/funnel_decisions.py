#!/usr/bin/env python3
"""funnel_decisions.py — list / approve / reject funnel_brain decisions
from the CLI, running the SAME resolve_decision() path the Telegram
approve-button callback uses (dispatchers included).

Run inside social-api:

    docker exec social-api python3 /tmp/funnel_decisions.py list [--all]
    docker exec social-api python3 /tmp/funnel_decisions.py approve <uuid-prefix> [--note "why"]
    docker exec social-api python3 /tmp/funnel_decisions.py reject <uuid-prefix> [--note "why"]

`--all` also shows done/rejected/failed rows (default: proposed only).
UUID prefixes are fine — the tool resolves the unique match.

Approving is what the owner does on Telegram; use this when Telegram is
inconvenient, for scripted remediation, or when verifying the lane
itself. The actor is recorded as `cli:<user>` in the decision outcome.
"""
import argparse
import asyncio
import os
import sys
import uuid

sys.path.insert(0, "/app")


async def _list(all_rows: bool) -> int:
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus

    async with async_session_maker() as db:
        stmt = select(FunnelDecision).order_by(FunnelDecision.created_at.desc()).limit(50)
        if not all_rows:
            stmt = stmt.where(FunnelDecision.status == FunnelDecisionStatus.proposed)
        rows = (await db.execute(stmt)).scalars().all()
        if not rows:
            print("(none)")
            return 0
        for r in rows:
            status = r.status.value if hasattr(r.status, "value") else r.status
            print(f"{r.id}  {str(r.kind):16} {str(status):9} {str(r.created_at)[:16]}  {(r.instruction or '')[:110]}")
        return 0


async def _resolve(prefix: str, action: str, note: str | None) -> int:
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.funnel_state import FunnelDecision
    from app.services.funnel_brain import decision_payload, resolve_decision

    async with async_session_maker() as db:
        rows = (await db.execute(select(FunnelDecision))).scalars().all()
        matches = [r for r in rows if str(r.id).startswith(prefix)]
        if len(matches) != 1:
            print(f"prefix {prefix} matched {len(matches)} decisions", file=sys.stderr)
            return 2
        row = await resolve_decision(db, matches[0].id, action, actor=f"cli:{os.environ.get('USER', 'agent')}", note=note)
        await db.commit()
        p = decision_payload(row)
        print(f"{p.get('id')} {p.get('kind')} -> {p.get('status')}")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["list", "approve", "reject"])
    ap.add_argument("id", nargs="?", help="decision uuid (unique prefix ok)")
    ap.add_argument("--all", action="store_true", help="list all statuses")
    ap.add_argument("--note", help="resolution note stored on the decision outcome")
    args = ap.parse_args()

    if args.cmd == "list":
        return asyncio.run(_list(args.all))
    if not args.id:
        ap.error(f"{args.cmd} needs a decision id")
    return asyncio.run(_resolve(args.id, args.cmd, args.note))


if __name__ == "__main__":
    sys.exit(main())
