---
name: meta-brain-ops
description: The meta-brain — the standing 24/7 orchestrator that closes the delegation-model loop without an open session. A cron-spawned headless Devin tick every 2h reads the serena-memory ledger (meta-brain-ledger), triages all outstanding items (actionable / waiting / human-gate / done), delegates actionable work to parallel free-model subagents on the specialist skill lanes, verifies watchers on waiting items, writes findings back to serena memories (the C2 loop), and escalates human gates to Telegram severity channels. Covers meta_brain_tick.sh (wrapper), meta_brain_tick.prompt.md (the brain), meta_brain_status.py (health), the quota circuit breaker, and the output contract. Use when asking "is the meta-brain alive", "what is the orchestrator doing", when ticks stop firing, or when adding items to the orchestrator's plate.
---

# meta-brain ops

The meta-brain is the always-on half of the delegation model (serena memory
`delegation-model`): serena memories are the C2 store, the tick session is
the reasoning brain, subagents + skill lanes are the hands. It exists so
orchestration continues when no interactive session is open.

## Position vs the in-stack brains (read before triaging)

Other "brains" exist INSIDE the docker stack: central-brain (content
decisions), ops-agent (incident first-hour), engineering-brain PR #3542
(incident exhaustion → GitHub issues), and the celery `meta_brain` merged in
PR #3545 (funnel projection/lane/watcher/publish-pipeline supervisor). PR
#3544 proposes a separate infra control-plane policy worker; before landing
it must keep a distinct task/module name because #3545 owns the
`app.worker.tasks.meta_brain` module. Those are celery workers — they die
with the stack and own incidents/infra/content only. THIS meta-brain runs
outside the stack (WSL cron + devin CLI), survives stack outages, and owns
the cross-estate outstanding-items ledger: human gates, waiting items,
watcher liveness (including the celery brains' heartbeats), and
business/platform work. The treaty section in the tick prompt keeps these
lanes non-intersecting.

## Architecture

```
cron (WSL, every 2h)               SCHEDULE
  → meta_brain_tick.sh (flock)     GUARD  quota backoff, auth evidence
    → devin --print (swe-2-1-medium, FREE)   BRAIN
        reads/writes serena memories in cu130-slim/.serena/memories/
        → background subagents     HANDS  bounded tasks on skill lanes
        → tg_alert.py              VOICE  severity-routed Telegram
  → meta_brain_status.py           SIGHT  ARMED/STALE/BACKOFF/DEAD
```

## The ledger — serena memory `meta-brain-ledger`

Single canonical outstanding-items register in the cu130-slim project
memories. Schema per item: `id`, `state` (actionable/waiting/human-gate/done),
`lane` (skill or watcher owning it), `evidence`, `last_reported` (TG dedup).
Plus `last_tick` + `tick_note` top-level. The brain owns this file — humans
and other agents may ADD items but should not rewrite state; write your own
dated memory instead and the brain will merge.

To hand the brain work: write a serena memory or edit the ledger adding an
item with `state: actionable` + a pointer to the relevant skill lane.

## Files

- `scripts/meta_brain_tick.sh` — deployed to `~/scripts/meta_brain_tick.sh`.
  flock, devin-binary resolution (newest `.devin-server` hash), positive-auth
  check, `timeout 1500`, quota circuit breaker (12h backoff file on
  out_of_quota), TG on hard failure. Cron: `23 */2 * * *`.
- `scripts/meta_brain_tick.prompt.md` — the brain's standing orders, deployed
  alongside. The wrapper prefers `~/scripts/meta_brain_tick.prompt.md` and
  falls back to the repo copy.
- `scripts/meta_brain_status.py` — health verdict ARMED / STALE / BACKOFF /
  DEAD, `--json`, `--alert` (TG #ops on real problems).

## Operating rules (inherited, absolute)

- correctness-over-speed; FREE models for all delegated tasks; FREE TIER ONLY
  on all platforms; never rotate the Meta password; never push to master
  directly; never reset-hard the shared dirty checkout.
- Human gates (passkey tap, CAPTCHA, filming, money decisions) are never
  hammered — surfaced once per state change with the ONE exact owner action.
- Max 3 delegations per tick, 20min tick budget, subagents <=12min each.

## Verification / debugging

- `python3 ~/scripts/meta_brain_status.py` — verdict first; don't conclude
  death from a missing digest (IDLE ticks are silent by design).
- Logs: `~/logs/meta-brain-tick.log`; last agent stdout:
  `~/.local/state/meta-brain/last-tick-out.txt`.
- Force a tick: `META_BRAIN_FORCE=1 bash ~/scripts/meta_brain_tick.sh`
  (flock still applies — never two brains at once).
- If `devin auth` dies in WSL: `devin auth login --force-manual-token-flow`
  one-time; the wrapper skips ticks meanwhile (no fallback lane — the brain
  IS the agent, unlike pr-agent-sweep which has lane B).

## Cost anatomy

Each tick = one local headless Devin session on a FREE model (swe-2-1-medium, verified against devin models 2026-12-12).
Subagents spawned inside inherit the free-model rule by prompt contract.
ACU consumption is the binding constraint — hence the quota breaker and the
2h cadence; do not tighten cadence without owner sign-off.
