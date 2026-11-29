#!/usr/bin/env python3
# ruff: noqa: E402
"""Microsoft Clarity ops tooling — Data Export API reads + ingest inspection.

Clarity is the UX-friction truth lane for cloudless.gr: dead clicks, rage
clicks, error clicks, excessive scroll, script errors, quick-backs, scroll
depth. The token lives in the SecretStore (CLARITY_API_TOKEN); env is an
override. Never printed.

BUDGET: the API allows 10 requests/project/day, max 3 dimensions per call,
numOfDays 1-3. The clarity-sync beat spends 1/day and the cloudless.gr
datalake ETL spends 9 — the wallet is fully allocated, so every command
here will 429 on days both lanes already ran. Use sparingly.

Run inside the social-api container:

    docker exec social-api python3 /app/scripts/clarity_tool.py <cmd>

Commands:
    insights      one multi-dim pull — sessions/users/friction per row
    friction      friction rollup over the Device partition (1 call)
    events        recent stored clarity_insights rows (export set)
    sync          run one ingest pass now (same code the beat calls)
    token-check   verify the token authenticates (1 call)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

for path in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if path not in sys.path and os.path.isdir(os.path.join(path, "app")):
        sys.path.insert(0, path)

_API = "https://www.clarity.ms/export-data/api/v1/project-live-insights"
_FRICTION_KEYS = (
    "DeadClickCount",
    "RageClickCount",
    "ErrorClickCount",
    "ExcessiveScrollCount",
    "QuickbackClickCount",
    "ScriptErrorCount",
)


async def _token() -> str | None:
    from app.core.config import settings

    if settings.CLARITY_API_TOKEN:
        return settings.CLARITY_API_TOKEN
    from app.services.secret_store import SecretStore

    return await SecretStore().get("CLARITY_API_TOKEN")


async def _fetch(dims: list[str], days: int, token: str) -> list[dict]:
    import httpx

    params: dict[str, str | int] = {"numOfDays": days}
    for i, dim in enumerate(dims[:3], 1):
        params[f"dimension{i}"] = dim
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(_API, params=params, headers={"Authorization": f"Bearer {token}"})
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, list) else []


def _num(row: dict, key: str) -> float:
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _label(row: dict, dims: list[str]) -> str:
    parts = [str(row.get(d) or row.get("information") or "?") for d in dims]
    return " / ".join(parts)


async def cmd_insights(args) -> int:
    token = await _token()
    if not token:
        print("CLARITY_API_TOKEN not configured (env or SecretStore)")
        return 1
    dims = [d.strip() for d in args.dims.split(",") if d.strip()][:3] or ["PageURL", "Device", "Source"]
    try:
        rows = await _fetch(dims, args.days, token)
    except Exception as exc:  # noqa: BLE001
        print(f"fetch failed: {exc}")
        return 1
    print(f"== {' x '.join(dims)} ({args.days}d) — {len(rows)} rows")
    for row in sorted(rows, key=lambda r: -_num(r, "TotalSessionCount"))[: args.limit]:
        print(
            f"  {_label(row, dims)[:60]:<62} "
            f"sess={int(_num(row, 'TotalSessionCount')):<5} "
            f"users={int(_num(row, 'DistinctUsersCount')):<5} "
            f"scroll={_num(row, 'ScrollDepth'):>5.1f}% "
            f"dead={int(_num(row, 'DeadClickCount'))} "
            f"rage={int(_num(row, 'RageClickCount'))} "
            f"err={int(_num(row, 'ErrorClickCount'))}"
        )
    return 0


async def cmd_friction(args) -> int:
    token = await _token()
    if not token:
        print("CLARITY_API_TOKEN not configured (env or SecretStore)")
        return 1
    totals: dict[str, float] = {k: 0.0 for k in _FRICTION_KEYS}
    scroll_samples: list[float] = []
    sessions = 0.0
    # Device is the mutually-exclusive partition — safe to sum without
    # double counting (PageURL rows overlap each other).
    try:
        rows = await _fetch(["Device"], args.days, token)
    except Exception as exc:  # noqa: BLE001
        print(f"fetch failed: {exc}")
        return 1
    for row in rows:
        sessions += _num(row, "TotalSessionCount")
        for k in _FRICTION_KEYS:
            totals[k] += _num(row, k)
        if _num(row, "ScrollDepth"):
            scroll_samples.append(_num(row, "ScrollDepth"))
    print(f"Clarity friction rollup — last {args.days}d, {int(sessions)} sessions (Device partition)")
    for k in _FRICTION_KEYS:
        print(f"  {k:<26} {int(totals[k])}")
    if scroll_samples:
        print(f"  {'ScrollDepth (avg per device)':<26} {sum(scroll_samples) / len(scroll_samples):.1f}%")
    flagged = {k: int(v) for k, v in totals.items() if v > 0}
    print("\nfriction:", json.dumps(flagged) if flagged else "none")
    return 0


async def cmd_events(args) -> int:
    from sqlalchemy import desc, select

    from app.db.session import async_session_maker
    from app.models.analytics import AnalyticsEvent

    async with async_session_maker() as db:
        rows = (
            await db.execute(
                select(AnalyticsEvent)
                .where(AnalyticsEvent.platform == "clarity")
                .order_by(desc(AnalyticsEvent.occurred_at))
                .limit(args.limit)
            )
        ).scalars().all()
    print(f"{len(rows)} clarity events (latest first)")
    for ev in rows:
        meta = ev.meta_data or {}
        print(
            f"  {ev.occurred_at:%Y-%m-%d}  {ev.platform_event_id:<40} "
            f"dims={'x'.join(meta.get('dimensions') or [])} rows={len(meta.get('rows') or [])}"
        )
    return 0


async def cmd_sync(args) -> int:
    from app.db.session import async_session_maker
    from app.services import clarity_sync

    async with async_session_maker() as db:
        result = await clarity_sync.sync_clarity(db, days=args.days)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


async def cmd_token_check(args) -> int:
    token = await _token()
    if not token:
        print("no token (env CLARITY_API_TOKEN empty, SecretStore miss)")
        return 1
    try:
        rows = await _fetch(["Device"], 1, token)
    except Exception as exc:  # noqa: BLE001
        print(f"token present (len={len(token)}) — API call FAILED: {exc}")
        return 1
    print(f"token OK (len={len(token)}) — Device/1d returned {len(rows)} rows")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("insights")
    p.add_argument("--dims", help="comma-separated, max 3 (default PageURL,Device,Source)")
    p.add_argument("--days", type=int, default=3, choices=(1, 2, 3))
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(fn=cmd_insights)

    p = sub.add_parser("friction")
    p.add_argument("--days", type=int, default=3, choices=(1, 2, 3))
    p.set_defaults(fn=cmd_friction)

    p = sub.add_parser("events")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_events)

    p = sub.add_parser("sync")
    p.add_argument("--days", type=int, default=None, choices=(1, 2, 3))
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("token-check")
    p.set_defaults(fn=cmd_token_check)

    args = parser.parse_args()
    return asyncio.run(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
