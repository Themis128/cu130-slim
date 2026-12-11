# Meta-brain — the standing orchestrator BUILT 2026-12-11 (PR #3546)

The delegation-model loop is now closed WITHOUT an open interactive session.
Distinct from the in-stack celery brains (engineering-brain PR #3542 incidents,
infra meta_brain PR #3544 wake/sleep advise) — this one runs OUTSIDE the stack
and owns the cross-estate outstanding-items ledger.

## Architecture

```
schtasks MetaBrainTick (Win11, every 2h at :23, pythonw hidden)
  → C:\Users\tbaltzakis\scripts\meta_brain_tick_win.py   GUARD
      lockfile / quota backoff 12h / positive devin-auth / 25min timeout
  → devin --print --prompt-file meta_brain_tick.prompt.md  BRAIN
      model swe-2-1-medium (FREE), --permission-mode smart
      cwd = C:\Users\tbaltzakis\cu130-slim (Windows checkout)
      → serena memories = C2 store (meta-brain-ledger is canonical)
      → parallel subagents on specialist skill lanes = HANDS
      → tg_alert.py via wsl.exe lane = VOICE
```

## Why Windows-native (critical infra fact)

WSL can NOT reach server.codeium.com (the devin CLI control plane,
34.36.6.198) — TCP blackholes while api.devin.ai/app.devin.ai/github.com all
work and Windows reaches server.codeium.com in 0.26s. Data-plane issue
(suspected PMTU/tailnet class, NOT dns). So the devin CLI is dead in WSL for
now and the tick runs on Windows per the Win11-first directive, reaching the
estate through wsl.exe. The WSL cron lane exists in the repo as backup but is
disarmed (crontab entry removed 2026-12-11); re-arm only if WSL→server.codeium.com
connectivity is restored (test: curl -s -o /dev/null -w '%{http_code}'
https://server.codeium.com/ from WSL — expect non-000).

## The ledger

serena memory `meta-brain-ledger` in the MAIN WSL checkout
~/cu130-slim/.serena/memories/ — git-tracked markdown. Seeded 2026-12-11 with
12 items compiled from the Dec-10 gate sweep. Schema: id / state
(actionable|waiting|human-gate|done) / lane / evidence / last_reported.
The brain owns state transitions; humans add items via dated memories or
direct ledger edits.

## Gotchas burned in

- Inline `--print "$(cat prompt)"` dies on Windows: "The command line is too
  long" (8k cmdline limit) — must use `--prompt-file`.
- Permission mode is `smart`: safe ops auto-run, mutating git/installs/dotenv
  access fail-closed in non-interactive mode → brain must escalate, which is
  the correct treaty behavior. If legit lanes starve, add permission allow
  rules rather than switching to bypass.
- Manual test spawn needs schtasks /run (or setsid in WSL) — nohup children
  of wsl.exe --exec die with the launcher session.
- Serena project fuzzy-matching can land in a cu130-slim WORKTREE — canonical
  memory store is the main checkout; prompt instructs reading the files
  directly when in doubt. .serena/memories is git-TRACKED in this repo (not
  gitignored) — memory writes are commits-visible.
- Quota: out_of_quota arms a 12h backoff file; ACU cost rule applied to the
  brain itself (free model only).

## Verification

- First live tick fired via schtasks 2026-12-11 ~16:55 UTC.
- Health: python3 C:\Users\tbaltzakis\scripts\meta_brain_tick_win.py has no
  status mode — use repo meta_brain_status.py logic or read
  C:\Users\tbaltzakis\logs\meta-brain-tick.log +
  .local\state\meta-brain\last-tick-out.txt. (status tool port to Windows =
  open follow-up)

## Validation closeout (2026-12-11 17:45 UTC, second build session)

First real end-to-end tick VERIFIED working: node-direct lane spawns,
brain reads the WSL ledger, narrates triage (found four actionable items),
executes wsl/bash tools live. permission-mode must be DANGEROUS headless —
smart-mode confirmation gates can never be answered non-interactively, the
brain otherwise runs neutered (observed: rejected-tool warnings, orphan
probe tick did nothing useful in 10min).

Failure modes fixed in the rewrite (live in ~/scripts + master):
cmd-shim 8191-char ceiling, pipe-inheritance EOF hang, conhost flash,
tree-kill timeout. NOTE: --model validation FETCHES the model list —
network-unreachable control plane presents as 'Unknown model'/rc=1, which
is why the WSL lane can never work (server.codeium.com blackholed).

OPEN BUG: duplicate concurrent ticks observed (17:31/17:34/17:36/17:38) —
task XML is correct (PT2H, IgnoreNew, direct pythonw action) so the extra
fires were manual test fires (mine + probably the fleet session working
PRs #3554/#3555 on the same lane). The lockfile did NOT prevent overlap —
investigate whether lock check has a hole when instances fire seconds
apart. Low stakes: a duplicated triage pass is read-mostly.

Deployment: schtasks MetaBrainTick (PT2H, PT40M exec limit), wrapper
C:\Users\tbaltzakis\scripts\meta_brain_tick_win.py, state+output under
~/.local/state/meta-brain/, log ~/logs/meta-brain-tick.log.


## 2026-12-11 late — serena routing wiring + prompt-sync guard (PRs #3567, #3569)

ROUTING FIX: the tick prompt never referenced the mcp-orchestration-playbook
route table, so delegations improvised lanes. Fixed in PR #3567 (merged):
- Orient step reads the playbook every tick.
- Every delegation must name BOTH skill lane AND exact tool/MCP surface from
  the table; dead lanes and denied tools (perplexity/corridor/contentsquare/
  windsor-ai — permission-blocked paid connectors) are forbidden; a missing
  route is a tooling-gap ledger item, not license to improvise.
- Feedback contract: subagent reports feed dated corrections back into the
  playbook during writeback — the table self-corrects.

SYNC GUARD: both tick wrappers prefer ~/scripts/meta_brain_tick.prompt.md
over the repo copy, and the deployed copies had rotted (the WSL copy even
lacked #3562's slot arbitration). meta_brain_prompt_sync.sh (repo, PR #3569)
mirrors canonical repo prompt -> WSL ~/scripts + Windows ~/scripts copies;
cron `18 */2 * * *` fires minutes before the :23/:25 ticks. Deployed and
verified byte-identical 20:36 UTC. If the prompt ever seems ignored by
ticks, check ~/logs/meta-brain-prompt-sync.log first.

WRAPPER DIVERGENCE (RESOLVED 21:31 UTC): the parallel session's work was
PR #3568 (timeout 1500->2400 — borderline ticks were killed at exactly
25min), which landed in master; the deployed Windows copy was a stale
intermediate generation. Reconciled deployed = master, syntax-verified.
The sync guard was then extended (PR #3576) to cover BOTH wrappers in
addition to the prompt — its first run immediately caught the WSL
meta_brain_tick.sh out of sync too. All four deployed copies now
byte-identical to canonical. Lesson: ANY file the wrappers read from
~/scripts instead of the repo path is a rot candidate — the syncer is
the single reconciliation point; extend it when new deployed copies
appear.
