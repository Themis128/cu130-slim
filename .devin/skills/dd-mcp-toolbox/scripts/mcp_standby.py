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
import json, os, re, sys, urllib.request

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
    "prisma-postgres": {"remote": "https://mcp.prisma.io/mcp", "oauth": "dd"},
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
# docs is public; the rest are OAuth-gated and engage through the toolkit
# gateway once `docker mcp oauth authorize cloudflare-<x>` has been granted.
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


def _devin_token(name, url):
    """Reuse a Devin-app OAuth token for `name` — bearer tokens are
    endpoint-agnostic, so match on server_name and accept any URL
    (e.g. one 'cloudflare' token serves all *.mcp.cloudflare.com remotes)."""
    import time
    for fp in __import__("glob").glob(os.path.join(OAUTH_STORE, "*.json")):
        try:
            d = json.load(open(fp))
            if d.get("server_name") == name and \
               d.get("expires_at", 0) > time.time() - 60:
                return d.get("access_token")
        except (OSError, json.JSONDecodeError):
            pass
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
        # Toolkit-authorized remote: engage through the gateway, which injects
        # the OAuth grant stored by `docker mcp oauth authorize <name>`.
        return _gateway_engage(name, timeout)
    if "remote" in spec:
        g = RemoteMcp(spec["remote"],
                      token=_devin_token(spec.get("oauth", name), spec["remote"]))
        r = g.rpc("initialize", {"protocolVersion": "2024-11-05",
                  "capabilities": {}, "clientInfo": {"name": "devin", "version": "1.0"}},
                  timeout)
        if "result" not in r:
            raise SystemExit(f"init failed: {json.dumps(r)[:300]}")
        g.notify("notifications/initialized")
        return g
    return connect(spec["image"], env=_resolve(spec), args=spec.get("args"),
                   timeout=timeout)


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
