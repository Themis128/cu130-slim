#!/usr/bin/env python3
"""meta_review_graph_status.py — App Review verdict probe via the Graph API.

Sidecar-free complement to meta_review_status.py (which scrapes the
submissions DOM on :9226 and defers on contention). Meta exposes approved
permissions on the Application edge:

    GET /{app-id}/permissions?access_token={app-id}|{app-secret}
    -> {"data": [{"permission": "...", "status": "live"}, ...]}

Only *approved* (status=live) permissions appear — unapproved and
in-review permissions are absent. So this tool answers "did the review
grant land yet" without touching the browser at all.

Submitted set for app 1936126137016578 (submission 2047300442565813,
2026-12-10): instagram_business_manage_comments, ads_management,
ads_read, pages_manage_posts, pages_read_engagement, pages_show_list,
threads_basic (+ whatever else was listed — extend SUBMITTED below if
the submission changes).

    meta_review_graph_status.py           # probe + diff vs submitted set
    meta_review_graph_status.py --json    # machine-readable
    meta_review_graph_status.py --watch   # poll every 30min, TG on grant

Exit 0 = all submitted perms live; 1 = pending; 2 = API/cred error.
Secrets are read from ~/cu130-slim/.env at runtime — never argv, never
printed.
"""

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

APP_ID = os.environ.get("META_APP_ID", "1936126137016578")
ENV_FILE = Path.home() / "cu130-slim" / ".env"
GRAPH = "https://graph.facebook.com/v21.0"

# Permissions requested in submission 2047300442565813 (2026-12-10).
# Note: pages_manage_ads was NOT a literal row — ads shipped as
# ads_management + ads_read (see serena meta-app-review-1936126137016578).
SUBMITTED = [
    "instagram_business_manage_comments",
    "ads_management",
    "ads_read",
    "pages_manage_posts",
    "pages_read_engagement",
    "pages_show_list",
    "threads_basic",
]

STATE = Path.home() / ".local/state/meta-review-graph/state.json"
TG = (Path(__file__).resolve().parents[2]
      / "telegram-alert-ops" / "scripts" / "tg_alert.py")


def _env() -> dict:
    out = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def live_permissions() -> dict:
    """Return {permission: status} for all live perms on the app."""
    env = _env()
    app_id = env.get("FACEBOOK_CLIENT_ID") or APP_ID
    secret = env.get("META_APP_SECRET") or env.get("FACEBOOK_CLIENT_SECRET", "")
    if not secret:
        raise RuntimeError("META_APP_SECRET/FACEBOOK_CLIENT_SECRET missing in .env")
    token = f"{app_id}|{secret}"
    url = (f"{GRAPH}/{app_id}/permissions?fields=permission,status"
           f"&access_token={urllib.parse.quote(token)}")
    with urllib.request.urlopen(url, timeout=20) as f:
        data = json.loads(f.read())
    return {p["permission"]: p.get("status", "?") for p in data.get("data", [])}


def diff(live: dict) -> tuple[list, list]:
    granted = [p for p in SUBMITTED if live.get(p) == "live"]
    pending = [p for p in SUBMITTED if p not in granted]
    extra = sorted(set(live) - set(SUBMITTED) - {"email", "public_profile"})
    return granted, pending, extra


def _tg(text: str) -> None:
    try:
        subprocess.run([sys.executable, str(TG), "ops", text],
                       timeout=30, capture_output=True)
    except Exception:
        pass


def probe(alert: bool = False) -> int:
    try:
        live = live_permissions()
    except Exception as e:
        print(f"graph probe failed: {e}")
        return 2
    granted, pending, extra = diff(live)
    print(f"live perms total: {len(live)}")
    print(f"submitted granted ({len(granted)}/{len(SUBMITTED)}): {granted}")
    if pending:
        print(f"still pending: {pending}")
    if extra:
        print(f"other live (not in submitted set): {extra}")

    if alert:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        prev = {}
        if STATE.exists():
            try:
                prev = json.loads(STATE.read_text())
            except Exception:
                pass
        newly = [p for p in granted if p not in prev.get("granted", [])]
        if newly:
            _tg(f"Meta App Review: NEW permissions live — {', '.join(newly)} "
                f"({len(granted)}/{len(SUBMITTED)} submitted granted)")
        STATE.write_text(json.dumps({"granted": granted, "ts": time.time()}))
    return 0 if not pending else 1


def watch(interval: int = 1800) -> None:
    print(f"watching every {interval}s — Ctrl-C to stop")
    while True:
        rc = probe(alert=True)
        time.sleep(interval if rc == 1 else 300)


if __name__ == "__main__":
    if "--json" in sys.argv:
        try:
            live = live_permissions()
            granted, pending, extra = diff(live)
            print(json.dumps({"live_total": len(live), "granted": granted,
                              "pending": pending, "other_live": extra}))
            sys.exit(0 if not pending else 1)
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            sys.exit(2)
    if "--watch" in sys.argv:
        watch()
    else:
        sys.exit(probe(alert="--alert" in sys.argv))
