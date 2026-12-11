# Brain-cluster PR sweep — 2026-12-11 evening

## What landed
- Meta-brain stack built by parallel agent sessions and merged: #3545 (funnel supervisor sweep), #3546 (orchestrator tick), #3547 (observability/governance), #3549 (serena ledger memory), #3552 (postgres stop_grace_period), #3554 (meta-brain-tick --model hotfix), #3555 (architecture memory).
- #3538 IG DM webhook + #3548 its coverage fix — merged.

## Still open (auto-merge armed, CI draining)
- #3542 feat/engineering-brain — Devin session fixed: (a) engineering_brain_sweep was NEVER registered in celery_app.py (include/routes/beat) — now wired, beat = timedelta(ENG_BRAIN_INTERVAL_MINUTES=30); (b) stray `stack-brain` compose service removed (build context ./stack-brain exists in NO PR — contamination from fleet-brain work); (c) +400 lines async tests → engineering_brain.py + task at 100% coverage. Head 4fe2a80b7.
- #3543 feat/meta-ops-brain — task-inbox orchestrator; mypy return-value on enqueue task id fixed by owning session (b9960d80e, `return str(task["id"])`).
- #3551 meta-brain feedback loops, #3553 fleet-brain orchestrator (rebuilt from #3544).

## CI runner incident
- 3 self-hosted runners (wsl-cu130-slim{,-2,-3}) flapped offline ~17:10-17:28 UTC; systemd units actions-runner@cu130-slim*.service stayed active, Runner.Listener reconnected on its own ("Runner reconnected / Listening for Jobs"). GitHub API showed offline transiently — re-query before assuming dead. Queue 36→20 in ~10min once all 4 runners (incl omv-cu130) online.
- Only omv-cu130 was reliably online; WSL runners live in Ubuntu-24.04 systemd --user, dirs ~/actions-runners/runner-cu130-slim*.

## Gotchas
- wsl.exe bash -lc quoting mangles $vars/heredocs — write script files via UNC then run them.
- Worktrees: ~/cu130-slim-wt-engbrain (branch engbrain-fix→pushed to feat/engineering-brain), ~/cu130-slim-wt-fleetbrain (fleetbrain-fix). metaops worktree removed after owning session fixed same mypy line.
- pytest needs main checkout .venv: ~/cu130-slim/social-automation/backend/.venv/bin/python -m pytest (conftest sets JWT env).
