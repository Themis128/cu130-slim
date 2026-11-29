"""Persistent DD MCP gateway driver — JSON-RPC over stdio to `docker.exe mcp gateway run`.

The Docker MCP gateway dies when its stdio client disconnects, so ALL tool
calls for a task must run inside one process/session. Boot is slow
(~2.5 min) because the gateway enumerates the full catalog before serving
`initialize` — keep the timeout generous and reuse the instance.

Usage:
    from dd_mcp_daemon import DDMcp
    g = DDMcp(profile="github")                 # or DDMcp(servers=["github-official","playwright"])
    g.rpc("initialize", {"protocolVersion":"2024-11-05","capabilities":{},
          "clientInfo":{"name":"devin","version":"1.0"}}, timeout=300)
    g.notify("notifications/initialized")
    resp = g.tool("github-official__list_pull_requests", {...})
"""
import json, subprocess, sys, threading, queue, time, os


class DDMcp:
    def __init__(self, profile="github", servers=None, docker_exe=None,
                 docker_host="tcp://localhost:2375", stderr_log="/tmp/dd_mcp_gw_stderr.log"):
        env = dict(os.environ)
        if docker_host:
            env["DOCKER_HOST"] = docker_host
        exe = docker_exe or os.environ.get(
            "DD_DOCKER_EXE", "/home/tbaltzakis/.local/bin/docker.exe")
        cmd = [exe, "mcp", "gateway", "run", "--verify-signatures=false"]
        if servers:
            cmd += ["--servers", ",".join(servers)]
        elif profile:
            cmd += ["--profile", profile]
        self.p = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=open(stderr_log, "w"), text=True, bufsize=1, env=env)
        self.q = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()
        self._id = 0

    def _reader(self):
        for line in self.p.stdout:
            line = line.strip()
            if line.startswith("{"):
                try:
                    self.q.put(json.loads(line))
                except Exception:
                    pass

    def notify(self, method, params=None):
        self.p.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()

    def rpc(self, method, params=None, timeout=300):
        self._id += 1
        mid = self._id
        self.p.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": mid, "method": method,
             "params": params or {}}) + "\n")
        self.p.stdin.flush()
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                m = self.q.get(timeout=10)
                if m.get("id") == mid:
                    return m
            except queue.Empty:
                if self.p.poll() is not None:
                    return {"error": f"gateway died rc={self.p.returncode}"}
        return {"error": "timeout"}

    def tool(self, name, args=None, timeout=120):
        return self.rpc("tools/call", {"name": name, "arguments": args or {}}, timeout)

    def tool_text(self, name, args=None, timeout=120):
        r = self.tool(name, args, timeout)
        try:
            return r["result"]["content"][0]["text"]
        except Exception:
            return json.dumps(r)[:800]

    def close(self):
        try:
            self.p.kill()
        except Exception:
            pass


def connect(profile="github", servers=None, init_timeout=300):
    """One-shot: boot gateway, initialize, return ready DDMcp (or raise)."""
    g = DDMcp(profile=profile, servers=servers)
    r = g.rpc("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "devin", "version": "1.0"}},
        timeout=init_timeout)
    if "result" not in r:
        g.close()
        raise RuntimeError(f"gateway init failed: {json.dumps(r)[:300]}")
    g.notify("notifications/initialized")
    return g


if __name__ == "__main__":
    g = connect()
    r = g.rpc("tools/list", {}, timeout=180)
    tools = r.get("result", {}).get("tools", [])
    print(len(tools), "TOOLS")
    for t in tools:
        print(" -", t["name"])
