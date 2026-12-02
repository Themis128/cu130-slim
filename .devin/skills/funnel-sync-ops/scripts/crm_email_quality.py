#!/usr/bin/env python3
"""EspoCRM→Mautic email-quality audit — aggregate counts only, no contact data.

Explains the operational boundary verified on 2026-12-02: `mautic_sync.py` can
be green while syncing only a small subset of CRM leads because most leads do
not carry an email address. Runs inside `social-api` through docker exec and
prints aggregate counts/domains only.

Usage:
  python3 .devin/skills/funnel-sync-ops/scripts/crm_email_quality.py
  python3 .devin/skills/funnel-sync-ops/scripts/crm_email_quality.py --json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

PROBE = r'''
import asyncio, json
from collections import Counter
from app.services import espocrm_client
from app.services.mautic_client import funnel_state

junk = (
    "example.com", "example.invalid", "test.dev", "test.local", ".local",
    "probe@", "platform-test", "ci-test", "@cloudless.gr", "themis.baltzakis",
    "baltzakis.themis", "tbaltzakis@",
)

async def main():
    rows = await espocrm_client.list_all(
        "Lead",
        select=["id", "emailAddress", "status"],
        max_items=1000,
    )
    counts = Counter()
    syncable_domains = Counter()
    missing_by_status = Counter()
    syncable_by_status = Counter()
    for lead in rows:
        email = (lead.get("emailAddress") or "").strip().lower()
        status = (lead.get("status") or "none").strip().lower() or "none"
        if not email:
            counts["missing"] += 1
            missing_by_status[status] += 1
            continue
        reason = next((j for j in junk if j in email), None)
        if reason:
            counts["junk:" + reason] += 1
        else:
            counts["syncable"] += 1
            syncable_by_status[status] += 1
            syncable_domains[email.rsplit("@", 1)[-1]] += 1
    state = await funnel_state()
    total = len(rows)
    missing = counts.get("missing", 0)
    syncable = counts.get("syncable", 0)
    print("RESULT " + json.dumps({
        "espocrm_leads": total,
        "missing_email": missing,
        "missing_email_pct": round((missing / total * 100) if total else 0, 1),
        "syncable": syncable,
        "junk_or_internal": total - missing - syncable,
        "junk_reasons": {k.replace("junk:", "", 1): v for k, v in counts.items() if k.startswith("junk:")},
        "missing_by_status": missing_by_status.most_common(),
        "syncable_by_status": syncable_by_status.most_common(),
        "syncable_domains_top10": syncable_domains.most_common(10),
        "mautic_contacts": state.get("contacts"),
        "mautic_segments": state.get("segments"),
    }, default=str))

asyncio.run(main())
'''


def run_probe() -> dict[str, Any]:
    cp = subprocess.run(
        ["docker", "exec", "-i", "social-api", "python", "-"],
        input=PROBE,
        capture_output=True,
        text=True,
        timeout=45,
    )
    line = next((ln for ln in cp.stdout.splitlines() if ln.startswith("RESULT ")), None)
    if cp.returncode != 0 or not line:
        raise RuntimeError((cp.stderr or cp.stdout).strip()[-500:])
    return json.loads(line[len("RESULT "):])


def verdict(row: dict[str, Any]) -> str:
    if row.get("espocrm_leads", 0) == 0 or row.get("syncable", 0) == 0:
        return "fail"
    if row.get("missing_email_pct", 0) >= 50:
        return "warn"
    return "ok"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    try:
        row = run_probe()
    except Exception as exc:  # noqa: BLE001
        print(f"crm email-quality verdict: FAIL — probe failed: {exc}")
        return 1
    row["verdict"] = verdict(row)
    if args.json:
        print(json.dumps(row, indent=2, default=str))
    else:
        print(f"crm email-quality verdict: {row['verdict'].upper()}")
        print(f"espocrm_leads={row['espocrm_leads']} missing_email={row['missing_email']} ({row['missing_email_pct']}%) syncable={row['syncable']} junk_or_internal={row['junk_or_internal']}")
        print(f"mautic_contacts={row.get('mautic_contacts')} segments={','.join(row.get('mautic_segments') or [])}")
        print(f"missing_by_status={row['missing_by_status']}")
        print(f"syncable_by_status={row['syncable_by_status']}")
        print("privacy: aggregate counts/domains only; no lead email addresses printed")
    return 0 if row["verdict"] != "fail" else 1


if __name__ == "__main__":
    sys.exit(main())
