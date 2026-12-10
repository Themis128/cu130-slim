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

## Hard limit — RESEARCHED 2026-12-10 (web+GitHub verified)
True serena→MCP invocation IS achievable, three ways:

1. **Meta-gateway MCP** (mentu-ai/metamcp, docs.metamcp.com MetaMCP,
   jadchene/mcp-gateway, r0wi/mcp-gateway, akomyagin/aiMCPGate,
   stubbedev/proxy-mcp): aggregates the fleet behind one endpoint,
   namespaced tools (`server__tool`), lazy child spawning. Serena still
   can't call MCP tools natively BUT has `execute_shell_command` → can
   curl the gateway's HTTP JSON-RPC `tools/call` directly. Clunky but real.
2. **Orchestrator meta-MCP** (inbarajaldrin/mcp-tools-orchestrator):
   discovers all connected servers' tools, exposes `execute_composed_code`
   — agent writes one Python policy that calls tools across servers in a
   loop. Closest to "decide→call→feedback in one shot". Requires
   mcp-client host.
3. **MetaMCP Methods/V8 sandbox** (metamcp.org): bounded declarative
   multi-step "Methods" (Acquire→Normalize→Analyze) with evidence
   output — reviewed, versioned workflows instead of raw calls.

RECOMMENDED for this fleet: stand up ONE aggregator (metamcp or
jadchene/mcp-gateway) in front of the ~30 stdio/HTTP servers in
.devin/mcp_config.json, register it as a single MCP, keep serena as the
routing brain. Agent calls `fleet__<server>__<tool>` through the gateway;
serena memory keeps the route table + feedback log. Until built: agent is
the router, serena is the map + the log.
