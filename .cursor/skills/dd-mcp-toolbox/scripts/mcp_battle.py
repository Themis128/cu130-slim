#!/usr/bin/env python3
"""mcp_battle.py — battle-test standby servers: engage + tools/list."""
import json, sys, time
from mcp_standby import STANDBY, engage
names = sys.argv[1:] or sorted(STANDBY)
ok = fail = 0
for n in names:
    t0 = time.time()
    try:
        g = engage(n, timeout=45)
        r = g.rpc("tools/list", {}, timeout=30)
        g.close()
        tools = r.get("result", {}).get("tools", [])
        if tools:
            print(f"OK   {n:38} {len(tools):3} tools {time.time()-t0:5.1f}s", flush=True)
            ok += 1
        else:
            print(f"FAIL {n:38} tools/list empty: {json.dumps(r)[:160]}", flush=True)
            fail += 1
    except Exception as e:
        print(f"FAIL {n:38} {str(e)[:160]}", flush=True)
        fail += 1
print(f"== {ok} OK / {fail} FAIL / {len(names)} tested ==")
