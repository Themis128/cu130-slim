#!/usr/bin/env python3
"""ig_fb_session_heal.py — keep the facebook-browser-sidecar FB session alive.

The instagram_reauth lane (and every FB/IG publish path) dies on a
login_wall / 2FA checkpoint when the sidecar's Facebook session expires.
This host-side healer closes that gap unattended:

  1. GET /session/validate on the sidecar (via ``docker exec`` + node
     fetch — the sidecar publishes no host port).
  2. If logged out -> POST /login with FACEBOOK_USERNAME/FACEBOOK_PASSWORD.
  3. ``two_factor_required`` -> pull the SMS code off the phone via
     phone-2fa-ops ``fb_code.py`` (ADB notification dump) and retry
     /login with ``verification_code``.
  4. Drive post-checkpoint clicks ("This was me", "Save", "Continue")
     via /debug/eval, then re-validate.
  5. If the sidecar login stalls on Meta's "approve this login" prompt,
     drive the SAME account's live session on the engagement-browser
     bridge (:9223) to click the approval — the "other device" lane.

Login attempts are throttled (default 30 min between attempts) — repeated
FB logins themselves trigger checkpoints. Validation probes are cheap and
always run.

Env: reads FACEBOOK_USERNAME/FACEBOOK_PASSWORD from ~/cu130-slim/.env.
Log:   ~/logs/ig-fb-session-heal.log
State: ~/.local/state/ig-fb-heal/state.json
Usage: ig_fb_session_heal.py [--once] [--min-interval 1800]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
REPO = HOME / "cu130-slim"
ENV_FILE = REPO / ".env"
SIDECAR_CONTAINER = os.environ.get("FB_SIDECAR_CONTAINER", "facebook-browser-sidecar")
SIDECAR_URL = "http://localhost:9226"

_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / ".devin/skills/social-stack-ops/scripts"))
try:
    from sidecar_wake import wake_service as _wake_service
except Exception:  # noqa: BLE001
    _wake_service = None
FB_CODE = REPO / ".devin/skills/phone-2fa-ops/scripts/fb_code.py"
TG_ALERT = REPO / ".devin/skills/telegram-alert-ops/scripts/tg_alert.py"
STATE_DIR = HOME / ".local/state/ig-fb-heal"
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = HOME / "logs/ig-fb-session-heal.log"
DEFAULT_MIN_INTERVAL = 1800  # 30 min between login attempts
# A sidecar restart mid-approval-wait destroys the pending Meta login
# (fresh browser -> about:blank -> /session not logged in). Observed
# 2026-11-13: deploy-watch compose-ups recreated all browser sidecars on
# every master merge, killing 3 consecutive approval cycles. Defer
# login attempts until the sidecar has been up this long.
CHURN_GUARD_S = 600

# Post-login checkpoint buttons (fbchat flow: save_device -> "This was me"
# -> save device again). Deny/cancel is never clicked.
_CHECKPOINT_JS = """
(() => {
  // Only touch checkpoint/login pages — never click arbitrary FB UI.
  if (!/checkpoint|two_factor|approvals|\\/login/.test(location.href)) {
    return 'not-checkpoint:' + location.href.slice(0, 60);
  }
  const els = [...document.querySelectorAll(
      'button,[role=button],input[type=submit],div[tabindex]')];
  const vis = e => { const r = e.getBoundingClientRect();
                     return r.width > 0 && r.height > 0; };
  const txt = e => (e.innerText || e.value || e.getAttribute('aria-label') || "").trim();
  const deny = /cancel|decline|not now|maybe later|deny|this wasn't me|next items/i;
  const ok = /this was me|^save$|^continue$|^allow$|^confirm$|got it|stay logged in/i;
  const b = els.filter(vis).find(e => ok.test(txt(e)) && txt(e).length < 60 && !deny.test(txt(e)));
  if (b) { b.click(); return 'clicked:' + txt(b).slice(0, 40); }
  return 'no-button';
})()
"""


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state))


def sidecar(path: str, payload: dict | None = None, timeout: int = 120) -> dict:
    """Call the sidecar HTTP API through `docker exec` + node fetch.

    The sidecar only listens inside the compose network (no host port),
    and node:22-slim has no curl — node fetch is the reliable transport.
    """
    req = json.dumps({"path": path, "method": "POST" if payload is not None else "GET",
                      "body": payload})
    js = (
        "let d='';process.stdin.on('data',c=>d+=c).on('end',async()=>{"
        "const r=JSON.parse(d);"
        "const res=await fetch('" + SIDECAR_URL + "'+r.path,{"
        "method:r.method,headers:{'Content-Type':'application/json'},"
        "body:r.body?JSON.stringify(r.body):undefined});"
        "process.stdout.write(await res.text());})"
    )
    try:
        out = subprocess.run(
            ["docker", "exec", "-i", SIDECAR_CONTAINER, "node", "-e", js],
            input=req, capture_output=True, text=True, timeout=timeout,
        )
        if out.returncode != 0 and _wake_service:
            # Idle-slept container — wake via stack-ops and retry once.
            if _wake_service(SIDECAR_CONTAINER, timeout=130):
                out = subprocess.run(
                    ["docker", "exec", "-i", SIDECAR_CONTAINER, "node", "-e", js],
                    input=req, capture_output=True, text=True, timeout=timeout,
                )
        if out.returncode != 0:
            return {"error": f"exec rc={out.returncode}: {out.stderr.strip()[:200]}"}
        return json.loads(out.stdout or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:200]}


def _adb_bin() -> str:
    """Resolve adb: PATH first, then the Windows SDK adb.exe via WSL interop."""
    import shutil
    if shutil.which("adb"):
        return "adb"
    win = Path(
        "/mnt/c/Users/tbaltzakis/AppData/Local/Android/Sdk/platform-tools/adb.exe"
    )
    return str(win) if win.exists() else "adb"


# Meta's logged-out homepage shows a profile picker ("<Name> Continue /
# Use another profile") instead of the login form — clicking the profile
# card re-logs the session with NO credentials and NO checkpoint.
# JS .click() doesn't reach the card's React handler reliably, so we
# extract the display name and use the sidecar's real-mouse /debug/click.
_PICKER_NAME_JS = """
(() => {
  const m = document.querySelector('[role=main]');
  if (!m || !/use another profile/i.test(m.innerText || '')) return '';
  const lines = (m.innerText || '').split('\\n')
      .map(s => s.trim()).filter(Boolean);
  return lines[0] || '';
})()
"""


# "Approve this login" prompt on OTHER logged-in Meta sessions — only
# fires when approval-context text is present; deny/"wasn't me" never
# matches. Runs on the engagement-browser bridge (:9223).
_BRIDGE_APPROVE_JS = """
(() => {
  const t = (document.body.innerText || '').slice(0, 4000);
  const approval = /was this you|approve (this|your) login|login attempt|it was me|this was me|unusual login|did you (try|attempt)/i.test(t);
  if (!approval) return 'no-approval-prompt';
  const els = [...document.querySelectorAll(
      'button,[role=button],a[role=link],div[tabindex]')];
  const vis = e => { const r = e.getBoundingClientRect();
                     return r.width > 0 && r.height > 0; };
  const txt = e => (e.innerText || e.getAttribute('aria-label') || '').trim();
  const deny = /wasn't me|not me|deny|decline|this was not|don't approve/i;
  const ok = /this was me|it was me|approve|yes,? (it|this) was me|confirm/i;
  const b = els.filter(vis).find(e => ok.test(txt(e)) && txt(e).length < 60 && !deny.test(txt(e)));
  if (b) { b.click(); return 'clicked:' + txt(b).slice(0, 40); }
  return 'approval-visible-no-button';
})()
"""


def bridge_eval(expr: str, timeout: int = 45) -> dict:
    """Evaluate JS on the engagement-browser bridge via docker exec curl.

    The bridge publishes no host port; engagement-browser is a node
    container with curl. Returns {} when the bridge is asleep/unreachable.
    """
    body = json.dumps({"expression": expr})
    try:
        out = subprocess.run(
            ["docker", "exec", "-i", "engagement-browser", "curl",
             "-sm30", "-X", "POST", "-H", "Content-Type: application/json",
             "--data-binary", "@-", "http://localhost:9223/session/evaluate"],
            input=body, capture_output=True, text=True, timeout=timeout,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return {}
        return json.loads(out.stdout)
    except Exception:  # noqa: BLE001
        return {}


def bridge_approve() -> str:
    """Click Meta's 'approve this login' prompt on the bridge session."""
    bridge_eval("location.href='https://www.facebook.com/'", timeout=20)
    time.sleep(8)
    r = bridge_eval(_BRIDGE_APPROVE_JS)
    result = str(r.get("result") or "")[:80]
    log(f"bridge approve -> {result or r}")
    return result


def totp_code(env: dict[str, str]) -> str | None:
    """Current TOTP from META_TOTP_SECRET (authenticator app enrolled
    2026-11-15). Preferred 2FA source — local, no phone/SMS dependency."""
    secret = (env.get("META_TOTP_SECRET") or "").strip()
    if not secret:
        return None
    try:
        import pyotp
        return pyotp.TOTP(secret).now()
    except Exception as exc:  # noqa: BLE001
        log(f"totp failed: {exc}")
        return None


def fb_code(timeout_s: int = 150) -> str | None:
    """Newest Meta 2FA code from the phone's notification shade (ADB)."""
    env = dict(os.environ, ADB=_adb_bin())
    try:
        out = subprocess.run(
            [sys.executable, str(FB_CODE), "--latest"],
            capture_output=True, text=True, timeout=timeout_s, env=env,
        )
        code = (out.stdout or "").strip().splitlines()
        if out.returncode == 0 and code:
            return code[0].strip()
    except Exception as exc:  # noqa: BLE001
        log(f"fb_code failed: {exc}")
    return termux_sms_code() or email_code()


def email_code(timeout_s: int = 45) -> str | None:
    """Fallback lane: Meta emails the login code — poll the mailbox.

    Meta/Facebook send "Your confirmation code" emails to the account
    address; the cloudless.gr mailbox is IMAP-readable (same creds as
    report-watch.py). Only codes from Meta senders, <45min old.
    """
    import imaplib
    import re

    env = load_env()
    password = env.get("MAIL_TBALTZAKIS_PASSWORD") or env.get("MAILBOX_PASSWORD")
    if not password:
        return None
    code_re = re.compile(
        r"(?:confirmation code|security code|login code|is your code)"
        r"[^0-9]{0,60}(\d{5,8})|(\d{6,8}) is your (?:Facebook|Instagram|Meta)",
        re.I,
    )
    try:
        mail = imaplib.IMAP4_SSL("192.168.1.130", 993, timeout=timeout_s)
        mail.login("tbaltzakis@cloudless.gr", password)
        mail.select("INBOX")
        # scan today's mail, filter Meta senders client-side
        since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - 86400))
        _, data = mail.search(None, "SINCE", since)
        ids = (data[0] or b"").split()[-40:]
        cutoff = time.time() - 45 * 60
        for mid in reversed(ids):
            _, msg_data = mail.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (DATE FROM SUBJECT)] BODY.PEEK[TEXT])")
            raw = b""
            for part in msg_data:
                if isinstance(part, tuple):
                    raw += part[1]
            if not raw:
                continue
            # date check on the raw header block
            head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
            if not re.search(r"facebook|meta\.com|instagram", head, re.I):
                continue
            m_date = re.search(r"Date:\s*(.+)", head)
            if m_date:
                try:
                    from email.utils import parsedate_to_datetime
                    if parsedate_to_datetime(m_date.group(1)).timestamp() < cutoff:
                        continue
                except Exception:  # noqa: BLE001
                    pass
            text = raw.decode("utf-8", "replace")
            m = code_re.search(text)
            if m:
                code = next(g for g in m.groups() if g)
                mail.logout()
                return code
        mail.logout()
    except Exception as exc:  # noqa: BLE001
        log(f"email_code failed: {exc}")
    return None


def termux_sms_code(timeout_s: int = 30) -> str | None:
    """Fallback lane: termux-sms-list over Tailscale ssh (:8022).

    Works when wireless ADB is off but Termux sshd is up — needs a key
    authorized on the phone (~/.ssh/id_rsa_win historically; tries any
    local key as fallback). Meta/WhatsApp sender lines only.
    """
    import re
    host = os.environ.get("PHONE_SSH_HOST", "100.84.31.85")
    # Canonical phone key is id_ed25519_phone (mapped in ~/.ssh/config);
    # the older id_rsa_win path only exists on the Windows side.
    key_candidates = [
        str(HOME / ".ssh/id_ed25519_phone"),
        str(HOME / ".ssh/id_rsa_win"),
        str(HOME / ".ssh/omv_id_rsa"),
        str(Path("/mnt/c/Users/tbaltzakis/.ssh/id_rsa")),
    ]
    for key in key_candidates:
        if not Path(key).exists():
            continue
        try:
            out = subprocess.run(
                ["ssh", "-o", "BatchMode=yes",
                 "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=no",
                 "-i", key, f"u0_a357@{host}", "termux-sms-list -l 8"],
                capture_output=True, text=True, timeout=timeout_s,
            )
            if out.returncode != 0:
                continue
            # Meta/WA senders first, then any 6-digit code in recent SMS
            lines = [l for l in out.stdout.splitlines()
                     if re.search(r"whatsapp|facebook|meta|auth", l, re.I)]
            m = re.search(r"\b(\d{3})[- ]?(\d{3})\b", " ".join(lines or out.stdout.splitlines()))
            if m:
                return m.group(1) + m.group(2)
        except Exception:  # noqa: BLE001
            continue
    return None


def checkpoint_clicks(rounds: int = 4) -> list[str]:
    """Click through post-login checkpoint buttons; returns click log."""
    clicks = []
    for _ in range(rounds):
        r = sidecar("/debug/eval", {"script": _CHECKPOINT_JS}, timeout=60)
        result = r.get("result") or r.get("value") or ""
        clicks.append(str(result)[:60])
        if "clicked" not in str(result):
            break
        time.sleep(3)
    return clicks


# Meta's notification-based 2FA ("Check your notifications on another
# device / Waiting for approval") — NOT a code. The sidecar page polls
# itself: if the user taps "This was me" on their phone/PC the session
# completes without any code. Detect that state so we can alert + wait.
_APPROVAL_WAIT_JS = """
(() => {
  const t = document.body.innerText || '';
  if (/waiting for approval|check your notifications on another device/i.test(t))
    return 'approval-waiting';
  return 'not-approval-wait';
})()
"""


# Poll the 2FA page WITHOUT navigating — /session/validate does
# page.goto(facebook.com) which would kill the pending approval flow.
_APPROVAL_POLL_JS = """
JSON.stringify({
  url: location.href,
  waiting: /waiting for approval|check your notifications on another device/i
      .test(document.body.innerText || ''),
})
"""


# "Trust this device and skip this step from now on" — ticking it before
# the user approves means ONE tap heals every future login too.
_TRUST_DEVICE_JS = """
(() => {
  const vis = e => { const r = e.getBoundingClientRect();
                     return r.width > 0 && r.height > 0; };
  const els = [...document.querySelectorAll(
      '[role=checkbox],input[type=checkbox],[role=button],label,div,span')];
  const cand = els.filter(vis).filter(e =>
      /trust this device/i.test(e.innerText || e.getAttribute('aria-label') || '')
      && (e.innerText || '').length < 120);
  if (!cand.length) return 'no-trust-option';
  // prefer the checkbox itself, else the shortest matching text node
  // (clicking the label text toggles the checkbox via label forwarding)
  const box = cand.find(e => e.getAttribute('role') === 'checkbox'
      || e.type === 'checkbox');
  const target = box || cand.reduce((a, b) =>
      (a.innerText || '').length <= (b.innerText || '').length ? a : b);
  const checked = target.getAttribute('aria-checked') === 'true'
      || target.checked === true;
  if (checked) return 'already-trusted';
  target.click();
  return 'trust-ticked';
})()
"""


_AUTH_PAGE_RE = re.compile(
    r"two_step_verification|two_factor|checkpoint|/login|/approvals"
    r"|index\.php\?next=", re.I)


def approval_wait(state: dict, poll_s: int = 600, force: bool = False) -> bool:
    """Alert once, then watch for the user to approve on their device.

    Never calls validate() inside the loop — it navigates away and
    aborts Meta's pending login. Polls location.href via /debug/eval;
    the flow is over once the URL leaves the auth pages.

    force=True skips the "waiting for approval" text gate — this account
    presents a code-entry 2FA page even though Meta ALSO sends an
    approve_from_another_device push; the phone-side approver
    (phone_fb_approve.py) completes the login server-side and the page
    redirects on its own. Without force the wait bails instantly on the
    code-entry variant (observed 2026-11-13, 3 failed heal cycles).
    """
    if not force:
        r = sidecar("/debug/eval", {"script": _APPROVAL_WAIT_JS}, timeout=60)
        if "approval-waiting" not in str(r.get("result") or ""):
            return False
    last_alert = float(state.get("last_approval_alert") or 0)
    if time.time() - last_alert > 7200:
        tg_alert(
            "P2 ig-fb-session-heal: FB login is WAITING for approval — "
            "tap 'This was me' on the Facebook notification (phone/PC) "
            "to finish the sidecar login automatically"
        )
        state["last_approval_alert"] = time.time()
        save_state(state)
    log("2FA approval wait — polling for phone-side approve (max 10m)")
    tr = sidecar("/debug/eval", {"script": _TRUST_DEVICE_JS}, timeout=60)
    log(f"trust-device -> {str(tr.get('result') or tr)[:80]}")
    deadline = time.time() + poll_s
    while time.time() < deadline:
        time.sleep(20)
        r = sidecar("/debug/eval", {"script": _APPROVAL_POLL_JS}, timeout=60)
        try:
            poll = json.loads(str(r.get("result") or "{}"))
        except Exception:  # noqa: BLE001
            poll = {}
        if not poll:
            # transient eval failure (mid-navigation, docker hiccup) —
            # keep waiting rather than abandoning a live approval flow
            continue
        url = str(poll.get("url") or "")
        if force:
            if not _AUTH_PAGE_RE.search(url):
                log(f"approval flow ended -> {url[:80]}")
                # GET /session persists storageState on success — validate() doesn't
                s = sidecar("/session", timeout=120)
                return bool(s.get("logged_in"))
            continue
        if "two_step_verification" not in url and "two_factor" not in url:
            log(f"approval flow ended -> {url[:80]}")
            # GET /session persists storageState on success — validate() doesn't
            s = sidecar("/session", timeout=120)
            return bool(s.get("logged_in"))
        if not poll.get("waiting") and "two_step_verification" in url:
            # user switched to a code-entry variant — bail to caller
            return False
    return False


def sidecar_uptime_s() -> float:
    """Seconds since the sidecar container (re)started; inf on error."""
    try:
        from datetime import datetime, timezone
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.StartedAt}}",
             SIDECAR_CONTAINER],
            capture_output=True, text=True, timeout=15).stdout.strip()
        started = datetime.fromisoformat(out.replace("Z", "+00:00"))
        return time.time() - started.timestamp()
    except Exception:  # noqa: BLE001
        return float("inf")


def tg_alert(text: str) -> None:
    try:
        subprocess.run(
            [sys.executable, str(TG_ALERT), "p2", text],
            capture_output=True, timeout=30,
        )
    except Exception:  # noqa: BLE001
        pass


def validate() -> dict:
    return sidecar("/session/validate", timeout=120)


def mobile_login(env: dict[str, str], state: dict,
                 wait_s: int = 600) -> str | None:
    """Mobile-web login lane (m.facebook.com via the sidecar's second
    Playwright context). Preferred over the desktop /login form: smaller
    bot signature, and the sidecar auto-walks passkey -> "Try another
    way" -> "Notification on another device" -> waiting screen, which
    emits the same approve-from-another-device push phone_fb_approve.py
    handles. Polls /login-mobile/poll until the phone approval lands.

    Returns "ok" | "failed:<reason>" | None (lane unavailable — caller
    should fall back to desktop /login)."""
    username = env.get("FACEBOOK_USERNAME", "")
    password = env.get("FACEBOOK_PASSWORD", "")
    if not username or not password:
        return None
    try:
        r = sidecar("/login-mobile",
                    {"username": username, "password": password},
                    timeout=300)
    except Exception as exc:  # noqa: BLE001
        log(f"mobile login error: {exc}")
        return None
    log(f"mobile login -> {json.dumps(r)[:300]}")
    if r.get("logged_in"):
        return "ok" if validate().get("logged_in") else "failed:not-validated"
    if not r.get("two_factor_required"):
        return f"failed:{r.get('message', 'unknown')[:80]}"
    # 2FA: the sidecar's own advance walk picks the notification method;
    # poll until the phone approval completes the login server-side.
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(20)
        try:
            p = sidecar("/login-mobile/poll", timeout=120)
        except Exception:  # noqa: BLE001
            continue
        stage = p.get("stage")
        log(f"mobile poll -> stage={stage} pending={p.get('pending')}")
        if stage == "ok":
            return "ok" if validate().get("logged_in") else "failed:not-validated"
        if stage == "failed":
            return f"failed:{p.get('detail', 'mobile-2fa')[:80]}"
    return "failed:mobile-approval-timeout"


def picker_drive(env: dict[str, str]) -> str:
    """Deep 2FA lane: the sidecar /login endpoint reports "no code input
    found" while Meta's method picker ("Notification on another device")
    is up — no input exists until a method is chosen. sidecar_fb_login.py
    drives the picker labels directly: Try another way -> Authentication
    app -> TOTP -> Continue, then Backup-code fallback. Fully unattended
    when META_TOTP_SECRET/META_BACKUP_CODES are in .env."""
    drv = REPO / ".cursor/skills/meta-oauth-ops/scripts/sidecar_fb_login.py"
    if not drv.exists():
        drv = REPO / ".devin/skills/meta-oauth-ops/scripts/sidecar_fb_login.py"
    if not drv.exists():
        return "no-driver"
    backups = env.get("META_BACKUP_CODES", "")
    denv = dict(os.environ)
    denv["FACEBOOK_SIDECAR"] = SIDECAR_URL
    denv["FB_LOGIN_EMAIL"] = env.get("FACEBOOK_USERNAME", "")
    denv["FB_LOGIN_PASSWORD"] = env.get("FACEBOOK_PASSWORD", "")
    denv["META_TOTP_SECRET"] = env.get("META_TOTP_SECRET", "")
    denv["FB_BACKUP_CODE"] = (
        re.split(r"[,\s]+", backups.strip())[0] if backups.strip() else "")
    try:
        r = subprocess.run([sys.executable, str(drv)], env=denv,
                           capture_output=True, text=True, timeout=480)
        tail = (r.stdout or "").strip().splitlines()
        log(f"picker-drive rc={r.returncode} :: {tail[-1][:160] if tail else 'no-output'}")
        if r.returncode == 0:
            time.sleep(5)
            return "ok" if validate().get("logged_in") else "claimed-ok"
        return f"picker-failed:{r.returncode}"
    except Exception as exc:
        return f"picker-error:{str(exc)[:120]}"


def attempt_login(env: dict[str, str], state: dict) -> str:
    """One full login attempt. Returns ok|2fa-failed|login-failed|throttled."""
    username = env.get("FACEBOOK_USERNAME", "")
    password = env.get("FACEBOOK_PASSWORD", "")

    # fast path: profile-picker "Continue as <name>" re-login (no creds,
    # no checkpoint risk — doesn't count against the attempt throttle)
    sidecar("/debug/navigate", {"url": "https://www.facebook.com/"}, timeout=90)
    time.sleep(5)
    nm = sidecar("/debug/eval", {"script": _PICKER_NAME_JS}, timeout=60)
    name = str(nm.get("result") or "").strip().strip('"')
    log(f"profile picker name -> {name!r}")
    if name:
        for target in (name, "Continue"):
            sidecar("/debug/click", {"text": target}, timeout=60)
            log(f"picker click -> {target!r}")
            time.sleep(10)
            v = validate()
            if v.get("logged_in"):
                return "ok"

    if not username or not password:
        return "no-creds"

    state["last_login_attempt"] = time.time()
    save_state(state)

    # Preferred lane: mobile-web login (m.facebook.com real-DOM flow in
    # the sidecar's second context). Smaller bot signature than the
    # desktop form and its 2FA path emits the same phone push the
    # approver already handles. Desktop /login remains the fallback.
    mres = mobile_login(env, state)
    if mres == "ok":
        return "ok"
    log(f"mobile lane -> {mres}")
    if mres and "credentials-or-throttle" in mres:
        # Mobile-lane rejection does NOT prove the desktop lane is
        # throttled too — 2026-12-01 incident: mobile kept returning
        # credentials-or-throttle for hours while the desktop /login
        # form still reached the afad number-match gate. Fall through
        # and let the desktop lane make its own determination.
        log("mobile lane throttled — still trying desktop /login")

    r = sidecar("/login", {"username": username, "password": password}, timeout=180)
    log(f"login attempt -> {json.dumps(r)[:300]}")

    # Stale-credential class (Meta password change): the form rejects the
    # stored password outright — no token lane can help. Drive the
    # forgot-password chain (identify -> gmail/SMS code -> same password
    # re-set keeps every lane in sync) then let the next cycle retry.
    pt = sidecar("/debug/page-text", timeout=30)
    if "password is incorrect" in str(pt.get("text", "")).lower():
        drv = REPO / ".devin/skills/credential-reset-ops/scripts/fb_pw_reset.py"
        log("stored password rejected — driving forgot-password lane")
        try:
            rs = subprocess.run(
                [sys.executable, str(drv), password],
                env=dict(os.environ, FB_RESET_IDENT=username),
                capture_output=True, text=True, timeout=420)
            tail = (rs.stdout or "").strip().splitlines()
            log(f"pw-reset rc={rs.returncode} :: "
                f"{tail[-1][:160] if tail else 'no-output'}")
            return "pw-reset-run"
        except Exception as exc:
            log(f"pw-reset error: {str(exc)[:120]}")

    was_2fa = False
    if r.get("two_factor_required"):
        was_2fa = True
        # Authenticator-app TOTP first (unattended); SMS/email fallback.
        code = totp_code(env)
        src = "totp"
        if not code:
            code = fb_code()
            src = "sms/email"
        if code:
            log(f"2FA code retrieved ({src}) — retrying login")
            r = sidecar(
                "/login",
                {"username": username, "password": password,
                 "verification_code": code},
                timeout=180,
            )
            log(f"login retry w/ 2FA -> {json.dumps(r)[:300]}")
            if r.get("two_factor_required") and not r.get("logged_in"):
                # /login can't see the code input while the method
                # picker is up — drive the picker itself (auth-app
                # TOTP -> backup code -> device-approval wait).
                pd = picker_drive(env)
                log(f"picker-drive -> {pd}")
                if pd == "ok":
                    return "ok"
        else:
            log("2FA required but no SMS code retrieved from phone")
            # force=True: this account's 2FA page is code-entry shaped but
            # Meta still pushes approve_from_another_device — the phone
            # approver completes it server-side; wait the full window.
            if approval_wait(state, force=True):
                return "ok"
            # Phone-side approval may have completed server-side while the
            # pending page was lost (sidecar restart, navigation). Meta
            # treats an EMPTY verification_code + approved machine as a
            # successful login (facebook-chat-api #548 / mautrix-facebook
            # check_approved_machine -> login_approved). One bounded retry.
            log("approval wait ended unlogged — retrying /login with "
                "empty verification_code (approved-machine path)")
            r = sidecar(
                "/login",
                {"username": username, "password": password,
                 "verification_code": ""},
                timeout=180,
            )
            log(f"login retry post-approval -> {json.dumps(r)[:300]}")
            if r.get("logged_in"):
                return "ok"

    clicks = checkpoint_clicks()
    log(f"checkpoint clicks: {clicks}")

    v = validate()
    if v.get("logged_in"):
        return "ok"

    # approval-from-another-device lane: the bridge holds a live Meta
    # session — let it click the "was this you" prompt, then re-check.
    appr = bridge_approve()
    if appr.startswith("clicked"):
        time.sleep(10)
        v = validate()
        if v.get("logged_in"):
            return "ok"
    return "2fa-failed" if was_2fa else "login-failed"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="single probe+heal cycle")
    ap.add_argument("--min-interval", type=int, default=DEFAULT_MIN_INTERVAL,
                    help="seconds between login attempts (probe always runs)")
    args = ap.parse_args()

    env = load_env()
    state = load_state()

    while True:
        v = validate()
        if v.get("error"):
            log(f"sidecar unreachable: {v['error']}")
            if args.once:
                return 2
            time.sleep(300)
            continue

        if v.get("logged_in"):
            if state.get("alerted"):
                tg_alert("P2 ig-fb-session-heal: facebook sidecar session restored")
                state["alerted"] = False
                save_state(state)
            log("session ok")
            if args.once:
                return 0
            time.sleep(600)
            continue

        # logged out — throttle actual login attempts. Each attempt that
        # reaches Meta's approval-2FA pushes a notification to the user's
        # devices, so back off exponentially (x2 per 3 consecutive
        # failures, cap 4h) instead of pinging every 30min forever.
        fails = int(state.get("failures") or 0)
        interval = min(args.min_interval * (2 ** min(fails // 3, 3)), 14400)
        last = float(state.get("last_login_attempt") or 0)
        if time.time() - last < interval:
            log(f"session down; next login attempt in "
                f"{int(interval - (time.time() - last))}s")
            if args.once:
                return 3
            time.sleep(300)
            continue

        up = sidecar_uptime_s()
        if up < CHURN_GUARD_S:
            log(f"sidecar up {int(up)}s (<{CHURN_GUARD_S}s churn guard) — "
                "deferring login attempt")
            if args.once:
                return 3
            time.sleep(300)
            continue

        result = attempt_login(env, state)
        log(f"heal result: {result}")
        if result != "ok":
            state["failures"] = int(state.get("failures") or 0) + 1
            if not state.get("alerted") and state["failures"] >= 2:
                tg_alert(
                    "P2 ig-fb-session-heal: facebook sidecar session down, "
                    f"auto-login failing ({result}) — manual FB re-login may be needed"
                )
                state["alerted"] = True
            save_state(state)
            if args.once:
                return 4 if result == "ok" else 3
        else:
            state["failures"] = 0
            save_state(state)
            if args.once:
                return 0
        time.sleep(300)


if __name__ == "__main__":
    sys.exit(main())
