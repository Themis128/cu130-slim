# Delegation model (owner directive 2026-12-09, refined same thread)

Serena DELEGATES TASKS TO SUBAGENTS — it is the command/orchestration brain,
not the hands. Orders and analysis happen in serena; execution is delegated
to subagent tasks (child sessions / background subagents) that run the
specialist lane:
- infra mutations → a subagent driving the k3s/ssh/docker lane + skill scripts
- scans/probes → a subagent driving the specialist MCP per the routing table
- multi-unit fan-out → parallel subagents, never serial in-line execution
- serena retains: analysis, decision, memory writes, verification judgment
Findings always flow BACK into serena memories so the next delegation inherits
full context (the C2 loop). Serena never bypasses the subagent layer to do
execution inline when delegation is possible.

Purpose (owner, same thread): FASTER RESOLUTION — parallel subagents compress
wall-clock time. This does NOT override correctness-over-speed: each delegated
subagent still takes the time its task needs; the speed comes from parallelism
and specialization, never from cutting verification corners.

Model policy (owner directive 2026-12-09): use FREE models for delegated
subagent/child-session tasks. The org hit out_of_quota on 2026-12-09 — cost
rule applies to Devin ACUs the same as cloud spend.
