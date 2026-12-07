#!/usr/bin/env python3
# ruff: noqa: E402
"""LinkedIn connections nurture lane (Funnel B).

Reaches out to tier-tagged 1st-degree connections imported from the
LinkedIn Connections.csv export (EspoCRM Leads whose description carries
`LinkedIn connection export` + `tier:hot|warm` + Position/Company metadata)
through the LinkedIn browser sidecar. All are already 1st-degree, so the
only lane is Message — no invites needed.

Tier posture (funnel-strategies-2026-12-07):
    hot   — direct-but-personal relevance opener built from THEIR
            position/company metadata: one observation, one question,
            no links, no pitch.
    warm  — softer touch: presence + one genuine question. (Bulk warm
            outreach stays engagement-responsive in the strategy; this
            lane exists for deliberate small batches.)

Compliance posture mirrors newsletter_nurture.py: FIRST-TOUCH only
(status New), friendly, one clear question, no pitch, no links, jittered
pacing, hard caps, CRM note + status flip New -> In Process for
idempotency. Repliers become conversations owned by the human/unified
inbox — this lane never follows up.

Run inside social-worker-default (social-api OOMs on this script class):

    docker exec social-worker-default python3 /app/scripts/connections_nurture.py list
    docker exec social-worker-default python3 /app/scripts/connections_nurture.py run --dry-run --limit 3
    docker exec social-worker-default python3 /app/scripts/connections_nurture.py run --approve --limit 5

Commands:
    list                 cohort breakdown by tier + status
    run                  process --limit leads, hot tier first
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import re
import sys

for path in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if path not in sys.path and os.path.isdir(os.path.join(path, "app")):
        sys.path.insert(0, path)

from app.services.espocrm_client import (  # noqa: E402
    add_lead_note,
    espo_get,
    espo_patch,
)
from app.services.linkedin_sidecar import (  # noqa: E402
    LinkedInSidecarClient,
    LinkedInSidecarError,
)

EXPORT_MARK = "LinkedIn connection export"
MAX_PER_RUN = 10  # connections are higher-value than subscribers — pace slower
MESSAGE_PAUSE = (60, 150)  # seconds between touches, jittered

HOT_TEMPLATE = (
    "Hi {first} — good to be connected. I noticed your work as {position}"
    "{company_bit} — I help small teams cut cloud/SaaS spend with "
    "self-hosted automation, and I'm curious: is infrastructure cost or "
    "tool sprawl a live topic for you right now? No pitch either way — "
    "genuinely asking."
)

WARM_TEMPLATE = (
    "Hi {first} — thanks for connecting a while back. Quick question as I "
    "plan what to build next: is there any repetitive digital work in your "
    "week you wish just ran itself? Genuinely curious — no pitch."
)

TIER_ORDER = {"hot": 0, "warm": 1, "untagged": 2}


def _profile_url(desc: str) -> str | None:
    m = re.search(r"(https?://(?:www\.)?linkedin\.com/in/\S+)", desc or "")
    return m.group(1) if m else None


def _tier(desc: str) -> str:
    m = re.search(r"tier:(hot|warm)", desc or "")
    return m.group(1) if m else "untagged"


def _position(desc: str) -> str:
    m = re.search(r"Position:\s*([^|]+)", desc or "")
    return (m.group(1).strip() if m else "") or ""


def _company(desc: str) -> str:
    m = re.search(r"Company:\s*([^|\n]+)", desc or "")
    return (m.group(1).strip() if m else "") or ""


def _is_connection_lead(lead: dict) -> bool:
    return EXPORT_MARK in (lead.get("description") or "")


async def _list_connection_leads() -> list[dict]:
    """Page all Leads and filter client-side for the connections-export mark.

    727 rows total — one paginated sweep at 200/page is cheap and avoids
    depending on EspoCRM contains-where semantics over longtext fields.
    """
    out, offset = [], 0
    while True:
        r = await espo_get(
            "/Lead",
            params={
                "maxSize": 200,
                "offset": offset,
                "select": "id,firstName,lastName,status,description",
                "orderBy": "createdAt",
                "order": "desc",
            },
        )
        rows = r.get("list") or []
        out.extend(x for x in rows if _is_connection_lead(x))
        offset += 200
        if offset >= (r.get("total") or 0) or not rows:
            break
    return out


async def cmd_list() -> None:
    members = await _list_connection_leads()
    by: dict[tuple[str, str], int] = {}
    for m in members:
        key = (_tier(m.get("description")), m.get("status") or "?")
        by[key] = by.get(key, 0) + 1
    print(f"LinkedIn connections: {len(members)} leads")
    for (tier, status), n in sorted(by.items(), key=lambda kv: (TIER_ORDER.get(kv[0][0], 9), kv[0][1])):
        print(f"  {tier:9s} status={status:12s} {n}")


async def _touch_lead(lead: dict, *, detail: str = "") -> str:
    lead_id = lead["id"]
    await espo_patch(f"/Lead/{lead_id}", {"status": "In Process"})
    await add_lead_note(
        lead_id,
        "Connections nurture (contacted via LinkedIn sidecar)." + (f" {detail}" if detail else ""),
    )
    return lead_id


async def cmd_run(args) -> None:
    members = await _list_connection_leads()
    pending = [
        m
        for m in members
        if (m.get("status") or "") == "New" and _profile_url(m.get("description"))
    ]
    # Hot first, then warm, then untagged — the tier is the prioritization.
    pending.sort(key=lambda m: TIER_ORDER.get(_tier(m.get("description")), 9))
    print(f"pending: {len(pending)} — processing up to {args.limit} (hot first)")
    pending = pending[: args.limit]

    dry_run = not args.approve
    sidecar = LinkedInSidecarClient()
    # Same idle-sleep warm-up race as newsletter_nurture — bounded wait for
    # browser_connected before the first touch.
    warm_deadline = asyncio.get_event_loop().time() + 90
    while True:
        try:
            h = await sidecar.health()
            if h.get("browser_connected"):
                break
        except Exception:
            h = {}
        if asyncio.get_event_loop().time() >= warm_deadline:
            print("sidecar browser still connecting after 90s — proceeding anyway")
            break
        await asyncio.sleep(5)

    done = failed = skipped = 0
    for i, lead in enumerate(pending, 1):
        desc = lead.get("description") or ""
        url = _profile_url(desc)
        tier = _tier(desc)
        name = f"{lead.get('firstName') or ''} {lead.get('lastName') or ''}".strip()
        first = (lead.get("firstName") or "").strip() or "there"
        position = _position(desc)
        company = _company(desc)
        if tier == "hot":
            company_bit = f" at {company}" if company else ""
            pos_bit = position or "your role"
            msg = HOT_TEMPLATE.format(first=first, position=pos_bit, company_bit=company_bit)
        else:
            msg = WARM_TEMPLATE.format(first=first)
        try:
            res = await sidecar.send_profile_message(msg, profile_url=url, dry_run=dry_run)
            if dry_run:
                print(f"[{i}] {tier} {name}: dry-run ok — resolved {res.get('recipient', url)}")
            else:
                await _touch_lead(lead)
                print(f"[{i}] {tier} {name}: {res.get('status')} {url}")
            done += 1
        except LinkedInSidecarError as e:
            err = str(e)
            if "RATE_LIMITED" in err or e.status_code == 429:
                skipped += 1
                print(f"[{i}] {tier} {name}: sidecar 429 — stopping run")
                break
            if "NO_RECIPIENT" in err or e.status_code == 404:
                # Unresolvable profile (company-page connections, deleted
                # accounts, identity-API auth walls). Without a status flip
                # the lead stays New forever and poisons the head of every
                # daily batch — mark it In Process with the honest reason.
                if not dry_run:
                    await _touch_lead(lead, detail="Profile unresolvable via sidecar — skipped.")
                print(f"[{i}] {tier} {name}: unresolvable profile — marked, moving on {url}")
                done += 1
                continue
            skipped += 1
            print(f"[{i}] {tier} {name}: sidecar {e.status_code} — {err[:160]}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"[{i}] {tier} {name}: {type(e).__name__} {e}")
        if not dry_run and i < len(pending):
            pause = random.uniform(*MESSAGE_PAUSE)
            print(f"  sleeping {pause:.0f}s")
            await asyncio.sleep(pause)
    print(f"\ndone={done} skipped={skipped} failed={failed} dry_run={dry_run}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    run = sub.add_parser("run")
    run.add_argument("--limit", type=int, default=5, help=f"max touches (cap {MAX_PER_RUN})")
    g = run.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True)
    g.add_argument("--approve", action="store_true", help="actually send")
    args = ap.parse_args()
    if getattr(args, "limit", 1) > MAX_PER_RUN:
        args.limit = MAX_PER_RUN
    asyncio.run(cmd_list() if args.cmd == "list" else cmd_run(args))


if __name__ == "__main__":
    main()
