#!/usr/bin/env python3
"""pr_review_gap_watch.py — ALERT-ONLY review-gap watcher.

The narrow form of the reverted pr_review_sweep: instead of posting reviews
to GitHub (reverted by owner — too noisy on the treadmill), this only
TELEGRAM-ALERTS when a PR has been open >24h with no substantive review.

Substantive = human review, non-Copilot-bot review, or a Copilot review
that isn't a quota-failure comment. Copilot's quota on this repo is
chronically zero, so "no substantive review" is the normal state for most
PRs — the alert exists to catch PRs that stay unreviewed AND unmerged for
a full day, which is the actual risk signal (not merely unreviewed).

Dedupe: alerts once per PR per head sha per 24h.

    pr_review_gap_watch.py           # one pass (cron)
    pr_review_gap_watch.py --json    # print gaps, no alert
"""

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = "Themis128/cu130-slim"
STATE = Path.home() / ".local/state/pr-review-gap/state.json"
TG = Path.home() / "cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py"
MIN_AGE_H = 24
DEDUP_H = 24
QUOTA_FAIL = ("insufficient remaining quota", "unable to review this pull request")


def gh(args):
    r = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def _alert(text: str) -> None:
    try:
        subprocess.run([sys.executable, str(TG), "P2", text],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def substantive(reviews: list) -> bool:
    for r in reviews:
        body = (r.get("body") or "").lower()
        author = ((r.get("author") or {}).get("login") or "").lower()
        if "copilot" in author and any(q in body for q in QUOTA_FAIL):
            continue
        return True
    return False


def main() -> int:
    json_only = "--json" in sys.argv
    prs = gh(["pr", "list", "--repo", REPO, "--state", "open",
              "--json", "number,isDraft,createdAt", "--limit", "50"])
    if not prs:
        print("no open PRs")
        return 0
    st = _state()
    gaps = []
    now = time.time()
    for pr in prs:
        if pr.get("isDraft"):
            continue
        try:
            created = time.mktime(time.strptime(pr["createdAt"][:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            continue
        age_h = (now - created) / 3600
        if age_h < MIN_AGE_H:
            continue
        meta = gh(["pr", "view", str(pr["number"]), "--repo", REPO,
                   "--json", "headRefOid,reviews"])
        if not meta:
            continue
        sha = meta.get("headRefOid", "")
        if substantive(meta.get("reviews") or []):
            continue
        key = f"{pr['number']}:{sha[:8]}"
        last = st.get(key, 0)
        if now - last < DEDUP_H * 3600:
            continue
        gaps.append((pr["number"], round(age_h, 1)))
        if not json_only:
            st[key] = now
            _alert(f"PR #{pr['number']} open {age_h:.0f}h with NO substantive review "
                   f"(Copilot quota is zero — fallback review never posted). "
                   f"Check https://github.com/{REPO}/pull/{pr['number']}")
    if not json_only:
        _save_state(st)
    if json_only:
        print(json.dumps({"gaps": gaps}))
    else:
        print(f"gaps: {gaps if gaps else 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
