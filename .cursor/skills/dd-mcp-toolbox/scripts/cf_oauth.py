#!/usr/bin/env python3
"""Standalone OAuth2+PKCE client for CF/Sentry MCP remotes — bypasses the
Docker toolkit's broken token exchange (invalid_target on resource param).

Usage: cf_oauth.py <subdomain-or-host> <standby_name> [resource_path]
  e.g. cf_oauth.py browser.mcp.cloudflare.com cloudflare-browser-rendering /mcp

Flow: AS metadata -> DCR register -> localhost listener -> prints authorize
URL -> waits for callback -> exchanges code -> writes Devin-format token JSON
to ~/.local/share/devin/mcp/oauth/<sha256(name)[:16]>.json (same layout the
standby driver's _devin_token() scans).
"""
import base64, hashlib, json, os, secrets, sys, time
import urllib.request, urllib.parse, http.server, threading, socket

OAUTH_STORE = os.path.expanduser("~/.local/share/devin/mcp/oauth")
PORT = 8977
# CF DCR rejects non-loopback redirect_uris for public clients — the callback
# listener runs on WINDOWS (TcpListener via oauth_listener.ps1) because WSL
# localhostForwarding is broken by the vsock degradation.
BIND_HOST = os.environ.get("OAUTH_BIND", "127.0.0.1")
REDIRECT = os.environ.get("OAUTH_REDIRECT",
                          f"http://localhost:{PORT}/callback")


def http_json(url, data=None, headers=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body else "GET")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def main():
    host, name = sys.argv[1], sys.argv[2]
    resource_path = sys.argv[3] if len(sys.argv) > 3 else "/mcp"
    base = f"https://{host}"
    resource = f"{base}{resource_path}"

    meta = http_json(f"{base}/.well-known/oauth-authorization-server")
    reg_ep = meta.get("registration_endpoint")
    if not reg_ep:
        sys.exit(f"no registration_endpoint in {base} metadata: {list(meta)}")

    # Dynamic client registration — public client, loopback redirect.
    reg = http_json(reg_ep, {
        "client_name": f"devin-standby-{name}",
        "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": meta.get("scopes_supported", [""])[0] if meta.get("scopes_supported") else "",
    })
    client_id = reg["client_id"]
    print(f"client_id={client_id}", flush=True)

    verifier = b64url(secrets.token_bytes(48))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)

    params = {
        "response_type": "code", "client_id": client_id,
        "redirect_uri": REDIRECT, "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "resource": resource,
    }
    scopes = meta.get("scopes_supported") or []
    if scopes:
        params["scope"] = " ".join(scopes)  # prisma AS rejects missing scope
    auth_url = f"{meta['authorization_endpoint']}?{urllib.parse.urlencode(params)}"
    print(f"AUTHORIZE_URL={auth_url}", flush=True)

    pending = {"client_id": client_id, "verifier": verifier, "state": state,
               "resource": resource, "token_endpoint": meta["token_endpoint"]}
    json.dump(pending, open("/tmp/oauth_pending.json", "w"))
    print("PENDING=/tmp/oauth_pending.json", flush=True)
    got = {}
    deadline = time.time() + 600
    cbfile = "/tmp/oauth_cb.json"
    while time.time() < deadline:
        if os.path.exists(cbfile):
            try:
                got = json.load(open(cbfile))
                if got.get("code"):
                    break
            except json.JSONDecodeError:
                pass
        time.sleep(1)
    if "code" not in got:
        sys.exit("timeout waiting for callback")
    if got.get("state") != state:
        sys.exit(f"state mismatch: {got.get('state')} != {state}")
    code = got["code"]
    print("code captured", flush=True)

    form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT, "client_id": client_id,
        "code_verifier": verifier, "resource": resource,
    }).encode()
    req = urllib.request.Request(meta["token_endpoint"], data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "Mozilla/5.0"})
    try:
        tok = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        sys.exit(f"token exchange failed: HTTP {e.code} {e.read()[:400]}")
    if "access_token" not in tok:
        sys.exit(f"token exchange failed: {json.dumps(tok)[:400]}")

    expires_at = int(time.time()) + int(tok.get("expires_in", 3600))
    rec = {
        "server_name": name, "url": resource,
        "client_id": client_id,
        "token_endpoint": meta["token_endpoint"],
        "resource": resource,
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token"),
        "expires_at": expires_at,
    }
    os.makedirs(OAUTH_STORE, exist_ok=True)
    fp = os.path.join(OAUTH_STORE, hashlib.sha256(name.encode()).hexdigest()[:16] + ".json")
    json.dump(rec, open(fp, "w"), indent=1)
    os.chmod(fp, 0o600)
    print(f"TOKEN_WRITTEN {fp} expires_at={expires_at}", flush=True)


if __name__ == "__main__":
    main()
