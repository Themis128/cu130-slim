#!/usr/bin/env python3
"""meta_review_status.py — verdict watcher for Meta App Review submissions.

Polls the app-review submissions page through the FB browser sidecar (:9226)
and alerts on status transitions during the review window (up to ~20 days).

Detected statuses (parsed from page text):
  in_review      — "This request is in review" / "Review in progress"
  approved       — approval language ("approved", "live", "published")
  rejected       — rejection language ("rejected", "not approved", "denied")
  action_needed  — Meta requests more info / changes
  unknown        — page didn't render expected markers (log only)

Safety contract:
  - contention guard: defers when the browser is parked on an interactive
    non-dev surface (same rule as app_review_submit.py)
  - deduped alerts via state file — one TG per transition, never spam
  - never clicks anything; read-only page evals

    meta_review_status.py          # one probe (cron-safe)
    meta_review_status.py --json   # probe + print parsed status
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

SIDECAR = os.environ.get("FB_SIDECAR", "http://127.0.0.1:9226")
APP = os.environ.get("META_APP_ID", "1936126137016578")
BIZ = os.environ.get("META_BIZ_ID", "1558125105019725")
SUBMISSIONS_URL = (
    f"https://developers.facebook.com/apps/{APP}"
    f"/app-review/submissions/?business_id={BIZ}"
)
STATE = Path.home() / ".local/state/meta-review-status/state.json"
TG = Path(__file__).resolve().parents[2] / "telegram-alert-ops/scripts/tg_alert.py"
KEEPAWAKE = "http://127.0.0.1:8787/keepawake/facebook-browser-sidecar?ttl=3600"

ZW = "​‎‏⁠"


def _strip(t: str) -> str:
    return "".join(c for c in t if c not in ZW)


def _post(path: str, payload: dict, timeout: int = 45) -> dict:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(f"{SIDECAR}{path}", data=body,
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as f:
                return json.loads(f.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(15)
                continue
            raise
    return {}


def _eval(script: str, timeout: int = 40) -> str:
    try:
        r = _post("/debug/eval", {"script": script}, timeout=timeout)
        res = r.get("result")
        return res if isinstance(res, str) else json.dumps(res or "")
    except Exception as e:
        print(f"eval err: {e}")
        return ""


def _nav(url: str) -> None:
    _post("/debug/navigate", {"url": url}, timeout=60)
    time.sleep(10)


def _alert(sev: str, text: str) -> None:
    try:
        subprocess.run([sys.executable, str(TG), sev, text],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def _keepawake() -> None:
    try:
        req = urllib.request.Request(KEEPAWAKE, data=b"", method="POST")
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


STATUS_JS = """
(() => {
  const t = (document.body.innerText||'').replace(/[\\u200b\\u200e\\u200f\\ufeff]/g,'').toLowerCase();
  const has = (s) => t.includes(s);
  let status = 'unknown';
  if (has('this request is in review') || has('review in progress')) status = 'in_review';
  else if (has('approved') || has('has been published')) status = 'approved';
  else if (has('rejected') || has('not approved') || has('request was denied')) status = 'rejected';
  else if (has('action required') || has('we need more information') || has('update your submission')) status = 'action_needed';
  else if (has('no submissions') || has('submit for review')) status = 'draft';
  return JSON.stringify({status, len: t.length, url: location.pathname.slice(-60)});
})()
"""


def probe() -> dict:
    cur = _eval("location.href", timeout=15)
    safe = ("developers.facebook.com" in cur or cur.strip() in ("about:blank", "") or
            "facebook.com/notifications" in cur or
            cur.rstrip("/") in ("https://www.facebook.com", "https://facebook.com"))
    if not safe:
        print(f"browser busy or parked off-domain ({cur[:60]}) — deferring")
        return {"status": "_deferred_contention"}
    _nav(SUBMISSIONS_URL)
    raw = _eval(STATUS_JS, timeout=40)
    try:
        return json.loads(raw)
    except Exception:
        return {"status": "_parse_error", "raw": raw[:200]}


def main() -> int:
    json_only = "--json" in sys.argv
    _keepawake()
    res = probe()
    status = res.get("status", "unknown")
    print("status:", status, "| len:", res.get("len"), "| url:", res.get("url"))
    if json_only:
        print(json.dumps(res))
        return 0
    if status.startswith("_") or status == "unknown":
        return 0  # transient — log only
    st = _state()
    prev = st.get("status")
    st["status"] = status
    st["checked_at"] = time.time()
    _save_state(st)
    if prev and prev != status:
        sev = "P1" if status in ("approved", "rejected", "action_needed") else "P2"
        _alert(sev, f"Meta App Review submission status changed: {prev} → {status} "
                   f"(app {APP}, submission page). Check developers.facebook.com for details.")
        print(f"transition {prev} → {status} — alerted {sev}")
    elif not prev:
        print(f"baseline status recorded: {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
