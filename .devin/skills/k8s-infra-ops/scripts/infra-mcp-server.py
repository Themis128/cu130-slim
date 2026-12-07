#!/usr/bin/env python3
"""infra MCP server — host/docker/compose/cron health over stdio JSON-RPC.

Tools: infra_health, infra_containers, infra_probe, infra_logs,
infra_cron_log, infra_restart, infra_tailnet, infra_disk.
"""
import json, subprocess, sys, shlex, os, urllib.request

MAX_OUT = 30000

def sh(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        return out[:MAX_OUT] if out.strip() else f"(exit {p.returncode})"
    except subprocess.TimeoutExpired:
        return "ERROR: command timed out"
    except Exception as e:
        return f"ERROR: {e}"

def probe(url, method="GET", timeout=20, body=None):
    try:
        req = urllib.request.Request(url, method=method,
            data=body.encode() if body else None,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return f"HTTP {r.status}\n{r.read().decode()[:4000]}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}\n{e.read().decode()[:2000]}"
    except Exception as e:
        return f"ERROR: {e}"

TOOLS = [
    {"name": "infra_health", "description": "Overall health: docker info, load, memory, key service ports",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "infra_containers", "description": "docker ps with optional name filter",
     "inputSchema": {"type": "object", "properties": {
        "filter": {"type": "string"}, "all": {"type": "boolean"}}, }},
    {"name": "infra_probe", "description": "HTTP probe an endpoint (url, optional method/json body)",
     "inputSchema": {"type": "object", "properties": {
        "url": {"type": "string"}, "method": {"type": "string", "default": "GET"},
        "body": {"type": "string"}, "timeout": {"type": "integer", "default": 20}},
        "required": ["url"]}},
    {"name": "infra_logs", "description": "docker logs tail for a container",
     "inputSchema": {"type": "object", "properties": {
        "container": {"type": "string"}, "tail": {"type": "integer", "default": 50}},
        "required": ["container"]}},
    {"name": "infra_cron_log", "description": "Tail a named cron/watch log under ~/logs or /var/log",
     "inputSchema": {"type": "object", "properties": {
        "name": {"type": "string"}, "tail": {"type": "integer", "default": 40}},
        "required": ["name"]}},
    {"name": "infra_restart", "description": "Restart a docker container (guarded)",
     "inputSchema": {"type": "object", "properties": {
        "container": {"type": "string"}}, "required": ["container"]}},
    {"name": "infra_tailnet", "description": "tailscale status + whois checks",
     "inputSchema": {"type": "object", "properties": {
        "peer": {"type": "string"}}, }},
    {"name": "infra_disk", "description": "df -h + docker system df summary",
     "inputSchema": {"type": "object", "properties": {}}},
]

def call(name, args):
    if name == "infra_health":
        out = []
        out.append(sh("docker info --format '{{.ServerVersion}} containers={{.Containers}} running={{.ContainersRunning}}'", 30))
        out.append(sh("uptime && free -h | head -2", 15))
        for port, label in [(9223, "bridge"), (9225, "li-sidecar"), (8083, "api"), (6379, "redis")]:
            code = sh(f"curl -sm4 -o /dev/null -w '%{{http_code}}' http://localhost:{port}/ 2>/dev/null", 10)
            out.append(f":{port} {label} -> {code.strip()}")
        return "\n".join(out)
    if name == "infra_containers":
        cmd = "docker ps --format '{{.Names}}\t{{.Status}}\t{{.Ports}}'"
        if args.get("all"): cmd = "docker ps -a --format '{{.Names}}\t{{.Status}}'"
        out = sh(cmd, 30)
        if args.get("filter"):
            f = args["filter"].lower()
            out = "\n".join(l for l in out.splitlines() if f in l.lower())
        return out or "no containers matched"
    if name == "infra_probe":
        return probe(args["url"], args.get("method", "GET"),
                     args.get("timeout", 20), args.get("body"))
    if name == "infra_logs":
        return sh(f"docker logs {shlex.quote(args['container'])} --tail {int(args.get('tail',50))} 2>&1", 30)
    if name == "infra_cron_log":
        n = args["name"]
        for p in [f"$HOME/logs/{n}.log", f"/var/log/{n}.log", f"/tmp/{n}.log"]:
            r = sh(f"test -f {p} && tail -{int(args.get('tail',40))} {p}", 15)
            if not r.startswith("ERROR") and r.strip():
                return f"{p}:\n{r}"
        return f"no log found for {n}"
    if name == "infra_restart":
        c = args["container"]
        allowed_prefixes = ("linkedin-", "engagement-", "facebook-", "tiktok-",
                            "messenger-", "browser-", "instagram-", "warp-")
        if not c.startswith(allowed_prefixes):
            return f"REFUSED: {c} not in restart-allowlist prefixes"
        return sh(f"docker restart {shlex.quote(c)} && docker ps --filter name={shlex.quote(c)} --format '{{{{.Names}}}} {{{{.Status}}}}'", 90)
    if name == "infra_tailnet":
        out = sh("tailscale status --peers 2>&1 | head -20", 20)
        if args.get("peer"):
            out += "\n" + sh(f"tailscale ping -c 2 {shlex.quote(args['peer'])} 2>&1", 15)
        return out
    if name == "infra_disk":
        return sh("df -h / /home /mnt/c 2>/dev/null | grep -v Filesystem | head -8; docker system df 2>/dev/null | head -8", 30)
    return f"ERROR: unknown tool {name}"

def reply(req_id, result=None, error=None):
    r = {"jsonrpc": "2.0", "id": req_id}
    if error: r["error"] = {"code": -32603, "message": error}
    else: r["result"] = result
    print(json.dumps(r), flush=True)

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, req_id = req.get("method"), req.get("id")
        if method == "initialize":
            reply(req_id, {"protocolVersion": req.get("params", {}).get("protocolVersion", "2024-11-05"),
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "infra", "version": "1.0.0"}})
        elif method == "notifications/initialized" or method == "ping":
            if req_id is not None and method == "ping": reply(req_id, {})
        elif method == "tools/list":
            reply(req_id, {"tools": TOOLS})
        elif method == "tools/call":
            p = req.get("params", {})
            out = call(p.get("name"), p.get("arguments") or {})
            reply(req_id, {"content": [{"type": "text", "text": out}]})
        else:
            if req_id is not None:
                reply(req_id, error=f"unsupported method {method}")

if __name__ == "__main__":
    main()
