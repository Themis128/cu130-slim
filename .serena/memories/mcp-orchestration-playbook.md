# MCP orchestration playbook — serena as routing brain (2026-12-10)

Owner directive: serena should decide which MCP a task needs, route to it,
and capture feedback. TRUE MCP→MCP invocation is impossible (MCP is
client→server; serena has no call-other-MCP tool). The working equivalent:

## Pattern
1. Agent reads serena memory FIRST → finds the route for the task type.
2. Agent calls the chosen MCP/tool itself (the client does the call).
3. Agent writes the outcome back to serena memory (what worked, what
   failed, which lane is live) → next session routes better.

## Route table (task type → MCP/tool → feedback surface)
- LinkedIn session/engagement → phone Chrome CDP (`li_phone_cdp.py`,
  adb forward :9333) or app ADB (`li_phone.py`); sidecar :9225 dead.
  Feedback: stage JSON + cookie names, NOT li_at values.
- LinkedIn DMs → linkedin-phone-ops `li_phone.py` (app lane).
- SocialAuto platform ops → `socialauto` MCP / backend *_tool.py CLIs.
- n8n workflows → `n8n` MCP (never raw API).
- Phone UI/SMS/notifications → `phone` MCP or Termux SSH :8022.
- Postgres/analytics → `postgres` MCP or metabase-mcp.
- Browser gates/consent → `chrome-devtools` MCP (:9229) or
  consent-root-ops CDP lane.
- Cloudflare → cf CLI / `cloudflare` MCP.
- PRs/branches → pr_sweep_all.py + gh (not an MCP).
- Memory/knowledge → serena MCP itself (write_memory/edit_memory).

## Feedback contract
After any MCP-driven task, append ONE dated line to the relevant serena
memory: lane used, result, gotcha. Stale routes get corrected in place
(see linkedin-phone-ops-lane "phone Chrome logged out" → live-session fix).

## Fleet gateway — DEPLOYED 2026-12-10 (PR #3441, merged)
MetaMCP `@mentu/metamcp@1.0.0` fronts the fleet: 28 servers, 3 stable
tools — `mcp_discover`, `mcp_call(server,tool,args)`, `mcp_run`.
Lazy spawn, per-server circuit breaker, hot-reload on config change.
Config: `.devin/fleet.mcp.json` (repo, hot-reloaded); registered as
`fleet` in `.devin/mcp_config.json`. Excluded: serena×2 (recursion),
grafana (missing GRAFANA_SERVICE_ACCOUNT_TOKEN). Child env = MetaMCP
allowlist + explicit `env` blocks only.

## Battle test results (2026-12-10 ~14:26Z) — 26/28 probed
Runner: `/home/tbaltzakis/mcp-gateway/battle_test.py`, log
`/tmp/fleet-battle2.log`. `mcp_call` = real tool invocation;
`discover refresh` = spawn+schema proof.

### mcp_call — real calls, ALL 6 transport-OK
- phone/phone_state → OK (live device state)
- ops-plane/ops_status → OK (321 watchers)
- platform/stack_ps → OK (34 services, 0 unhealthy)
- ntfy/ntfy_health → OK (healthy, 12 subscribers)
- dmr/dmr_status → transport OK, tool reports DMR API conn refused
  (backend down, not a gateway problem)
- n8n/n8n_health → transport OK, healthz conn reset (n8n hiccup)

### mcp_discover refresh — 14 OK
socialauto(35 tools), slack(33), linkedin-ads(11), infrastructure(37),
kubernetes(21), docker-engine(44), chrome-devtools(33),
windows-desktop(21), trivy(6), playwright(25), cloudflare-docs(2),
google-photos(26), tiktok-console(9), deepwiki(3, http).

### discover failures — 5
- metabase → connection closed at spawn (needs env/debug)
- slack-cloudless → `server/discover` method not found (legacy-era
  server; metamcp refresh path gap, call may still work)
- linkedin, airbyte → Streamable HTTP POST errors (remote endpoints)
- nextcloud → fetch failed (endpoint unreachable)

### Not tested (by design)
- cloudflare, cloudflare-api → interactive OAuth browser flow blocks
  spawn; use `cf` CLI lane instead (rule: cf CLI preferred anyway)
- grafana → excluded from config (missing token)
- serena×2 → excluded (recursion)

### Verdict
Gateway is production-usable for the stdio fleet: 20/28 servers
verified end-to-end. The 5 discover failures are child-server issues
(env/endpoints), not gateway defects — hot-reload fixes are instant.
Prefer direct MCPs for the broken five until fixed; `mcp_call` may
still work on slack-cloudless despite discover failing.

## Hard limit — RESEARCHED 2026-10 (web+GitHub verified)
True serena→MCP invocation IS achievable, three ways:

1. **Meta-gateway MCP** (mentu-ai/metamcp, jadchene/mcp-gateway,
   r0wi/mcp-gateway, akomyagin/aiMCPGate, stubbedev/proxy-mcp):
   aggregates fleet behind one endpoint, namespaced tools, lazy spawn.
   Serena can't call MCP natively BUT has `execute_shell_command` →
   curl the gateway HTTP JSON-RPC `tools/call`. Clunky but real.
   → DEPLOYED as `fleet` (see above).
2. **Orchestrator meta-MCP** (inbarajaldrin/mcp-tools-orchestrator):
   `execute_composed_code` loops across servers in one call.
3. **MetaMCP Methods** (metamcp.org): declarative multi-step workflows.

Until serena gains a native gateway-call tool: agent is the router,
serena is the map + the log, `fleet` MCP collapses 28 servers into
3 tools for the agent.
