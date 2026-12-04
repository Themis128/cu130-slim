#!/usr/bin/env python3
"""meta_relogin.py — unattended Meta Account relogin after a lock/checkpoint.

Closes the loop the 2026-12-04 incident exposed: Meta locks the Account
("Your account has been locked for 1 day"), every Meta-family
social_accounts row flips revoked, token probes return "needs to complete
a checkpoint", and the per-platform OAuth watchers keep minting consent
URLs that cannot succeed — each failed attempt deepens Meta's risk flag.

This tool is the account-level response, invoked by ig_bl_lane_watch and
reauth-watch when meta_lock_gate.py classifies ACCOUNT_LOCK/CHECKPOINT:

  1. gate check — exit fast unless verdict is ACCOUNT_LOCK/CHECKPOINT
  2. state cooldown — max attempts per window (Meta risk-flag guard)
  3. pre-flight — bridge :9223 up; if a live c_user/xs session already
     exists, skip to token re-mint. Phone ADB required for the number-
     match approval; without it we alert instead of burning attempts.
  4. unlock drive — meta_unlock_bridge login flow on the shared bridge,
     auto-approving the "tap NN" number-match via meta_approval_bridge
     (exact-match only — never guesses).
  5. token re-mint — instagram2 business_login lane
     (ig_bl_session_drive on CDP :9229) + facebook/threads OAuth consent
     drives (meta_oauth_drive) with the approval bridge watching in
     parallel for push-2FA gates.
  6. verify — re-run the gate; alert TG with the outcome.

Usage:
  meta_relogin.py --once      # cron/watchers entrypoint (cooldown-guarded)
  meta_relogin.py --status    # print state + gate verdict
  meta_relogin.py --force     # ignore cooldown (manual)

State: ~/.local/state/meta-relogin/state.json
Log:   ~/logs/meta-relogin.log
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]  # .devin/skills
REPO = SKILLS.parent
HOME = Path.home()

GATE = HERE / "meta_lock_gate.py"
UNLOCK = HERE / "meta_unlock_bridge.py"
APPROVAL = HERE / "meta_approval_bridge.py"
IG_DRIVE = SKILLS / "ig-business-login-ops" / "scripts" / "ig_bl_session_drive.py"
IG_WATCH = SKILLS / "ig-business-login-ops" / "scripts" / "ig_bl_lane_watch.py"
OAUTH_DRIVE = SKILLS / "meta-oauth-ops" / "scripts" / "meta_oauth_drive.py"
TG_ALERT = SKILLS / "telegram-alert-ops" / "scripts" / "tg_alert.py"
HOME_SCRIPTS = HOME / "scripts"

BRIDGE = os.environ.get("BRIDGE", "http://localhost:9223")
CDP = os.environ.get("META_CDP_URL", "http://192.168.96.1:9229")
STATE_DIR = HOME / ".local/state/meta-relogin"
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = HOME / "logs/meta-relogin.log"

MIN_INTERVAL_S = 45 * 60        # between relogin attempts
MAX_ATTEMPTS_24H = 4            # Meta risk-flag guard
LOCK_SCREEN_RE = ("locked your account", "unlock your meta account",
                  "we've locked", "account has been locked")


def _log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st))


def _alert(text: str, severity: str = "critical") -> None:
    if not TG_ALERT.is_file():
        return
    try:
        subprocess.run([sys.executable, str(TG_ALERT), severity, text[:1500]],
                       capture_output=True, text=True, timeout=30)
    except Exception as exc:
        _log(f"alert failed: {exc}")


def _gate(probe_text: str = "") -> dict:
    try:
        r = subprocess.run(
            [sys.executable, str(GATE), "check", "--json",
             "--probe-text", probe_text or "-"],
            input=probe_text or "", capture_output=True, text=True,
            timeout=120,
        )
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as exc:
        _log(f"gate check failed: {exc}")
        return {"verdict": "UNKNOWN", "reasons": [], "meta_dead": 0}


def _bridge_post(path: str, payload: dict, timeout: int = 60):
    req = urllib.request.Request(
        BRIDGE + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def _bridge_eval(expr: str):
    return _bridge_post("/session/evaluate", {"expression": expr}, 25).get("result")


def _bridge_cookies() -> dict:
    ck = _bridge_post("/session/cookies", {}, 20)
    names = set()
    if isinstance(ck, list):
        names = {c.get("name") for c in ck}
    elif isinstance(ck, dict):
        raw = ck.get("cookies") or ck.get("result") or []
        names = {c.get("name") for c in raw}
    return {"c_user": "c_user" in names, "xs": "xs" in names}


def _bridge_alive() -> bool:
    try:
        urllib.request.urlopen(BRIDGE + "/health", timeout=8).read()
        return True
    except Exception:
        return False


def _adb_candidates() -> list[str]:
    """Live phone endpoints: ADB_SERIAL env > connected ip:port devices
    (wireless debugging rebinds a random port per toggle — never assume
    :5555) > tailnet default."""
    env = os.environ.get("ADB_SERIAL")
    if env:
        return [env]
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True,
                             text=True, timeout=15).stdout
        devs = [l.split()[0] for l in out.splitlines()[1:]
                if len(l.split()) == 2 and l.split()[1] == "device"
                and "emulator" not in l.split()[0]]
        if devs:
            return devs
    except Exception:
        pass
    return ["100.84.31.85:5555"]


def _phone_alive() -> bool:
    for serial in _adb_candidates():
        try:
            subprocess.run(["adb", "connect", serial],
                           capture_output=True, text=True, timeout=12)
            g = subprocess.run(["adb", "-s", serial, "get-state"],
                               capture_output=True, text=True, timeout=12)
            if g.stdout.strip() == "device":
                os.environ["ADB_SERIAL"] = serial
                return True
        except Exception:
            continue
    return False


def _page_text() -> str:
    txt = _bridge_eval("document.body ? document.body.innerText.slice(0,3000) : ''")
    return str(txt or "")


def _tap_code() -> str | None:
    import re
    m = re.search(r"tap\s+(\d+)\s+to verify", _page_text(), re.I)
    return m.group(1) if m else None


def _approve_on_phone(number: str) -> bool:
    """Exact-match number approval via meta_approval_bridge (never guesses)."""
    try:
        r = subprocess.run(
            [sys.executable, str(APPROVAL), "match", number],
            capture_output=True, text=True, timeout=180,
        )
        out = (r.stdout + r.stderr)
        _log(f"approval match {number}: rc={r.returncode} {out.strip()[-200:]}")
        return r.returncode == 0
    except Exception as exc:
        _log(f"approval match failed: {exc}")
        return False


def _unlock_drive(pw: str) -> str:
    """Run the bridge login loop with auto number-match approval.

    Returns 'unlocked' | 'lock-screen' | 'failed'."""
    sys.path.insert(0, str(HERE))
    import meta_unlock_bridge as mu  # noqa: PLC0415

    start = _bridge_post("/session/start", {"platform": "facebook"}, 60)
    _log(f"bridge session start: {json.dumps(start)[:160]}")
    time.sleep(6)

    for attempt in range(3):
        res = mu.login(pw)
        _log(f"login[{attempt}]: {json.dumps(res)[:200]}")
        if res.get("logged_in"):
            ck = _bridge_cookies()
            if ck["c_user"] and ck["xs"]:
                return "unlocked"
        low = _page_text().lower()
        if any(s in low for s in LOCK_SCREEN_RE):
            _log("lock screen detected on bridge login surface")
            return "lock-screen"
        code = _tap_code()
        if code:
            _log(f"push-2FA tap code {code} — approving on phone")
            _approve_on_phone(code)
            # poll for session completion ~90s
            for _ in range(18):
                time.sleep(5)
                ck = _bridge_cookies()
                if ck["c_user"] and ck["xs"]:
                    return "unlocked"
                if _tap_code() and _tap_code() != code:
                    # new attempt -> new per-attempt code; approve it too
                    _approve_on_phone(_tap_code())
            continue
        time.sleep(6)
    return "failed"


def _env(key: str) -> str:
    p = REPO / ".env"
    try:
        for line in p.read_text(errors="replace").splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return os.environ.get(key, "")


def _remint_ig() -> str:
    """instagram2 business_login lane: IG session on :9229 + session drive."""
    sys.path.insert(0, str(SKILLS / "ig-business-login-ops" / "scripts"))
    try:
        import ig_bl_lane_watch as w  # noqa: PLC0415
        if not w._cdp_alive(CDP):
            return "cdp-unreachable"
        if not w._ensure_ig_session(CDP):
            return "ig-session-wall"
    except Exception as exc:
        _log(f"ig session ensure failed: {exc}")
    try:
        r = subprocess.run([sys.executable, str(IG_DRIVE), "--cdp", CDP],
                           capture_output=True, text=True, timeout=600)
        out = (r.stdout + r.stderr).strip()
        _log(f"ig remint rc={r.returncode} | {out[-300:]}")
        if r.returncode == 0:
            v = subprocess.run([sys.executable, str(IG_DRIVE), "--skip-drive"],
                               capture_output=True, text=True, timeout=180)
            return "ok" if v.returncode == 0 else "verify-failed"
        return f"rc={r.returncode}"
    except Exception as exc:
        _log(f"ig remint error: {exc}")
        return f"error:{exc}"


def _mint_urls(platforms: set[str]) -> dict[str, str]:
    sys.path.insert(0, str(HOME_SCRIPTS))
    try:
        import reauth_watch as rw  # noqa: PLC0415
        return rw.mint_urls(platforms)
    except Exception as exc:
        _log(f"mint_urls failed: {exc}")
        return {}


def _remint_oauth(platform: str, url: str) -> str:
    """Drive one OAuth consent on :9229 with approval-watch in parallel."""
    env_vars = dict(os.environ)
    env_vars.setdefault("FB_EMAIL", _env("FB_EMAIL"))
    env_vars.setdefault("FB_PASS", _env("FB_PASS") or _env("FB_PASSWORD"))
    watcher = subprocess.Popen(
        [sys.executable, str(APPROVAL), "watch", "--cdp", CDP,
         "--interval", "5", "--rounds", "70"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        r = subprocess.run([sys.executable, str(OAUTH_DRIVE), url,
                            "--cdp", CDP],
                           capture_output=True, text=True, timeout=330,
                           env=env_vars)
        lines = (r.stdout + r.stderr).strip().splitlines()
        verdict = lines[-1] if lines else "no-output"
        _log(f"oauth drive {platform}: {verdict[:200]}")
        return verdict
    except Exception as exc:
        _log(f"oauth drive {platform} error: {exc}")
        return f"error:{exc}"
    finally:
        watcher.terminate()


def _remint_meta_tokens() -> dict[str, str]:
    """Post-unlock token re-mint for the dead Meta OAuth lanes."""
    results = {}
    results["instagram2"] = _remint_ig()
    platforms = {"facebook", "threads"}
    urls = _mint_urls(platforms)
    for p in sorted(platforms):
        url = urls.get(p)
        if not url:
            results[p] = "mint-failed"
            continue
        results[p] = _remint_oauth(p, url)
    return results


def run_once(force: bool = False) -> int:
    st = _state()
    now = time.time()
    attempts = [t for t in st.get("attempts", []) if now - t < 86400]
    if not force:
        if now - float(st.get("last_attempt", 0)) < MIN_INTERVAL_S:
            _log("cooldown active — skip")
            return 0
        if len(attempts) >= MAX_ATTEMPTS_24H:
            _log("max attempts/24h reached — skip")
            return 0

    verdict = _gate()
    _log(f"gate verdict={verdict.get('verdict')} reasons={verdict.get('reasons')}")
    if verdict.get("verdict") not in ("ACCOUNT_LOCK", "CHECKPOINT"):
        if verdict.get("verdict") == "CLEAR":
            _save_state({"last_gate": "CLEAR", "checked_at": now})
        return 0

    attempts.append(now)
    _save_state({**st, "attempts": attempts, "last_attempt": now,
                 "last_gate": verdict.get("verdict")})

    if not _bridge_alive():
        _alert("Meta account LOCK detected but browser bridge :9223 is down — "
               "manual unlock needed on a trusted device.")
        return 1

    ck = _bridge_cookies()
    if ck["c_user"] and ck["xs"]:
        _log("bridge session already live — skipping login, reminting tokens")
    else:
        if not _phone_alive():
            _alert("Meta account LOCK detected — phone ADB unreachable, "
                   "cannot auto-approve number-match. Manual unlock: FB app "
                   "on the phone → approve login / complete lock screen.")
            return 1
        sys.path.insert(0, str(HERE))
        import meta_unlock_bridge as mu  # noqa: PLC0415
        pw = mu.get_password()
        if not pw:
            _alert("Meta account LOCK detected but no Meta password in "
                   "env/secret-store/.env — cannot attempt relogin.")
            return 1
        outcome = _unlock_drive(pw)
        _log(f"unlock outcome: {outcome}")
        if outcome == "lock-screen":
            _alert("Meta account LOCKED — bridge login hits the lock screen. "
                   "Unlock on the phone FB app: Menu → Accounts Center → "
                   "Password and security → complete the lock review "
                   "(Get started → confirm logins → new password).")
            return 3
        if outcome != "unlocked":
            _alert("Meta relogin attempt failed (no approval or login "
                   "rejected) — backing off per cooldown. Check "
                   "~/logs/meta-relogin.log.")
            return 1
        _alert("Meta Account unlocked via bridge + phone approval — "
               "re-minting tokens.", severity="ops")

    results = _remint_meta_tokens()
    _log(f"remint results: {results}")

    post = _gate()
    _save_state({**_state(), "last_result": results,
                 "last_gate_after": post.get("verdict"),
                 "unlocked_at": now})
    if post.get("verdict") in ("CLEAR", "PER_TOKEN"):
        _alert("Meta relogin complete — tokens re-minting; gate now "
               f"{post.get('verdict')} (meta_dead={post.get('meta_dead')}). "
               f"Remint: {results}", severity="ops")
        return 0
    _alert("Meta unlocked but gate still "
           f"{post.get('verdict')} — token rows may need another sweep. "
           f"Remint: {results}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    if args.status:
        st = _state()
        print(json.dumps({"state": st, "gate": _gate()}, indent=2)[:2000])
        return 0
    return run_once(force=args.force)


if __name__ == "__main__":
    sys.exit(main())
