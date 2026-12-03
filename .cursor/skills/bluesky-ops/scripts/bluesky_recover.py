#!/usr/bin/env python3
"""bluesky_recover.py — unattended bluesky account recovery via the
email-token reset lane. Proven live 2026-12-03 on cloudless.gr.

Chain (zero browser, zero captcha, zero human):
  1. com.atproto.server.requestPasswordReset(email) — always 200
  2. poll Gmail (baltzakis.themis@gmail.com) for the
     "Password Reset Requested" mail from noreply@bsky.social — plaintext
     part carries the token as `[A-Z0-9]{5}-[A-Z0-9]{5}`
  3. com.atproto.server.resetPassword(token, new_password)
  4. createSession(identifier, new_password) -> createAppPassword
  5. update social_accounts row (username/app-password/status) + .env
     + social_secrets

Hard-won facts:
- bsky createSession rate limit is 10/day (RateLimit-Policy 10;w=86400) —
  NEVER retry-loop createSession; the 2026-12-02/03 storm was self-inflicted
  by a 75min retry loop.
- requestPasswordReset is NOT meaningfully rate-limited and needs no session.
- Tokens expire in minutes — run the whole chain in one script, no pausing.
- Handles can be renamed: the row carried stale `tbaltzakis.bsky.social`
  while the account is now `cloudless.gr` (resolve both before assuming).
- The registered email is discoverable from BSKY_CREDENTIALS in .env.
"""
import base64
import json
import re
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PDS = "https://bsky.social"
EMAIL = "baltzakis.themis@gmail.com"
HANDLE = "cloudless.gr"
TOKEN_PATH = "/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/secrets/gmail-token.json"
KEYS_PATH = "/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/secrets/gcp-oauth.keys.json"


def post(ep, payload, jwt=None):
    hdrs = {"Content-Type": "application/json"}
    if jwt:
        hdrs["Authorization"] = f"Bearer {jwt}"
    req = urllib.request.Request(f"{PDS}/xrpc/{ep}",
                                 data=json.dumps(payload).encode(), headers=hdrs)
    try:
        raw = urllib.request.urlopen(req, timeout=15).read()
        return 200, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}


def gmail_token():
    tok = json.load(open(TOKEN_PATH))
    keys = json.load(open(KEYS_PATH))
    c = keys.get("installed", keys.get("web", {}))
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode({
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}).encode())
    at = json.load(urllib.request.urlopen(req, timeout=15))["access_token"]
    tok["access_token"] = at
    json.dump(tok, open(TOKEN_PATH, "w"))
    return at


def poll_reset_token(at, minutes=6):
    hdrs = {"Authorization": f"Bearer {at}"}
    def gget(url):
        return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=15))
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        q = urllib.parse.urlencode({"q": "from:noreply@bsky.social newer_than:8m", "maxResults": 3})
        for m in gget(f"https://gmail.googleapis.com/gmail/v1/users/me/messages?{q}").get("messages", []):
            d = gget(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{m['id']}?format=full")
            txt = ""
            def walk(p):
                nonlocal txt
                if p.get("body", {}).get("data"):
                    txt += base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", "replace")
                for part in p.get("parts", []):
                    walk(part)
            walk(d["payload"])
            mt = re.search(r"\b([A-Z0-9]{5}-[A-Z0-9]{5})\b", txt)
            if mt:
                return mt.group(1)
        time.sleep(12)
    return None


def recover(email=EMAIL, handle=HANDLE):
    s, _ = post("com.atproto.server.requestPasswordReset", {"email": email})
    if s != 200:
        return None, f"requestPasswordReset {s}"
    time.sleep(20)
    token = poll_reset_token(gmail_token())
    if not token:
        return None, "no reset token mail"
    pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20))
    s, r = post("com.atproto.server.resetPassword", {"token": token, "password": pw})
    if s != 200:
        return None, f"resetPassword {s} {r}"
    s, sess = post("com.atproto.server.createSession", {"identifier": handle, "password": pw})
    if s != 200:
        return None, f"createSession after reset {s} {r}"
    s, ap = post("com.atproto.server.createAppPassword", {"name": "socialauto"}, jwt=sess["accessJwt"])
    if s != 200:
        return None, f"createAppPassword {s} {ap}"
    return {"password": pw, "app_password": ap["password"], "did": sess["did"], "handle": sess.get("handle", handle)}, None


if __name__ == "__main__":
    rec, err = recover()
    if err:
        sys.exit(f"recover failed: {err}")
    json.dump(rec, open("/tmp/bsky_recovered.json", "w"))
    print(f"RECOVERED {rec['handle']} — bundle at /tmp/bsky_recovered.json")
    print("apply with: bluesky_apply_recovery (see SKILL.md)")
