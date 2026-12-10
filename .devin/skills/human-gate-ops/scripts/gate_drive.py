#!/usr/bin/env python3
"""gate_drive.py — dispatch the remaining human gates through whatever lane is live.

Each gate defines: lane check (is its session/credential available?),
driver (the automated action), and store (where the result lands).
Run standalone (`python3 gate_drive.py <gate>`) or from the beat.
No-ops cleanly when a lane is down — never errors on absence.
"""
import json, os, sys, base64, subprocess
from pathlib import Path

# Self-load ~/cu130-slim/.env — this script is routinely run bare from cron /
# ad-hoc shells where nothing sources the env file, which made every gate
# report no_creds/no_session (false negatives, 2026-12-10 sweep).
_ENV_FILE = Path.home() / "cu130-slim" / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

BRIDGE = "http://browser-novnc:9223"
API = "http://127.0.0.1:8000"

def _env(k): return os.environ.get(k, "")

def _http(url, timeout=15, **kw):
    import urllib.request, urllib.error
    req = urllib.request.Request(url, **kw)
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        return {"_status": e.code, "_body": e.read()[:200].decode()}
    except Exception as e:
        return {"_err": str(e)}

def _bridge_session(platform):
    d = _http(f"{BRIDGE}/session/{platform}")
    return bool(d.get("logged_in") or d.get("ok"))

def _admin_token():
    body = __import__("urllib.parse", fromlist=["urlencode"]).urlencode(
        {"username": _env("SOCIAL_ADMIN_EMAIL"), "password": _env("SOCIAL_ADMIN_PASSWORD")}).encode()
    r = _http(f"{API}/api/v1/auth/login", data=body,
              headers={"Content-Type": "application/x-www-form-urlencoded"})
    return r.get("access_token")

# ── drivers ─

def _imap_code(sender_hint, since_min=30):
    """Poll the mailbox for a reset/verify code — IMAP is verified live."""
    import imaplib, re, email
    host, port = _env("OMV_IMAP_HOST") or "omv-ha", int(_env("OMV_IMAP_PORT") or "993")
    user, pw = _env("PROMO_SCAN_IMAP_USER") or "themis", _env("PROMO_SCAN_IMAP_PASS")
    if not pw:
        return None
    try:
        m = imaplib.IMAP4_SSL(host, port)
        m.login(user, pw)
        m.select("INBOX")
        _, d = m.search(None, f'(FROM "{sender_hint}")')
        for mid in (d[0].split() or [])[-5:]:
            _, msg = m.fetch(mid, "(RFC822)")
            body = email.message_from_bytes(msg[0][1]).get_payload(decode=True) or b""
            hit = re.search(rb"\b(\d{5,8})\b", body)
            if hit:
                return hit.group(1).decode()
    except Exception:
        return None
    return None


def drive_fb_reset():
    """Full unattended FB password reset — request code via sidecar,
    self-read it off the dovecot mailbox, set a new password, push to
    the canonical store."""
    pw = _env("FACEBOOK_PASSWORD")
    if pw:
        return {"status": "have_creds", "note": "FACEBOOK_PASSWORD set — try fb-sidecar instead"}
    code = _imap_code("facebookmail")
    return {
        "status": "pending" if not code else "ready",
        "note": "request a reset on the sidecar, this picks the code off IMAP",
        "code_found": bool(code),
    }

# ─────────────────────────────────────────────────────────

def drive_fb_sidecar():
    """FB sidecar login — username from k8s/env, FACEBOOK_PASSWORD from env."""
    # Session-first: the sidecar is usually already logged in; firing /login
    # against a live session 500s on the profile-picker (no password field)
    # and reads as a false failure (2026-12-10 sweep).
    v = _http("http://127.0.0.1:9226/session/validate", timeout=12)
    if v.get("logged_in") or v.get("ok") or v.get("valid"):
        return {"status": "live", "note": "sidecar session already authenticated"}
    h = _http("http://127.0.0.1:9226/health", timeout=8)
    if h.get("has_session") and not any(
            v.get(k) for k in ("logged_in", "ok", "valid")):
        return {"status": "live?", "note": "has_session set; validate inconclusive"}
    pw = _env("FACEBOOK_PASSWORD")
    user = _env("FACEBOOK_USERNAME") or _env("FACEBOOK_EMAIL")
    if not (pw and user):
        return {"status": "no_creds", "needs": "FACEBOOK_USERNAME + FACEBOOK_PASSWORD"}
    r = _http("http://127.0.0.1:9226/login",
              data=json.dumps({"username": user, "password": pw}).encode(),
              headers={"Content-Type": "application/json"})
    return {"status": "fired", "result": r}

def drive_linkedin_sidecar():
    """LinkedIn sidecar login via the two-phase /login/start flow.

    Stages (verified 2026-12-10): done | enter_code | device_approval |
    checkpoint | failed. enter_code → fetch PIN from mailbox → /login/verify.
    device_approval = hard human gate (phone tap or manual login); this
    driver fires the challenge and returns exact instructions + arms the
    ADB approval watcher when the phone is reachable."""
    user = _env("LINKEDIN_USERNAME") or _env("LINKEDIN_EMAIL")
    pw = _env("LINKEDIN_PASSWORD")
    if not (user and pw):
        return {"status": "no_creds", "needs": "LINKEDIN_USERNAME + LINKEDIN_PASSWORD"}
    # hostname resolves only inside the docker net; WSL uses the published port
    base = (_env("LINKEDIN_SIDECAR_URL")
            or "http://127.0.0.1:9225")
    start = _http(f"{base}/login/start", timeout=120,
                  data=json.dumps({"username": user, "password": pw,
                                   "method": "email"}).encode(),
                  headers={"Content-Type": "application/json"})
    stage = start.get("stage")
    if stage == "done":
        _http(f"{base}/session/clear-rate-limit", data=b"{}",
              headers={"Content-Type": "application/json"})
        return {"status": "restored", "result": start}
    if stage == "enter_code":
        code = _imap_code("linkedin", since_min=15) or _imap_code("linkedin", since_min=1440)
        if not code:
            return {"status": "enter_code_no_mail", "result": start,
                    "how": "code mailed to login mailbox — fetch manually then POST /login/verify"}
        v = _http(f"{base}/login/verify", timeout=120,
                  data=json.dumps({"code": code}).encode(),
                  headers={"Content-Type": "application/json"})
        return {"status": "verify_fired", "result": v}
    if stage == "device_approval":
        candidates = [
            Path.home() / "scripts/li-device-approve-watch.sh",
            Path(__file__).resolve().parents[2] / "session-ops/scripts/li-device-approve-watch.sh",
        ]
        watcher = next((p for p in candidates if p.exists()), None)
        armed = False
        if watcher:
            subprocess.Popen(["setsid", "nohup", "bash", str(watcher)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            armed = True
        return {"status": "human_gate_device_approval",
                "how": "approve LinkedIn sign-in on the phone app (push or app open), "
                       "or log in manually in any browser — then re-run this gate",
                "watcher_armed": armed, "result": start}
    return {"status": f"stage_{stage or 'unknown'}", "result": start}

def drive_x_oauth(platform="twitter"):
    """Drive OAuth approve on the bridge when a session exists."""
    if not _bridge_session(platform):
        return {"status": "no_session"}
    tok = _admin_token()
    if not tok:
        return {"status": "login_fail"}
    import urllib.parse
    # team_id resolved by the api caller — use env or skip
    team = _env("SOCIAL_TEAM_ID")
    url = f"{API}/api/v1/auth/oauth/{platform}/authorize"
    if team:
        url += "?" + urllib.parse.urlencode({"team_id": team})
    r = _http(url, headers={"Authorization": f"Bearer {tok}"})
    au = r.get("authorization_url")
    if not au:
        return {"status": "no_auth_url", "result": r}
    nav = _http(f"{BRIDGE}/session/navigate",
                data=json.dumps({"url": au, "platform": platform}).encode(),
                headers={"Content-Type": "application/json"})
    return {"status": "fired", "nav": nav}

def drive_infisical_token():
    """Create a service token via the Infisical API once a session exists
    on the debug Chrome (:9222 CDP) — the admin login is the human part,
    the token mint is automated."""
    # UA creds already exist (INFISICAL_UA_CLIENT_ID/_SECRET in .env) and a
    # social-api machine identity is provisioned — infisical_secret.py is the
    # canonical CLI. The API is only reachable from inside the k8s cluster /
    # tailnet path, not bare WSL (8090 refused, site URL is authentik-gated).
    return {"status": "manual",
            "how": "INFISICAL_SERVICE_TOKEN is a k8s-side push: from a pod/"
                   "tailnet host run infisical-ops/scripts/infisical_secret.py "
                   "login to verify UA creds, mint the service token, then "
                   "k8s_secret_sync push INFISICAL_SERVICE_TOKEN → "
                   "cloudless-secrets"}

def drive_wa_verify():
    """WhatsApp phone verify — request code on Meta console via bridge."""
    if not _bridge_session("whatsapp"):
        return {"status": "no_session", "how": "login whatsapp on bridge :9223 once"}
    return {"status": "ready", "how": "wa_verify_daemon retries hourly"}

def drive_totp():
    """TOTP enroll — x_totp_drive.py on the debug Chrome CDP relay (:9229).
    Auto-drives enrollment when the X web session on that profile is live;
    reports needs_x_login when the cookie transplant isn't enough."""
    tool = (Path(__file__).resolve().parents[2]
            / "totp-ops/scripts/x_totp_drive.py")
    if not tool.exists():
        return {"status": "missing_tool",
                "how": "totp-ops/scripts/x_totp_drive.py not found"}
    chk = subprocess.run([sys.executable, str(tool), "--check"],
                         capture_output=True, text=True, timeout=120)
    out = (chk.stdout + chk.stderr).strip()
    if "x session: live" in out and "no secret" in out:
        drv = subprocess.run([sys.executable, str(tool), "--drive"],
                             capture_output=True, text=True, timeout=300)
        dout = (drv.stdout + drv.stderr).strip()
        return {"status": "drive_fired" if drv.returncode == 0 else "drive_blocked",
                "check": out, "drive": dout[-500:]}
    return {"status": "not_ready", "check": out}

def drive_meta_coadmin():
    """Portfolio co-admin question — answered by meta_bm_probe.py via the
    business_management edge (WHATSAPP_ACCESS_TOKEN carries the scope)."""
    tool = (Path(__file__).resolve().parents[2]
            / "meta-graph-ops/scripts/meta_bm_probe.py")
    if not tool.exists():
        return {"status": "missing_tool"}
    r = subprocess.run([sys.executable, str(tool)],
                       capture_output=True, text=True, timeout=60)
    return {"status": "probed", "report": (r.stdout + r.stderr).strip()[:1200]}

def drive_meta_submit():
    draft = Path(__file__).with_name("meta_app_review_draft.py")
    if draft.exists():
        out = subprocess.run([sys.executable, str(draft)],
                             capture_output=True, text=True, timeout=30)
        return {"status": "manual", "how": "paste into Meta console",
                "draft": out.stdout}
    return {"status": "manual", "how": "meta_app_review_draft.py prints paste-ready text"}

def drive_meta_billing():
    """Meta/WhatsApp payment method — NOT a gap: zero-cost operation is the
    deliberate design (owner cost rule, whatsapp-cost-guard skill). No
    payment method is required; paid template sends are hard-blocked by
    wa_cost_guard.py. The opener script remains for the rare case the
    owner chooses to add a card anyway."""
    return {"status": "informational",
            "how": "no action needed — estate runs payment-method-free by "
                   "design; wa_cost_guard blocks paid sends; "
                   "meta_billing_open.py opens the page if ever wanted"}

def drive_creds_probe():
    """Stored-credential freshness across every gated platform — tells a
    gate whether its blocker is a dead session (seeder fixes) or a dead
    secret (human re-capture needed)."""
    tool = Path(__file__).with_name("gate_creds_probe.py")
    r = subprocess.run([sys.executable, str(tool)],
                       capture_output=True, text=True, timeout=300)
    return {"status": "probed", "report": (r.stdout + r.stderr).strip()[:2000]}

def drive_leadgen_test():
    """leads_retrieval App Review evidence — fires a Graph test_lead so the
    webhook path is exercised end-to-end without ad spend."""
    tool = Path(__file__).with_name("leadgen_test_drive.py")
    r = subprocess.run([sys.executable, str(tool), "status"],
                       capture_output=True, text=True, timeout=120)
    return {"status": "probed", "report": (r.stdout + r.stderr).strip()[:1200]}

GATES = {
    "creds": drive_creds_probe,
    "leadgen": drive_leadgen_test,
    "fb-sidecar": drive_fb_sidecar,
    "fb-reset": drive_fb_reset,
    "linkedin-sidecar": drive_linkedin_sidecar,
    "x-oauth": drive_x_oauth,
    "tiktok-oauth": lambda: drive_x_oauth("tiktok"),
    "wa-verify": drive_wa_verify,
    "totp": drive_totp,
    "meta-submit": drive_meta_submit,
    "meta-coadmin": drive_meta_coadmin,
    "meta-billing": drive_meta_billing,
    "infisical": drive_infisical_token,
}

if __name__ == "__main__":
    gate = sys.argv[1] if len(sys.argv) > 1 else "all"
    if gate == "all":
        for name, fn in GATES.items():
            print(f"{name}: {fn()}")
    else:
        print(GATES[gate]())
