#!/usr/bin/env python3
"""mcp_standby.py — engage any standby catalog server from WSL.

The Docker MCP gateway's dynamic-tools feature is the standby mechanism, but
this driver works even while the gateway/secrets engine is degraded:

  python3 mcp_standby.py list                      # readiness matrix
  python3 mcp_standby.py tools <server>            # list its tools
  python3 mcp_standby.py call <server> <tool> '<json-args>'

Images engage via direct_server_mcp.connect() (container over stdio, env
injected from cu130-slim/.env). Remotes engage via streamable-http POST.
"""
import json, os, re, sys, urllib.request, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from direct_server_mcp import connect, DirectMcp

ENV_FILE = os.path.expanduser("~/cu130-slim/.env")


def _env(key):
    try:
        for line in open(ENV_FILE):
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    # Devin secrets dir fallback (e.g. render_api_key for RENDER_API_KEY)
    try:
        return open(os.path.expanduser(
            f"~/.config/devin/secrets/{key.lower()}")).read().strip()
    except OSError:
        pass
    return os.environ.get(key, "")


# server -> {"image": ..., "env": {SERVER_ENV: .env-key-or-literal}, "remote": url}
# AWS deliberately excluded — user runs Cloudflare, not AWS (.env AWS_* are R2-scoped).
STANDBY = {
    "github-official": {"image": "ghcr.io/github/github-mcp-server:latest",
                        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "GITHUB_TOKEN"}},
    "github": {"image": "mcp/github:latest",
               "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "GITHUB_TOKEN"}},
    "slack": {"image": "mcp/slack:latest",
              "env": {"SLACK_BOT_TOKEN": "SLACK_BOT_TOKEN",
                      "SLACK_TEAM_ID": "SLACK_TEAM_ID",
                      "SLACK_CHANNEL_IDS": "SLACK_CHANNEL_ID"}},
    "sentry": {"image": "mcp/sentry:latest",
               "env": {"SENTRY_AUTH_TOKEN": "SENTRY_AUTH_TOKEN"},
               "args": ["--auth-token", "$SENTRY_AUTH_TOKEN"]},
    "stripe": {"image": "mcp/stripe:latest",
               "args": ["--tools=all"],
               "env": {"STRIPE_SECRET_KEY": "STRIPE_SECRET_KEY"}},
    "resend": {"image": "mcp/resend:latest",
               "env": {"RESEND_API_KEY": "RESEND_API_KEY",
                       "SENDER_EMAIL_ADDRESS": "tbaltzakis@cloudless.gr",
                       "REPLY_TO_EMAIL_ADDRESSES": "tbaltzakis@cloudless.gr"}},
    "mongodb": {"image": "mcp/mongodb:latest",
                "env": {"MDB_MCP_CONNECTION_STRING":
                        "mongodb://mcpadmin@host.docker.internal:27017/?authSource=admin&directConnection=true"}},
    "redis": {"image": "mcp/redis:latest",
              "env": {"REDIS_PWD": "REDIS_PASSWORD", "REDIS_HOST": "host.docker.internal",
                      "REDIS_PORT": "6379"}},  # .env REDIS_PORT is a k8s svc URL, not a port
    # Notion excluded — user no longer uses Notion (2026-12-08).
    "grafana": {"image": "mcp/grafana:latest", "args": ["-t", "stdio"],
                "env": {"GRAFANA_API_KEY": "GRAFANA_API_KEY", "GRAFANA_URL": "GRAFANA_URL"}},
    "google-maps": {"image": "mcp/google-maps:latest",
                    "env": {"GOOGLE_MAPS_API_KEY": "GOOGLE_MAPS_API_KEY"}},
    "google-maps-comprehensive": {"image": "mcp/google-maps-comprehensive:latest",
                                "env": {"GOOGLE_MAPS_API_KEY": "GOOGLE_MAPS_API_KEY"}},
    "dockerhub": {"image": "mcp/dockerhub:latest", "env": {}},
    "playwright": {"image": "mcp/playwright:latest", "env": {}},
    "playwright-mcp-server": {"image": "mcp/mcp-playwright:latest", "env": {}},
    "youtube_transcript": {"image": "mcp/youtube-transcript:latest", "env": {}},
    "google-flights": {"image": "mcp/google-flights:latest", "env": {}},
    "kubernetes": {"image": "mcp/kubernetes:latest", "env": {}},
    "linkedin-mcp-server": {"image": "stickerdaniel/linkedin-mcp-server:1.4.0",
                            "env": {"LINKEDIN_COOKIE": "LINKEDIN_COOKIE"}},
    "gmail-mcp": {"image": "yashtekwani/gmail-mcp:latest",
                  "env": {"EMAIL_ADDRESS": "tbaltzakis@cloudless.gr",
                          "EMAIL_PASSWORD": "MAIL_TBALTZAKIS_PASSWORD",
                          "IMAP_HOST": "192.168.1.130", "IMAP_PORT": "993",
                          "SMTP_HOST": "192.168.1.130", "SMTP_PORT": "587"}},
    "render": {"image": "mcp/render:latest", "env": {"RENDER_API_KEY": "RENDER_API_KEY"}},
    "docker-docs": {"remote": "https://mcp-docs.docker.com/mcp"},
    "context7": {"remote": "https://mcp.context7.com/mcp"},
    "linear": {"remote": "https://mcp.linear.app/mcp", "oauth": "linear"},
    # notion-remote excluded too.
    "sentry-remote": {"remote": "https://mcp.sentry.dev/mcp", "oauth": "sentry"},
    "stripe-remote": {"remote": "https://mcp.stripe.com", "oauth": "dd"},
    # prisma-postgres OAuth is broken in the toolkit catalog (declares zero
    # scopes -> invalid_scope; PAT secret rejected by mcp.prisma.io). Engaged
    # direct with a DCR+PKCE token minted into the Devin store — same lane as
    # the cloudflare remotes.
    "prisma-postgres": {"remote": "https://mcp.prisma.io/mcp", "oauth": "prisma-postgres"},
}
CF_URLS = {
    "docs": "docs", "observability": "observability", "ai-gateway": "ai-gateway",
    "audit-logs": "auditlogs", "autorag": "autorag", "browser-rendering": "browser",
    "container": "containers", "digital-experience-monitoring": "dex",
    "dns-analytics": "dns-analytics", "graphql": "graphql", "logpush": "logs",
    "one-casb": "casb", "radar": "radar", "workers-bindings": "bindings",
    "workers-builds": "builds",
}
# NOTE: cloudflare remotes moved /sse -> /mcp (streamable-http); /sse = 410 Gone.
# docs is public. The rest carry per-subdomain OAuth — tokens are minted into
# the Devin store by cf_oauth.py (DCR+PKCE, bypasses the toolkit's invalid_target
# exchange bug) and engaged directly; "dd" falls back to the toolkit gateway.
for cf, sub in CF_URLS.items():
    spec = {"remote": f"https://{sub}.mcp.cloudflare.com/mcp"}
    if cf != "docs":
        spec["oauth"] = "dd"
    STANDBY[f"cloudflare-{cf}"] = spec


def _resolve(spec):
    env = {}
    for k, v in spec.get("env", {}).items():
        env[k] = _env(v) if re.fullmatch(r"[A-Z][A-Z0-9_]+", v) else v
    return env


OAUTH_STORE = os.path.expanduser("~/.local/share/devin/mcp/oauth")


def _refresh_token(fp, d):
    """Refresh-grant exchange for tokens minted by cf_oauth.py — writes the
    rotated tokens back into the same store file."""
    import time
    form = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": d["refresh_token"],
        "client_id": d["client_id"],
        "resource": d.get("resource", d.get("url", "")),
    }).encode()
    req = urllib.request.Request(d["token_endpoint"], data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "mcp-standby/1.0"})
    try:
        tok = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except Exception:
        return None
    if "access_token" not in tok:
        return None
    d["access_token"] = tok["access_token"]
    d["refresh_token"] = tok.get("refresh_token", d["refresh_token"])
    d["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    try:
        json.dump(d, open(fp, "w"), indent=1)
        os.chmod(fp, 0o600)
    except OSError:
        pass
    return d["access_token"]


def _devin_token(name, url):
    """Reuse a Devin-app OAuth token for `name` — bearer tokens are
    endpoint-agnostic, so match on server_name and accept any URL
    (e.g. one 'cloudflare' token serves all *.mcp.cloudflare.com remotes).
    Tokens minted by cf_oauth.py carry refresh_token+token_endpoint and are
    refreshed inline when expired."""
    import time
    for fp in __import__("glob").glob(os.path.join(OAUTH_STORE, "*.json")):
        try:
            d = json.load(open(fp))
        except (OSError, json.JSONDecodeError):
            continue
        if d.get("server_name") != name:
            continue
        if d.get("expires_at", 0) > time.time() - 60:
            return d.get("access_token")
        if d.get("refresh_token") and d.get("token_endpoint"):
            tok = _refresh_token(fp, d)
            if tok:
                return tok
    return None


class RemoteMcp:
    """Minimal streamable-http MCP client for remote servers."""

    def __init__(self, url, token=None):
        self.url, self.sid, self._id, self.token = url, None, 0, token

    def _post(self, body, timeout):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream",
                     "User-Agent": "mcp-standby/1.0"})
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if self.sid:
            req.add_header("mcp-session-id", self.sid)
        return urllib.request.urlopen(req, timeout=timeout)

    def rpc(self, method, params=None, timeout=60):
        self._id += 1
        body = {"jsonrpc": "2.0", "id": self._id, "method": method,
                "params": params or {}}
        with self._post(body, timeout) as r:
            if "mcp-session-id" in r.headers:
                self.sid = r.headers["mcp-session-id"]
            raw = r.read().decode()
        for line in raw.splitlines():            # unwrap SSE frames
            if line.startswith("data:"):
                raw = line[5:].strip()
        return json.loads(raw)

    def notify(self, method, params=None):
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        try:
            self._post(body, 15).read()
        except Exception:
            pass

    def tool(self, name, args=None, timeout=60):
        return self.rpc("tools/call", {"name": name, "arguments": args or {}}, timeout)

    def close(self):
        pass


def engage(name, timeout=60):
    spec = STANDBY.get(name)
    if not spec:
        raise SystemExit(f"unknown standby server '{name}' — run `list`")
    if spec.get("oauth") == "dd":
        # Prefer a direct Devin-store token (minted by cf_oauth.py — bypasses
        # the toolkit's broken invalid_target exchange AND the wedged
        # dockerBackendApiServer pipe); fall back to the toolkit gateway lane.
        tok = _devin_token(name, spec["remote"])
        if tok:
            return _remote_engage(spec["remote"], tok, timeout)
        return _gateway_engage(name, timeout)
    if "remote" in spec:
        return _remote_engage(spec["remote"],
                              _devin_token(spec.get("oauth", name), spec["remote"]),
                              timeout)
    return connect(spec["image"], env=_resolve(spec), args=spec.get("args"),
                   timeout=timeout)


def _remote_engage(url, token, timeout=60):
    g = RemoteMcp(url, token=token)
    r = g.rpc("initialize", {"protocolVersion": "2024-11-05",
              "capabilities": {}, "clientInfo": {"name": "devin", "version": "1.0"}},
              timeout)
    if "result" not in r:
        raise SystemExit(f"init failed: {json.dumps(r)[:300]}")
    g.notify("notifications/initialized")
    return g


def _gateway_engage(name, timeout=60):
    """Spawn `docker mcp gateway run --servers <name>` (stdio) and wrap it
    in the DirectMcp line protocol."""
    import subprocess
    g = DirectMcp.__new__(DirectMcp)
    exe = os.environ.get("DD_DOCKER_EXE",
                         "/home/tbaltzakis/.local/bin/docker.exe")
    g.p = subprocess.Popen(
        [exe, "mcp", "gateway", "run", "--servers", name],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=open("/tmp/gw_mcp_stderr.log", "w"), text=True, bufsize=1,
        env=dict(os.environ))
    import threading, queue as _q
    g.q = _q.Queue()
    threading.Thread(target=g._reader, daemon=True).start()
    g._id = 0
    g.close = g.p.kill
    r = g.rpc("initialize", {"protocolVersion": "2024-11-05",
              "capabilities": {}, "clientInfo": {"name": "devin", "version": "1.0"}},
              timeout)
    if "result" not in r:
        raise SystemExit(f"gateway init failed for {name}: {json.dumps(r)[:300]}")
    g.notify("notifications/initialized")
    return g


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        for n, s in sorted(STANDBY.items()):
            kind = "remote" if "remote" in s else "image"
            missing = [k for k, v in s.get("env", {}).items()
                       if re.fullmatch(r"[A-Z][A-Z0-9_]+", v) and not _env(v)]
            print(f"{n:38} {kind:6} {'READY' if not missing else 'needs: ' + ','.join(missing)}")
        return
    if len(sys.argv) < 3:
        raise SystemExit("usage: mcp_standby.py tools|call <server> [tool] [json-args]")
    name = sys.argv[2]
    g = engage(name)
    try:
        if cmd == "tools":
            r = g.rpc("tools/list", {})
            for t in r.get("result", {}).get("tools", []):
                print(t["name"])
        elif cmd == "call":
            print(json.dumps(g.tool(sys.argv[3], json.loads(sys.argv[4])
                                    if len(sys.argv) > 4 else {}), indent=1)[:4000])
        else:
            raise SystemExit(f"unknown cmd {cmd}")
    finally:
        g.close()


if __name__ == "__main__":
    main()
