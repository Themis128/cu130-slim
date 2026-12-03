#!/usr/bin/env python3
"""Seed the Devin CLI MCP OAuth token store for a plugin server whose
built-in `devin mcp login` flow cannot complete.

  python3 mcp_oauth_seed.py gmail \
      --url https://gmailmcp.googleapis.com/mcp/v1 \
      --scopes-file scopes.txt          # one scope per line (or --scope x --scope y)
      [--account baltzakis.themis@gmail.com]
      [--cdp-host 192.168.96.1:9229]

Why this exists
---------------
`devin mcp login <name>` mints an authorize URL with
redirect_uri=http://localhost:8765/callback. Google answers
"Error 400 redirect_uri_mismatch" because only URIs literally
*registered* on the OAuth client pass — localhost is not auto-trusted.
The registered set on our client includes
`http://localhost:50000/auth/callback`, so instead of fighting the CLI's
listener we run the full flow ourselves:

  1. mint an authorize URL with the REGISTERED redirect URI
  2. drive it on the CDP debug Chrome (host IP, not 127.0.0.1 — WSL2)
  3. catch the code on a 127.0.0.1:50000 listener
  4. exchange at oauth2.googleapis.com/token
  5. write ~/.local/share/devin/mcp/oauth/sha256(name+url)[:16].json
     in the exact shape `devin mcp login` produces:
     {server_name, url, client_id, access_token, refresh_token, expires_at}

Client creds come from the repo .env (GMAIL_OAUTH_CLIENT_ID /
GMAIL_OAUTH_CLIENT_SECRET) or --client-id/--client-secret.

Handles: account chooser, unverified-app interstitial (Advanced ->
"Go to <app> (unsafe)"), scope consent ("Continue"/"Select all"),
redirect to the loopback listener.

Requires websocket-client (`import websocket`). Exits 0 on store seeded,
3 on human gate, 4 on timeout, 5 on redirect_uri_mismatch.
"""
import hashlib
import json
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent
                        / "gmail-ops" / "scripts"))
import gmail_consent_drive as drive  # noqa: E402  CDP helpers + clickers
import gmail  # noqa: E402  env loaders

OAUTH_DIR = Path.home() / ".local/share/devin/mcp/oauth"
REDIRECT = "http://localhost:50000/auth/callback"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class _H(BaseHTTPRequestHandler):
    code = None

    def do_GET(self):
        if self.path.startswith("/auth/callback"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _H.code = q.get("code", [None])[0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h3>Access granted.</h3>")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def store_path(name: str, url: str) -> Path:
    return OAUTH_DIR / (hashlib.sha256((name + url).encode()).hexdigest()[:16] + ".json")


def _args(flag, default=None):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    url = _args("--url", "")
    if not name or not url:
        raise SystemExit(__doc__)
    cdp = _args("--cdp-host", "192.168.96.1:9229")
    drive.CDP = cdp

    scopes = []
    if "--scopes-file" in sys.argv:
        scopes = [s.strip() for s in open(_args("--scopes-file"))
                  if s.strip() and not s.startswith("#")]
    while "--scope" in sys.argv:
        i = sys.argv.index("--scope")
        scopes.append(sys.argv[i + 1])
        del sys.argv[i:i + 2]
    if not scopes:
        raise SystemExit("need --scope or --scopes-file")

    client_id = _args("--client-id") or gmail._env("GMAIL_OAUTH_CLIENT_ID")
    secret = _args("--client-secret") or gmail._env("GMAIL_OAUTH_CLIENT_SECRET")
    if not client_id or not secret:
        raise SystemExit("no OAuth client creds (env or flags)")
    account = _args("--account", "")

    drive.kill_stale_listener()
    srv = HTTPServer(("127.0.0.1", 50000), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent"})
    print(f"[seed] consent URL minted for {name} ({len(scopes)} scopes)", flush=True)

    deadline = time.time() + 600
    drive.nav(auth_url)
    last_state = ""
    signin_attempted = False
    while time.time() < deadline:
        if _H.code:
            break
        cur = drive.ev("location.href") or ""
        body = (drive.ev("document.body ? document.body.innerText.slice(0,400) : ''") or "")
        state = f"{cur[:70]} | {body[:80].replace(chr(10),' ')}"
        if state != last_state:
            print(f"[seed] {state}", flush=True)
            last_state = state
        low = body.lower()
        if "localhost:50000" in cur:
            time.sleep(2)
            continue
        if "redirect_uri_mismatch" in low or "request is invalid" in low:
            print("[seed] FATAL: redirect_uri_mismatch — registered URIs don't cover "
                  + REDIRECT, flush=True)
            return 5
        if "choose an account" in low or "select an account" in low:
            r = drive.click_account(account) if account else None
            if not r:
                r = drive.click_text("gmail.com")
            print(f"[seed] chooser -> {r}", flush=True)
            if not r and not signin_attempted:
                signin_attempted = True
                res = drive.signin_with_stored_password(account) if account else "no-account"
                print(f"[seed] signin attempt -> {res}", flush=True)
                if res in ("wrong-password", "human-gate", "no-password"):
                    print("[seed] HUMAN-GATE: pick the account manually", flush=True)
        elif "hasn't verified this app" in low or "hasn’t verified" in low:
            # unverified-app interstitial: expand Advanced -> click "Go to <app> (unsafe)"
            drive.click_text("advanced")
            time.sleep(1.5)
            r = drive.click_text("unsafe")
            print(f"[seed] unverified-app -> {r}", flush=True)
        elif ("/challenge/" not in cur and "accountchooser" not in cur
              and "identifier" not in cur
              and any(k in low for k in ("wants to access",
                                         "wants additional access",
                                         "continue", "allow"))):
            # granular consent: every scope is a checkbox; tick all then Continue
            drive.ev("""(()=>{const b=[...document.querySelectorAll('input[type=checkbox]')];
                         b.forEach(i=>{if(!i.checked)i.click()});return b.length})()""")
            time.sleep(1)
            r = drive.click_text("continue", "allow", "next", "approve", "confirm",
                                 "select all")
            if r:
                print(f"[seed] consent -> {r}", flush=True)
        elif any(k in low for k in ("enter your password", "verify it", "2-step",
                                    "phone number")):
            print("[seed] HUMAN-GATE: credentials/2FA required", flush=True)
            return 3
        time.sleep(4)

    if not _H.code:
        print("[seed] TIMEOUT waiting for consent", flush=True)
        return 4

    tok = gmail._post(TOKEN_URL, {
        "code": _H.code, "client_id": client_id,
        "client_secret": secret,
        "redirect_uri": REDIRECT,
        "grant_type": "authorization_code"})
    p = store_path(name, url)
    p.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "server_name": name,
        "url": url,
        "client_id": client_id,
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token", ""),
        "expires_at": int(time.time()) + int(tok.get("expires_in", 3599)),
    }
    p.write_text(json.dumps(entry, indent=1))
    print(f"[seed] wrote {p.name} (expires_in={tok.get('expires_in')})", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
