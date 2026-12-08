#!/usr/bin/env python3
"""li_scout_session_heal.py — keep the :9225 scout-sidecar LinkedIn session alive.

The scout/invite/engagement lanes run on `linkedin-browser-sidecar` (:9225).
When LinkedIn flags its stored session server-side, every voyager call 401s
and the scout silently seeds nothing. Verified unattended heal (2026-12-07):
transplant the engagement-browser bridge's live session — the bridge holds a
persistent LinkedIn session and `sidecar-relogin.py --watch` (hourly cron)
keeps that source alive.

  probe   GET /session -> logged_in:true? exit 0 (cheap, no navigation)
  heal    lane 0: POST :9225/login/start on the sidecar's persistent
                  profile — mints li_at under the sidecar's OWN stable
                  fingerprint (no foreign-token replay). PIN/2FA or an
                  eaten submit aborts the lane. Creds come from env or
                  the sidecar container env; LI_SIDECAR_MINT=0 disables.
          lane 1: bridge /session/start linkedin -> /session/extract ->
                  cookies dict -> POST :9225/session {cookies, verify:false}
                  (if the bridge has no li_at, drive its reCAPTCHA "I'm
                  not a robot" checkbox first — verified unattended
                  2026-12-07 x2 on the trusted bridge profile)
          lane 2: docker cp bridge /app/cookies/linkedin_storage_state.json
                  -> POST :9225/session {storage_state, verify:false}
          then POST /session/clear-rate-limit -> GET /session verify

Lane order rationale: transplanting a bridge-minted li_at exercises it
under the sidecar's fingerprint — LinkedIn reads that as session hijack
and revokes the token (3 mints died in ~40min each on 2026-12-07). The
persistent-profile sidecar (LINKEDIN_PERSISTENT_PROFILE=1) can mint its
own session, so lanes 1-2 are the emergency fallback, not the primary.

Purge storm: when LinkedIn is in an account flag cycle it kills EVERY
li_at server-side, including fresh bridge mints (~40min TTL observed
2026-12-07). If a bridge mint dies inside MINT_TTL_SECS the watcher holds
PURGE_BACKOFF_SECS and alerts instead of churning mints.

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
STATE_FILE = Path(os.environ.get(
    "LI_HEAL_STATE_DIR", Path.home() / ".local/state/li-scout-heal")
) / "state.json"
# Repo root for the tg_alert script — absent inside the k8s pod, where
# _alert simply no-ops (the host cron remains the alert authority).
try:
    REPO = Path(__file__).resolve().parents[4]
except IndexError:
    REPO = Path("/nonexistent")
TG_ALERT = REPO / ".devin/skills/telegram-alert-ops/scripts/tg_alert.py"
BACKOFF_SECS = 3600
ALERT_STREAK = 3
MINT_TTL_SECS = 7200        # a bridge mint dying inside this = purge storm
PURGE_BACKOFF_SECS = 21600  # hold this long after a purge kill

# Locates the visible reCAPTCHA anchor iframe (checkbox ~28px in, vertically
# centered) and detects an escalated bframe challenge — that one is a human
# gate, we never touch it.
_EVAL_CAPTCHA = """(() => {
  const out = {checkbox: null, challenge: false};
  document.querySelectorAll('iframe').forEach(f => {
    const r = f.getBoundingClientRect();
    const src = f.src || '';
    if (src.indexOf('recaptcha') >= 0 && src.indexOf('anchor') >= 0 && r.width > 100)
      out.checkbox = {x: r.x + 28, y: r.y + r.height / 2};
    if (src.indexOf('bframe') >= 0 && r.width > 200 && r.height > 200)
      out.challenge = true;
  });
  return out;
})()"""

# Maps the bridge login surface in one evaluate: reCAPTCHA state, the
# remembered-profile chooser, and whether the credential form is visible.
_EVAL_LOGIN_SURFACE = """(() => {
  const out = {checkbox: null, challenge: false, chooser: false, credentialForm: false,
    url: location.href, title: document.title};
  document.querySelectorAll('iframe').forEach(f => {
    const r = f.getBoundingClientRect();
    const src = f.src || '';
    if (src.indexOf('recaptcha') >= 0 && src.indexOf('anchor') >= 0 && r.width > 100)
      out.checkbox = {x: r.x + 28, y: r.y + r.height / 2};
    if (src.indexOf('bframe') >= 0 && r.width > 200 && r.height > 200)
      out.challenge = true;
  });
  const text = (document.body && document.body.innerText || '').slice(0, 4000);
  out.chooser = /welcome back|sign in using another account|choose an account|use another account/i.test(text);
  out.credentialForm = !!document.querySelector(
    'input#password, input[name="session_password"], input[type="password"], input[autocomplete~="current-password" i]'
  );
  return out;
})()"""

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


def _sidecar_container() -> str:
    """Resolve the sidecar container name. Compose sets container_name, but
    the WSL recreate removal race can leave a hash-prefixed name
    (<id>_linkedin-browser-sidecar) that breaks every `docker exec
    linkedin-browser-sidecar` call — observed 2026-12-07 when lane 0
    silently skipped because _load_creds couldn't find the container.
    Fall back to the compose-service label lookup."""
    try:
        r = subprocess.run(
            [_docker(), "ps", "-aq",
             "--filter", "label=com.docker.compose.service=linkedin-browser-sidecar",
             "--filter", "status=running"],
            capture_output=True, text=True, timeout=15)
        cid = r.stdout.split()[0] if r.stdout.split() else ""
        if cid:
            name = subprocess.run(
                [_docker(), "inspect", "--format", "{{.Name}}", cid],
                capture_output=True, text=True, timeout=15).stdout.strip()
            if name:
                return name.lstrip("/")
    except Exception:
        pass
    return "linkedin-browser-sidecar"


def _load_creds() -> tuple | None:
    """LINKEDIN_EMAIL/LINKEDIN_PASSWORD from env, else the sidecar
    container env (the compose file already injects them there)."""
    email = os.environ.get("LINKEDIN_EMAIL")
    pwd = os.environ.get("LINKEDIN_PASSWORD")
    if email and pwd:
        return email, pwd
    container = _sidecar_container()
    try:
        email = subprocess.run(
            [_docker(), "exec", container,
             "printenv", "LINKEDIN_EMAIL"],
            capture_output=True, text=True, timeout=15).stdout.strip()
        pwd = subprocess.run(
            [_docker(), "exec", container,
             "printenv", "LINKEDIN_PASSWORD"],
            capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception:
        return None
    return (email, pwd) if email and pwd else None


def _sidecar_relogin(creds: tuple) -> bool:
    """Mint li_at on the sidecar's own persistent profile via /login/start.

    The credential submit was silently eaten on the ephemeral context
    (2026-12-07); the persistent profile keeps one fingerprint across
    boots so a native mint is worth one bounded try before the bridge
    transplant fallback. A PIN/method stage is a human gate — abort.
    """
    email, pwd = creds
    try:
        r = _req(f"{SIDECAR}/login/start",
                 data={"username": email, "password": pwd}, timeout=300)
    except Exception as e:
        print(f"sidecar mint failed: {str(e)[:160]}", flush=True)
        return False
    if r.get("logged_in") is True:
        return True
    stage = r.get("stage")
    if (r.get("two_factor_required")
            or stage in ("enter_code", "select_method", "checkpoint")):
        print(f"sidecar mint hit {stage or '2fa'} — human gate "
              f"({str(r.get('message') or '')[:100]} url={r.get('url', '')})",
              flush=True)
    else:
        print(f"sidecar mint rejected (stage={stage or '?'}: "
              f"{str(r.get('error') or r.get('message') or '')[:120]} "
              f"url={r.get('url', '')})",
              flush=True)
    return False


def _bridge_logged_in() -> bool:
    try:
        st = _req(f"{BRIDGE_URL}/session/status", timeout=20)
    except Exception:
        return False
    return st.get("status") == "done" or \
        "li_at" in (st.get("cookies_found") or [])


def _bridge_relogin(creds: tuple | None = None) -> bool:
    """Drive the bridge's LinkedIn login gate unattended.

    The trusted persistent profile usually passes reCAPTCHA "I'm not a robot"
    with a single checkbox mouse-click. The remembered-profile chooser is a
    separate wall: click "Sign in using another account", then submit the
    stored credentials once. An escalated image challenge is a human gate.
    """
    st = _req(f"{BRIDGE_URL}/session/status", timeout=20)
    if st.get("platform") != "linkedin" or st.get("status") != "waiting":
        _req(f"{BRIDGE_URL}/session/start",
             data={"platform": "linkedin"}, timeout=60)

    creds_attempted = False
    # ~145s: page settle, chooser click, captcha render, credential submit,
    # and post-submit navigation on a just-restarted bridge browser.
    for _ in range(18):
        time.sleep(8)
        if _bridge_logged_in():
            return True
        try:
            res = _req(f"{BRIDGE_URL}/session/evaluate",
                       data={"expression": _EVAL_LOGIN_SURFACE}, timeout=30)
        except Exception:
            continue
        surface = res.get("result") or {}
        if surface.get("challenge"):
            print("bridge re-login hit an image challenge — human gate",
                  flush=True)
            return False
        if surface.get("chooser"):
            try:
                _req(f"{BRIDGE_URL}/session/click", data={
                    "selector": 'a, button, [role="button"]',
                    "text": "Sign in using another account",
                }, timeout=30)
                continue
            except Exception:
                pass
        box = surface.get("checkbox")
        if box:
            try:
                _req(f"{BRIDGE_URL}/session/mouse-click",
                     data={"x": box["x"], "y": box["y"]}, timeout=30)
            except Exception:
                pass
        if creds and surface.get("credentialForm") and not creds_attempted:
            email, pwd = creds
            try:
                out = _req(f"{BRIDGE_URL}/session/login", data={
                    "username": email, "password": pwd,
                }, timeout=90)
                creds_attempted = True
                print("bridge credential submit: "
                      f"{out.get('status') or out.get('message') or 'submitted'}",
                      flush=True)
            except Exception as e:
                creds_attempted = True
                print(f"bridge credential submit failed: {str(e)[:120]}",
                      flush=True)
    return _bridge_logged_in()


def heal() -> int:
    st = _load_state()

    # Fully-quiet purge hold: the previous pass OBSERVED the session dead
    # inside MINT_TTL_SECS of a heal/mint — LinkedIn is invalidating every
    # session account-side. During the storm every request (including the
    # /session probe's /feed navigation) is itself flag traffic, so the
    # hold suppresses probing entirely until it lapses.
    last_good = max(float(st.get("last_mint", 0)),
                    float(st.get("last_heal", 0)))
    last_dead = float(st.get("last_dead", 0))
    young_death = (last_good and last_dead >= last_good
                   and last_dead - last_good < MINT_TTL_SECS)
    if young_death and time.time() < last_good + PURGE_BACKOFF_SECS:
        left = int((last_good + PURGE_BACKOFF_SECS - time.time()) / 60)
        print(f"purge storm: session died {int((last_dead-last_good)/60)}"
              f"min after heal — holding {left}min (quiet)", flush=True)
        if not st.get("purge_alerted"):
            _alert("[li-scout-heal] LinkedIn purge storm: healed session "
                   f"died in {int((last_dead-last_good)/60)}min — lane "
                   f"quiet {PURGE_BACKOFF_SECS//3600}h, then auto re-mint "
                   "resumes; human noVNC login on :9223 only if mints "
                   "keep dying")
            _save_state({**st, "purge_alerted": True})
        return 1

    sess = _session()
    if sess.get("logged_in") is True:
        _save_state({**st, "streak": 0, "last_ok": time.time()})
        print("session ok", flush=True)
        return 0

    st = {**st, "last_dead": time.time()}

    # First observation of a young death — arm the quiet hold now (this
    # pass already paid the probe; subsequent passes stay silent).
    if young_death or (last_good and time.time() - last_good < MINT_TTL_SECS):
        hold_until = last_good + PURGE_BACKOFF_SECS
        left = int((hold_until - time.time()) / 60)
        print(f"purge storm: session died {int((time.time()-last_good)/60)}"
              f"min after heal — holding {left}min (quiet)", flush=True)
        _save_state({**st, "streak": int(st.get("streak", 0)) + 1})
        if not st.get("purge_alerted"):
            _alert("[li-scout-heal] LinkedIn purge storm: healed session "
                   f"died in {int((time.time()-last_good)/60)}min — lane "
                   f"quiet {PURGE_BACKOFF_SECS//3600}h, then auto re-mint "
                   "resumes; human noVNC login on :9223 only if mints "
                   "keep dying")
            _save_state({**st, "streak": int(st.get("streak", 0)) + 1,
                         "purge_alerted": True})
        return 1

    streak = int(st.get("streak", 0)) + 1
    last_attempt = float(st.get("last_attempt", 0))
    if time.time() - last_attempt < BACKOFF_SECS:
        print(f"backoff ({int(time.time()-last_attempt)}s < {BACKOFF_SECS})",
              flush=True)
        _save_state({**st, "streak": streak})
        # a scheduled hold is a healthy pass, not a failure — keeps the
        # k8s CronJob from marking routine backoff runs as Failed
        return 0

    print(f"session dead ({sess.get('error') or sess.get('url','?')}) "
          f"— healing", flush=True)

    with tempfile.NamedTemporaryFile(
            suffix=".json", delete=False) as tf:
        tmp = tf.name
    try:
        injected = None

        # Lane 0: mint on the sidecar's own persistent profile — the only
        # lane producing a session LinkedIn cannot flag as a foreign-
        # fingerprint transplant. Skipped without resolvable creds or when
        # LI_SIDECAR_MINT=0; a failure falls through to the bridge lanes.
        creds = None
        if os.environ.get("LI_SIDECAR_MINT", "1") != "0":
            creds = _load_creds()
        if creds and _sidecar_relogin(creds):
            _save_state({**_load_state(), "last_mint": time.time(),
                         "purge_alerted": False})
            injected = "sidecar-native"

        # Lane 1: bridge LIVE session -> extract -> cookies dict.
        if not injected:
            try:
                live = _live_extract()
                if not live:
                    # No li_at anywhere -> re-mint on the bridge by driving
                    # the trusted-profile reCAPTCHA checkbox.
                    print("bridge has no li_at — driving bridge re-login",
                          flush=True)
                    if _bridge_relogin(creds):
                        _save_state({**_load_state(),
                                     "last_mint": time.time(),
                                     "purge_alerted": False})
                        live = _live_extract()
                if live:
                    _req(f"{SIDECAR}/session",
                         data={"cookies": live, "verify": False},
                         timeout=60)
                    injected = "live-extract"
                else:
                    print("bridge has no usable session — falling back",
                          flush=True)
            except Exception as e:
                print(f"live-extract lane failed: {e} — falling back",
                      flush=True)

        # Lane 2: bridge storage_state file snapshot (host-only — the k8s
        # CronJob pod has no docker binary).
        if not injected and not shutil.which("docker"):
            raise RuntimeError("no bridge session + no docker for "
                               "storage-state fallback")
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
