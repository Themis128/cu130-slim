#!/usr/bin/env python3
"""Aggregate-only audit of LinkedIn-native, no-email CRM audience records.

Answers the operational question: are missing-email EspoCRM leads a broken
email-capture/sync path, or an intentional LinkedIn-native audience that must
be worked through profile/message/invite lanes? Runs inside social-api so CRM
credentials never enter the host shell. Prints no names, emails, profile URLs,
or lead descriptions.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Any

INNER = r'''import asyncio, json, re
from collections import Counter
from app.services.espocrm_client import espo_get, list_all

TARGET_LIST = "LinkedIn newsletter"
ACTION_RE = re.compile(r"Inbox action:\s*(\w+)", re.I)

def norm_source(v):
    return str(v or "none")

async def target_list_stats():
    data = await espo_get("/TargetList", params={"searchParams": json.dumps({"maxSize": 1, "select": ["id"], "where": [{"type": "equals", "attribute": "name", "value": TARGET_LIST}]})})
    rows = data.get("list") or []
    if not rows:
        return {"present": False}
    tl_id = rows[0].get("id")
    members, offset = [], 0
    while True:
        r = await espo_get(f"/TargetList/{tl_id}/leads", params={"maxSize": 200, "offset": offset, "select": "id,status,description"})
        members.extend(r.get("list") or [])
        offset += 200
        if offset >= int(r.get("total") or 0):
            break
    actions, statuses = Counter(), Counter()
    for m in members:
        desc = m.get("description") or ""
        match = ACTION_RE.search(desc)
        actions[(match.group(1).lower() if match else "unknown")] += 1
        statuses[str(m.get("status") or "none")] += 1
    return {"present": True, "members": len(members), "actions": dict(actions), "statuses": dict(statuses)}

async def main():
    leads = await list_all(
        "Lead",
        select=["id", "emailAddress", "phoneNumber", "status", "source", "accountName", "title", "description", "campaignName", "createdAt"],
        max_items=5000,
    )
    missing = [l for l in leads if not str(l.get("emailAddress") or "").strip()]
    with_email = len(leads) - len(missing)
    source, status, campaign, months, actions = Counter(), Counter(), Counter(), Counter(), Counter()
    identity = newsletter_desc = title = account = phone = 0
    capture_like = 0
    for lead in missing:
        desc = str(lead.get("description") or "")
        low = desc.lower()
        src = norm_source(lead.get("source"))
        source[src] += 1
        status[str(lead.get("status") or "none")] += 1
        campaign[str(lead.get("campaignName") or "none")] += 1
        created = str(lead.get("createdAt") or "")
        months[created[:7] or "unknown"] += 1
        if "linkedin.com/in/" in low or "li-urn:" in low:
            identity += 1
        if "linkedin newsletter subscriber" in low:
            newsletter_desc += 1
        if lead.get("title"):
            title += 1
        if lead.get("accountName"):
            account += 1
        if lead.get("phoneNumber"):
            phone += 1
        if src in {"Web Site", "Email", "Social Media", "Other"} and "linkedin" not in low:
            capture_like += 1
        match = ACTION_RE.search(desc)
        actions[(match.group(1).lower() if match else "unknown")] += 1
    total_missing = len(missing)
    identity_ratio = (identity / total_missing) if total_missing else 0.0
    if total_missing == 0:
        verdict = "ok-no-email-gap"
    elif identity_ratio >= 0.8:
        verdict = "linkedin-native-audience"
    elif capture_like >= max(5, total_missing // 3):
        verdict = "possible-capture-gap"
    else:
        verdict = "mixed-review-needed"
    out = {
        "verdict": verdict,
        "interpretation": (
            "Most no-email leads carry LinkedIn identity markers, so this is an intentional LinkedIn-native audience boundary, not Mautic/sync data loss."
            if verdict == "linkedin-native-audience" else
            "A material share of no-email leads lacks LinkedIn identity markers; inspect capture/enrichment before treating them as LinkedIn-native."
            if verdict == "possible-capture-gap" else
            "No missing-email CRM gap is present." if total_missing == 0 else
            "The no-email cohort is mixed; use the aggregate composition before choosing enrichment vs LinkedIn-native nurture."
        ),
        "lead_totals": {"total": len(leads), "with_email": with_email, "missing_email": total_missing, "missing_email_pct": round(100 * total_missing / len(leads), 1) if leads else 0},
        "missing_email_evidence": {
            "with_linkedin_identity": identity,
            "linkedin_identity_ratio": round(identity_ratio, 3),
            "newsletter_description_marker": newsletter_desc,
            "with_title": title,
            "with_account_name": account,
            "with_phone": phone,
            "capture_like_without_linkedin_marker": capture_like,
        },
        "composition": {"source": dict(source), "status": dict(status), "campaign": dict(campaign), "created_month": dict(months), "inbox_action": dict(actions)},
        "target_list": await target_list_stats(),
        "privacy": "aggregate-only; no lead names, emails, profile URLs, or descriptions printed",
    }
    print("AUDIT " + json.dumps(out, sort_keys=True))

asyncio.run(main())
'''


def run_inner() -> dict[str, Any]:
    cp: subprocess.CompletedProcess[str] | None = None
    for attempt in range(2):
        try:
            cp = subprocess.run(["docker", "exec", "-i", "social-api", "python", "-"], input=INNER, capture_output=True, text=True, timeout=45)
        except Exception as exc:  # noqa: BLE001
            cp = subprocess.CompletedProcess([], 999, "", str(exc))
        line = next((ln for ln in cp.stdout.splitlines() if ln.startswith("AUDIT ")), None)
        if line:
            return json.loads(line[len("AUDIT "):])
        if attempt == 0:
            time.sleep(1)
    detail = ((cp.stderr if cp else "") or (cp.stdout if cp else "") or "no output")[-500:]
    raise RuntimeError(f"CRM audit probe failed: {detail}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="exit 1 unless the audience is cleanly LinkedIn-native or absent")
    args = ap.parse_args()
    try:
        audit = run_inner()
    except Exception as exc:  # noqa: BLE001
        audit = {"verdict": "probe-error", "interpretation": str(exc)}
    if args.json:
        print(json.dumps(audit, indent=2))
    else:
        print(f"LinkedIn audience verdict: {audit.get('verdict')}")
        print(audit.get("interpretation", ""))
        totals = audit.get("lead_totals") or {}
        ev = audit.get("missing_email_evidence") or {}
        if totals:
            print(f"leads={totals.get('total')} with_email={totals.get('with_email')} missing_email={totals.get('missing_email')} ({totals.get('missing_email_pct')}%)")
            print(f"linkedin_identity={ev.get('with_linkedin_identity')}/{totals.get('missing_email')} ratio={ev.get('linkedin_identity_ratio')} phone={ev.get('with_phone')} capture_like={ev.get('capture_like_without_linkedin_marker')}")
        tl = audit.get("target_list") or {}
        if tl.get("present"):
            print(f"target_list members={tl.get('members')} actions={tl.get('actions')} statuses={tl.get('statuses')}")
    if args.strict and audit.get("verdict") not in {"ok-no-email-gap", "linkedin-native-audience"}:
        return 1
    return 0 if audit.get("verdict") != "probe-error" else 3


if __name__ == "__main__":
    sys.exit(main())
