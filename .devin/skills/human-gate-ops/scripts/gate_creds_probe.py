#!/usr/bin/env python3
"""gate_creds_probe.py — is the STORED credential itself still alive?

Every human gate depends on one of two things: a live session surface
(bridge :9223, debug Chrome :9229) or a stored secret (cookie jar, token).
The session-side tools (x_totp_drive, li_session_heal, bridge_sessions)
already probe surfaces. This probes the SECRETS — so a gate reports
"dead credential (re-capture needed)" vs "dead session (seeder will fix)".

  gate_creds_probe.py            # probe all
  gate_creds_probe.py x          # one platform: x|linkedin|tiktok|whatsapp|meta

Secret reads go through SecretStore inside social-api (async). API probes:
  x        -> api.twitter.com/1.1/account/verify_credentials.json with the
              public web bearer + auth_token/ct0 cookies + x-csrf-token
              (double-submit pattern; research: twitter-api-client #102)
  linkedin -> voyager /me with li_at cookie + csrf-token (JSESSIONID)
  whatsapp/meta -> Graph debug_token on the stored access token
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ENV_FILE = Path.home() / "cu130-slim" / ".env"
if ENV_FILE.exists():
    for _l in ENV_FILE.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _, _v = _l.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

X_BEARER = ("AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
            "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")


def _secret(key):
    """Read a secret-store key inside social-api (SecretStore.get is async)."""
    code = (
        "import asyncio, base64\n"
        "from app.services.secret_store import SecretStore\n"
        "async def m():\n"
        f"    v = await SecretStore().get('{key}')\n"
        "    print('SECRET::' + base64.b64encode((v or '').encode()).decode())\n"
        "asyncio.run(m())"
    )
    try:
        r = subprocess.run(
            ["docker", "exec", "social-api", "python3", "-c", code],
            capture_output=True, text=True, timeout=60)
        for l in r.stdout.splitlines():
            if l.startswith("SECRET::"):
                import base64
                v = base64.b64decode(l[8:].strip()).decode()
                return v or None
        return None
    except Exception:
        return None


def _req(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()[:2000].decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:500].decode(errors="replace")
    except Exception as e:
        return -1, str(e)


def probe_x():
    jar_raw = _secret("X_WEB_COOKIES_JSON")
    auth, ct0 = _secret("X_AUTH_TOKEN"), _secret("X_CT0")
    jar = {}
    if jar_raw:
        try:
            jar = json.loads(jar_raw)
        except Exception:
            pass
    auth = auth or jar.get("auth_token")
    ct0 = ct0 or jar.get("ct0")
    if not auth or not ct0:
        return {"status": "missing", "how": "no auth_token/ct0 in store"}
    cookie = "; ".join(f"{k}={v}" for k, v in
                       {**jar, "auth_token": auth, "ct0": ct0}.items())
    # v1.1 verify_credentials AND badge_count are both retired/inconclusive
    # upstream — the authoritative probe is the production consumer itself:
    # tweety loading the same cookie jar the publish path uses.
    probe = ("import asyncio\n"
             "async def m():\n"
             "    from app.services.x_web import _default_tweety_client\n"
             "    app = await _default_tweety_client()\n"
             "    u = await app.get_user_info('TBaltzakis')\n"
             "    print('PROBE::' + str(getattr(u, 'username', 'FAIL')))\n"
             "try:\n    asyncio.run(m())\n"
             "except Exception as e:\n    print('PROBE::ERR ' + str(e)[:120])\n")
    r = subprocess.run(["docker", "exec", "social-api", "python3", "-c", probe],
                       capture_output=True, text=True, timeout=120)
    for line in (r.stdout or "").splitlines():
        if line.startswith("PROBE::"):
            v = line[7:]
            if v.startswith("ERR"):
                return {"status": "dead", "err": v[4:],
                        "how": "re-capture via x_session_login.py on bridge "
                               ":9223, then x_session_sync.py"}
            return {"status": "live", "as": f"@{v} lookup ok"}
    return {"status": "unknown", "err": (r.stderr or "no output")[:200]}


def probe_linkedin():
    raw = _secret("LINKEDIN_COOKIE")
    if not raw:
        return {"status": "missing"}
    # LINKEDIN_COOKIE is often a bare li_at value (AQED...); may also be a
    # cookie header string or JSON jar.
    li_at = raw if "=" not in raw else None
    if not li_at:
        try:
            j = json.loads(raw)
            if isinstance(j, list):
                li_at = next(c["value"] for c in j
                             if c.get("name") == "li_at")
            elif isinstance(j, dict):
                li_at = j.get("li_at")
        except Exception:
            pass
    if not li_at:
        for p in raw.split(";"):
            k, _, v = p.strip().partition("=")
            if k == "li_at":
                li_at = v
    if not li_at:
        return {"status": "missing", "how": "no li_at in LINKEDIN_COOKIE"}
    # li_at alone gates /feed/: logged-out gets bounced to authwall/login.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request("https://www.linkedin.com/feed/",
                                 headers={"cookie": f"li_at={li_at}"})
    try:
        with opener.open(req, timeout=15) as r:
            return {"status": "live", "http": r.status}
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
        if e.code in (301, 302, 303, 307, 308):
            dead = any(x in loc for x in ("login", "authwall", "checkpoint"))
            return {"status": "dead" if dead else "live", "http": e.code,
                    "redirect": loc[:120],
                    "how": "re-capture li_at from a logged-in tab" if dead else ""}
        return {"status": "dead", "http": e.code}
    except Exception as e:
        return {"status": "unknown", "err": str(e)}


def _graph_debug(token_key, label):
    app_token = _secret("WHATSAPP_ACCESS_TOKEN") or \
        os.environ.get("WHATSAPP_ACCESS_TOKEN")
    token = _secret(token_key) or os.environ.get(token_key)
    if not token:
        return {"status": "missing"}
    # introspect with any working app token (fallback: self-introspection)
    probe = app_token or token
    st, body = _req(
        "https://graph.facebook.com/v21.0/debug_token"
        f"?input_token={token}&access_token={probe}")
    try:
        d = json.loads(body).get("data", {})
        return {"status": "live" if d.get("is_valid") else "dead",
                "expires_at": d.get("expires_at"), "label": label,
                "http": st}
    except Exception:
        return {"status": "unknown", "http": st, "body": body[:200]}


def probe_whatsapp():
    return _graph_debug("WHATSAPP_ACCESS_TOKEN", "whatsapp")


def _row_token(platform, match=None):
    """Decrypt the platform's social_accounts row token(s) inside social-api.
    Flat secret keys (TIKTOK_ACCESS_TOKEN, FB_PAGE_ACCESS_TOKEN) go stale —
    the ROW is what publishes actually use. Returns {label: token}."""
    code = (
        "import asyncio, base64\n"
        "from sqlalchemy import select\n"
        "from app.db.session import async_session_maker\n"
        "from app.models.social_account import SocialAccount\n"
        "from app.core.security import decrypt_token\n"
        "async def m():\n"
        "    async with async_session_maker() as s:\n"
        f"        rows = (await s.execute(select(SocialAccount).where(\n"
        f"            SocialAccount.platform=='{platform}'))).scalars().all()\n"
        "        for r in rows:\n"
        "            if r.access_token_enc:\n"
        "                try:\n"
        "                    t = decrypt_token(r.access_token_enc)\n"
        "                    who = (r.username or r.display_name or str(r.id))\n"
        "                    print('TOK::' + base64.b64encode(t.encode()).decode()\n"
        "                          + '::' + who)\n"
        "                except Exception: pass\n"
        "asyncio.run(m())"
    )
    out = {}
    r = subprocess.run(["docker", "exec", "social-api", "python3", "-c", code],
                       capture_output=True, text=True, timeout=60)
    for l in r.stdout.splitlines():
        if l.startswith("TOK::"):
            tok, _, who = l[5:].partition("::")
            try:
                out[who] = base64.b64decode(tok).decode()
            except Exception:
                pass
    return out


def probe_tiktok():
    # Row token is authoritative — flat TIKTOK_ACCESS_TOKEN key is stale.
    rows = _row_token("tiktok")
    if not rows:
        return {"status": "missing", "how": "no tiktok social_accounts row"}
    results = {}
    for who, tok in rows.items():
        st, body = _req(
            "https://open.tiktokapis.com/v2/user/info/?fields=open_id",
            {"Authorization": f"Bearer {tok}"})
        code = json.loads(body).get("error", {}).get("code") \
            if body.startswith("{") else None
        results[who] = {"status": "live" if code == "ok" else "dead",
                        "http": st, "err": code}
    return {"status": "live" if any(v["status"] == "live"
                                    for v in results.values()) else "dead",
            "rows": results}


def probe_meta():
    """Meta lane health = the facebook row token(s), not the legacy flat key."""
    rows = _row_token("facebook")
    if not rows:
        return {"status": "missing", "how": "no facebook social_accounts row"}
    probe_token = _secret("WHATSAPP_ACCESS_TOKEN")
    results = {}
    for who, tok in rows.items():
        st, body = _req(
            "https://graph.facebook.com/v21.0/debug_token"
            f"?input_token={tok}&access_token={probe_token or tok}")
        d = json.loads(body).get("data", {}) if body.startswith("{") else {}
        results[who] = {"status": "live" if d.get("is_valid") else "dead",
                        "expires_at": d.get("expires_at"), "http": st}
    return {"status": "live" if any(v["status"] == "live"
                                    for v in results.values()) else "dead",
            "rows": results}


PROBES = {"x": probe_x, "linkedin": probe_linkedin, "tiktok": probe_tiktok,
          "whatsapp": probe_whatsapp, "meta": probe_meta}

if __name__ == "__main__":
    names = [sys.argv[1]] if len(sys.argv) > 1 else list(PROBES)
    for n in names:
        print(f"{n}: {PROBES[n]()}")
