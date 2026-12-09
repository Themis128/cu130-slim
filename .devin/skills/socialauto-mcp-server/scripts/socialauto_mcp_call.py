#!/usr/bin/env python3
"""socialauto_mcp_call.py — call any tool on the socialauto MCP server.

Validated 2026-12-09: initialize + tools/call over stdio through
`docker exec social-api python3 -m app.mcp.server`.

Usage:
    python3 socialauto_mcp_call.py list_accounts
    python3 socialauto_mcp_call.py get_account '{"account_id":"..."}'
    python3 socialauto_mcp_call.py list_posts '{"platform":"twitter","limit":5}'
"""
import json
import subprocess
import sys

CMD = ["docker", "exec", "-i", "-e", "SOCIALAUTO_URL=http://social-api:8000",
       "social-api", "python3", "-m", "app.mcp.server"]


def call(tool: str, arguments: dict) -> dict:
    proc = subprocess.Popen(CMD, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)

    def send(msg):
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()

    def read():
        line = proc.stdout.readline()
        return json.loads(line.decode()) if line else None

    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "serena-ops", "version": "1.0"}}})
    read()
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
          "params": {"name": tool, "arguments": arguments}})
    resp = read()
    proc.kill()
    return resp or {}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    tool = sys.argv[1]
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    out = call(tool, args)
    result = out.get("result", {})
    blocks = result.get("content", [])
    if not blocks:
        print(json.dumps(out)[:500])
        sys.exit(1)
    for block in blocks:
        if block.get("type") == "text":
            print(block["text"])
