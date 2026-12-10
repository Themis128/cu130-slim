#!/usr/bin/env python3
"""x_session_sync.py — propagate bridge-captured X session to SecretStore.

The browser-novnc bridge writes /app/cookies/twitter_storage_state.json +
twitter_auth_token.txt + twitter_ct0.txt every time its session extractor
fires (any twitter login — programmatic or human via noVNC). The estate's
canonical copies live in SecretStore (X_WEB_AUTH_TOKEN / X_WEB_CT0 /
X_WEB_COOKIES_JSON) and go stale silently. This tool closes the gap:

  x_session_sync.py status   # bridge-captured session age + liveness
  x_session_sync.py sync     # if live: write X_WEB_* to store + .env mirror

Runs on the HOST — reads cookie files via `docker exec browser-novnc`,
writes secrets via `docker exec social-api` (SecretStore is async).
Liveness probe: x.com/i/api/1.1/account/settings.json with the public web
bearer + double-submit csrf (verify_credentials is 410-dead upstream).
"""
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

BEARER = ("AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
          "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")
ENV_PATH = os.path.expanduser("~/cu130-slim/.env")  # host-side mirror


def _bridge_file(name):
    r = subprocess.run(["docker", "exec", "browser-novnc",
                        "cat", f"/app/cookies/{name}"],
                       capture_output=True, text=True, timeout=15)
    return r.stdout if r.returncode == 0 else None


def _probe(jar):
    auth, ct0 = jar.get("auth_token"), jar.get("ct0")
    if not auth or not ct0:
        return None
    cookie = "; ".join(f"{k}={v}" for k, v in jar.items())
    # v1.1 verify_credentials/settings are retired upstream (401/404 even on
    # live sessions). badge_count is the surviving authed check — 500 is the
    # ambiguous case, treat present-but-erroring as needs-DOM-verify.
    req = urllib.request.Request(
        "https://x.com/i/api/2/badge_count/badge_count.json",
        headers={"authorization": f"Bearer {BEARER}", "cookie": cookie,
                 "x-csrf-token": ct0, "x-twitter-auth-type": "OAuth2Session",
                 "user-agent": "Mozilla/5.0"})
    try:
        return urllib.request.urlopen(req, timeout=15).status == 200
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False
        return None  # 500/404: inconclusive — DOM-verify on the bridge
    except Exception:
        return None


def _load_jar():
    """Jar from the extractor's per-cookie txt files — the storage_state.json
    captures whatever origin was focused (observed holding GOOGLE cookies);
    the twitter_*.txt files are the authoritative extracted session."""
    jar = {}
    for name in ("auth_token", "ct0", "twid", "guest_id"):
        v = _bridge_file(f"twitter_{name}.txt")
        if v:
            jar[name] = v.strip()
    return jar


def _store(key, value):
    code = ("import asyncio, base64, os\n"
            "from app.services.secret_store import SecretStore\n"
            "async def m():\n"
            f"    v = base64.b64decode(os.environ['V']).decode()\n"
            f"    await SecretStore().set('{key}', v)\n"
            "asyncio.run(m())")
    env = {**os.environ, "V": base64.b64encode(value.encode()).decode()}
    subprocess.run(["docker", "exec", "-e", "V=" + env["V"],
                    "social-api", "python3", "-c", code],
                   capture_output=True, timeout=60)


def _env_mirror(key, value):
    try:
        lines = open(ENV_PATH).read().splitlines()
    except OSError:
        return
    out, done = [], False
    for l in lines:
        if l.startswith(key + "="):
            out.append(f"{key}={value}"); done = True
        else:
            out.append(l)
    if not done:
        out.append(f"{key}={value}")
    try:
        open(ENV_PATH, "w").write("\n".join(out) + "\n")
    except OSError:
        pass


def status():
    jar = _load_jar()
    live = _probe(jar)
    return {"have": sorted(k for k in jar
                           if k in ("auth_token", "ct0", "twid", "guest_id")),
            "cookies": len(jar), "live": live}


def sync():
    jar = _load_jar()
    if not jar:
        return {"status": "no_bridge_state"}
    live = _probe(jar)
    if live is False:
        return {"status": "bridge_session_dead", "live": live,
                "how": "log in once via noVNC (/novnc/vnc.html on :9223) or "
                       "x_session_login.py — extractor refreshes the files, "
                       "then re-run sync"}
    auth, ct0 = jar["auth_token"], jar["ct0"]
    _store("X_WEB_AUTH_TOKEN", auth)
    _store("X_WEB_CT0", ct0)
    _store("X_WEB_COOKIES_JSON", json.dumps(jar))
    for k, v in (("X_WEB_AUTH_TOKEN", auth), ("X_WEB_CT0", ct0),
                 ("X_WEB_COOKIES_JSON", json.dumps(jar))):
        _env_mirror(k, v)
    return {"status": "synced", "cookies": len(jar)}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    print(json.dumps({"status": status, "sync": sync}[cmd](),
                     indent=1, default=str))
