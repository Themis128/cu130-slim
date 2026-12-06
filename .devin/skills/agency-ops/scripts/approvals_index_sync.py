#!/usr/bin/env python3
"""Render the IntraVox "Proposal Approvals" index from agency_proposals.

Host-side twin of ``app.services.approvals_index`` — same render shape:
open drafts (newest 25) + a **Recent decisions** history section (last
15 sent/approved/rejected with timestamps). The canonical writer is the
``approvals-index-sync`` celery beat + the ``.delay()`` fired on every
approve/reject decision; this script is the manual/on-demand lane
(e.g. run it from the host right after a direct psql status change).

Env: NEXTCLOUD_USERNAME, NEXTCLOUD_APP_PASSWORD (IntraVox admin),
optional NC_BASE_URL, APPROVALS_PAGE_UID (defaults to the live page).

Usage: approvals_index_sync.py
"""

import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PAGE_UID = os.environ.get(
    "APPROVALS_PAGE_UID", "page-9e9d5c12-2756-4d76-b72b-97012fca971d"
)
BASE = os.environ.get("NC_BASE_URL", "https://cloud.cloudless.gr").rstrip("/")
API = f"{BASE}/apps/intravox/api"
USER = os.environ["NEXTCLOUD_USERNAME"]
PW = os.environ["NEXTCLOUD_APP_PASSWORD"]
_AUTH = "Basic " + base64.b64encode(f"{USER}:{PW}".encode()).decode()

OPEN_LIMIT = 25
DECIDED_LIMIT = 15

SQL = """
SELECT json_agg(row) FROM (
  SELECT left(id::text,36) AS id, status, recipient_name, recipient_email,
         subject, price_low_eur, price_high_eur,
         COALESCE(sent_at, approved_at, updated_at)::timestamp(0)::text AS decided_at,
         created_at::timestamp(0)::text AS created
  FROM agency_proposals ORDER BY updated_at DESC
) row;
"""


def api(method, path, body=None):
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": _AUTH,
            "Content-Type": "application/json",
            "OCS-APIRequest": "true",
        },
    )
    try:
        r = urllib.request.urlopen(req, timeout=30)
        return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


def proposals() -> list[dict]:
    r = subprocess.run(
        ["docker", "exec", "social-postgres", "psql", "-U", "social_user",
         "-d", "social_automation", "-tA", "-c", SQL],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0 or not r.stdout.strip():
        sys.exit(f"psql failed: {r.stderr.strip()}")
    return json.loads(r.stdout.strip())


def money(p) -> str:
    lo, hi = p.get("price_low_eur"), p.get("price_high_eur")
    return f"€{lo}–€{hi}" if lo and hi else "custom scope"


def render(rows: list[dict]) -> str:
    open_rows = [r for r in rows if r["status"] == "draft"][:OPEN_LIMIT]
    decided = [r for r in rows if r["status"] != "draft"][:DECIDED_LIMIT]

    lines = [
        "![Cloudless](https://social.cloudless.gr/api/v1/media/view?path=2026/09/22/4233b19d19c54852.png)",
        "",
        "**cloudless.gr** · Clear skies. Zero friction.",
        "",
        "---",
        "",
        "## Proposal approvals",
        "",
    ]
    for p in open_rows:
        who = p["recipient_name"] or p["recipient_email"] or "lead"
        lines.append(f"- **{who}** — {money(p)} · draft · {p.get('subject') or ''}")
    if not open_rows:
        lines.append("- _No open drafts — everything decided._")
    lines += [
        "",
        "## Recent decisions",
        "",
    ]
    badge = {"sent": "SENT", "approved": "APPROVED", "rejected": "REJECTED"}
    for p in decided:
        who = p["recipient_name"] or p["recipient_email"] or "lead"
        st = badge.get(p["status"], p["status"].upper())
        lines.append(f"- **{who}** — {money(p)} · **{st}** {p['decided_at']} UTC")
    if not decided:
        lines.append("- _No decisions yet._")
    lines += [
        "",
        "_Decisions happen via the Slack approve/reject buttons or the agency",
        "admin endpoints — this page is the live record. Decided proposals keep",
        "their own page (`Proposal: `). Approve sends the email; Reject archives",
        "the draft._",
    ]
    return "\n".join(lines)


def main() -> None:
    rows = proposals()
    s, pg = api("GET", f"/pages/{PAGE_UID}")
    if s != 200:
        sys.exit(f"GET page: {s} {pg}")
    w = pg["layout"]["rows"][0]["widgets"][0]
    w["content"] = render(rows)
    s, d = api("PUT", f"/pages/{PAGE_UID}", pg)
    print("PUT:", s)
    print("open/decided rendered:",
          len([r for r in rows if r["status"] == "draft"]),
          len([r for r in rows if r["status"] != "draft"]))


if __name__ == "__main__":
    main()
