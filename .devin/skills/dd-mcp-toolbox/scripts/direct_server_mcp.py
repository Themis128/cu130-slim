"""Direct single-server MCP driver — bypasses the DD gateway AND the secrets
engine by spawning the catalog image straight over stdio.

Use when Docker Desktop's secrets engine is wedged (gateway tools hang on
secret resolution) but the docker engine itself is healthy. Proven with the
github-official server:

    g = DirectMcp(
        image="ghcr.io/github/github-mcp-server:latest",
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": gh_pat},
        args=[])                      # server argv, e.g. ["stdio"]
    g.rpc("initialize", {...}, timeout=60)   # ~seconds, no catalog boot
    g.tool("list_pull_requests", {...})      # unprefixed tool names!

Key differences vs the gateway lane:
- Tool names are UNPREFIXED (`list_pull_requests`, not
  `github-official__list_pull_requests`).
- Boot is seconds (no 313-server catalog enumeration).
- Secrets come from `env={}` you pass — never echoed/logged by this driver.
- Container is `--rm` and dies when this process exits — one session only.
"""
import json, subprocess, threading, queue, time, os


def _pick_docker_host():
    """Adaptive engine endpoint — the dockersock-bridge only exists while the
    Windows npipe is dead (mcp-toolkit-heal creates/removes it). Prefer the
    live WSL socket, then the bridge, then npipe via DOCKER_HOST unset-ish."""
    import socket as _s
    for host in ("unix:///var/run/docker.sock", "tcp://localhost:2375"):
        try:
            if host.startswith("unix:"):
                s = _s.socket(_s.AF_UNIX); s.settimeout(2)
                s.connect("/var/run/docker.sock"); s.close()
            else:
                s = _s.create_connection(("127.0.0.1", 2375), 2); s.close()
            return host
        except OSError:
            continue
    return os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")


class DirectMcp:
    def __init__(self, image, env=None, args=None, docker_exe=None,
                 stderr_log="/tmp/direct_mcp_stderr.log"):
        exe = docker_exe or os.environ.get(
            "DD_DOCKER_EXE", "/home/tbaltzakis/.local/bin/docker.exe")
        cmd = [exe, "run", "-i", "--rm"]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        cmd.append(image)
        cmd += list(args or [])
        self.p = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=open(stderr_log, "w"), text=True, bufsize=1,
            env=dict(os.environ, DOCKER_HOST=_pick_docker_host()))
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

    def rpc(self, method, params=None, timeout=60):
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
                    return {"error": f"server died rc={self.p.returncode}"}
        return {"error": "timeout"}

    def tool(self, name, args=None, timeout=60):
        return self.rpc("tools/call", {"name": name, "arguments": args or {}}, timeout)

    def tool_text(self, name, args=None, timeout=60):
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


def connect(image, env=None, args=None, timeout=60):
    """Generic standby-engage: any catalog image → ready MCP session.
    Tool names unprefixed; env holds the server's secret/config values."""
    g = DirectMcp(image=image, env=env or {}, args=args or [])
    r = g.rpc("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "devin", "version": "1.0"}}, timeout=timeout)
    if "result" not in r:
        g.close()
        raise RuntimeError(f"init failed: {json.dumps(r)[:300]}")
    g.notify("notifications/initialized")
    return g


def connect_github(pat, timeout=60):
    """Ready github-mcp-server session. Tool names unprefixed."""
    g = DirectMcp(
        image="ghcr.io/github/github-mcp-server:latest",
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": pat})
    r = g.rpc("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "devin", "version": "1.0"}}, timeout=timeout)
    if "result" not in r:
        g.close()
        raise RuntimeError(f"init failed: {json.dumps(r)[:300]}")
    g.notify("notifications/initialized")
    return g


if __name__ == "__main__":
    import sys
    pat = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("GITHUB_TOKEN", "")
    g = connect_github(pat)
    r = g.rpc("tools/list", {}, timeout=60)
    tools = r.get("result", {}).get("tools", [])
    print(len(tools), "TOOLS")
    for t in tools[:50]:
        print(" -", t["name"])
