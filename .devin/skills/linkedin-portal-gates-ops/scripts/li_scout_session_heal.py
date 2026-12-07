#!/usr/bin/env python3
"""li_scout_session_heal.py — keep the :9225 scout-sidecar LinkedIn session alive.

The scout/invite/engagement lanes run on `linkedin-browser-sidecar` (:9225).
When LinkedIn flags its stored session server-side, every voyager call 401s
and the scout silently seeds nothing. Verified unattended heal (2026-12-07):
transplant the engagement-browser bridge's live session — the bridge holds a
persistent LinkedIn session and `sidecar-relogin.py --watch` (hourly cron)
keeps that source alive.

  probe   GET /session -> logged_in:true? exit 0 (cheap, no navigation)
  heal    lane 1: bridge /session/start linkedin -> /session/extract ->
                  cookies dict -> POST :9225/session {cookies, verify:false}
          lane 2: docker cp bridge /app/cookies/linkedin_storage_state.json
                  -> POST :9225/session {storage_state, verify:false}
          then POST /session/clear-rate-limit -> GET /session verify

Bounds: at most 1 heal attempt per run, failure streak >= 3 alerts once
(deduped via state file) then backs off 1h between attempts so a dead bridge
source doesn't hammer the sidecar. Human fallback: noVNC login on the
bridge (:9223) or sidecar (:9225) — after ONE manual login the watcher
propagates the live session automatically.

Cron: */30 with flock -> ~/logs/li-scout-heal.log
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

SIDECAR = os.environ.get("LI_SIDECAR_URL", "http://localhost:9225")
BRIDGE_URL = os.environ.get("LI_BRIDGE_URL", "http://localhost:9223")
BRIDGE_CONTAINER = "engagement-browser"
BRIDGE_STATE_PATH = "/app/cookies/linkedin_storage_state.json"
STATE_FILE = Path.home() / ".local/state/li-scout-heal/state.json"
REPO = Path(__file__).resolve().parents[4]
TG_ALERT = REPO / ".devin/skills/telegram-alert-ops/scripts/tg_alert.py"
BACKOFF_SECS = 3600
ALERT_STREAK = 3

# Only LinkedIn session cookies — a full context cookie dump crashes the
# sidecar's Storage.setCookies ("Invalid cookie fields").
LI_COOKIES = {
    "li_at", "JSESSIONID", "liap", "bcookie", "bscookie", "lang", "li_rm",
    "aam_uuid", "lidc", "li_sugr", "_guid", "AnalyticsSyncHistory",
    "UserMatchHistory", "li_mc",
}


def _docker() -> str:
    return shutil.which("docker") or "docker.exe"


def _req(url: str, data: dict | None = None, timeout: int = 30) -> dict:
    body = json.dumps(data).encode() if data is not None else None
    r = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def _session() -> dict:
    try:
        return _req(f"{SIDECAR}/session", timeout=90)
    except Exception as e:
        return {"error": str(e)}


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def _save_state(s: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(s))


def _alert(text: str) -> None:
    if not TG_ALERT.exists():
        return
    subprocess.run([sys.executable, str(TG_ALERT), "ops", text],
                   capture_output=True, timeout=60)


def _live_extract() -> dict | None:
    """Bridge live LinkedIn cookies -> filtered dict, or None."""
    st = _req(f"{BRIDGE_URL}/session/status", timeout=20)
    if st.get("platform") != "linkedin":
        _req(f"{BRIDGE_URL}/session/start",
             data={"platform": "linkedin"}, timeout=60)
        time.sleep(15)
    ext = _req(f"{BRIDGE_URL}/session/extract", data={}, timeout=60)
    live = {k: v for k, v in (ext.get("cookies") or {}).items()
            if k in LI_COOKIES}
    return live if live.get("li_at") else None


def heal() -> int:
    sess = _session()
    if sess.get("logged_in") is True:
        _save_state({"streak": 0, "last_ok": time.time()})
        print("session ok", flush=True)
        return 0

    st = _load_state()
    streak = int(st.get("streak", 0)) + 1
    last_attempt = float(st.get("last_attempt", 0))
    if time.time() - last_attempt < BACKOFF_SECS:
        print(f"backoff ({int(time.time()-last_attempt)}s < {BACKOFF_SECS})",
              flush=True)
        _save_state({**st, "streak": streak})
        return 1

    print(f"session dead ({sess.get('error') or sess.get('url','?')}) "
          f"— healing", flush=True)

    with tempfile.NamedTemporaryFile(
            suffix=".json", delete=False) as tf:
        tmp = tf.name
    try:
        injected = None

        # Lane 1: bridge LIVE session -> extract -> cookies dict.
        try:
            live = _live_extract()
            if live:
                _req(f"{SIDECAR}/session",
                     data={"cookies": live, "verify": False}, timeout=60)
                injected = "live-extract"
            else:
                print("bridge has no li_at — falling back", flush=True)
        except Exception as e:
            print(f"live-extract lane failed: {e} — falling back", flush=True)

        # Lane 2: bridge storage_state file snapshot.
        if not injected:
            cp = subprocess.run(
                [_docker(), "cp",
                 f"{BRIDGE_CONTAINER}:{BRIDGE_STATE_PATH}", tmp],
                capture_output=True, text=True, timeout=60)
            if cp.returncode != 0:
                raise RuntimeError(f"docker cp: {cp.stderr.strip()[:200]}")
            storage_state = json.loads(Path(tmp).read_text())
            if not storage_state.get("cookies"):
                raise RuntimeError("bridge storage_state has no cookies")
            _req(f"{SIDECAR}/session", data={
                "storage_state": storage_state, "verify": False},
                timeout=60)
            injected = "storage-state-file"

        _req(f"{SIDECAR}/session/clear-rate-limit", data={}, timeout=30)
        time.sleep(8)  # context rebuild settle
        verify = _session()
        if verify.get("logged_in") is True:
            _save_state({"streak": 0, "last_ok": time.time(),
                         "last_heal": time.time(), "lane": injected})
            print(f"healed via {injected}: logged_in=true", flush=True)
            return 0
        raise RuntimeError(f"verify failed via {injected}: "
                           f"{verify.get('error') or verify}")
    except Exception as e:
        _save_state({"streak": streak, "last_attempt": time.time()})
        print(f"heal failed: {e}", flush=True)
        if streak >= ALERT_STREAK and not st.get("alerted"):
            _alert(f"[li-scout-heal] :9225 session heal failing x{streak}: "
                   f"{e} — human noVNC :9225 needed")
            _save_state({"streak": streak, "last_attempt": time.time(),
                         "alerted": True})
        return 1
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "heal"
    if cmd == "probe":
        s = _session()
        print(json.dumps(s))
        return 0 if s.get("logged_in") else 1
    return heal()


if __name__ == "__main__":
    sys.exit(main())
