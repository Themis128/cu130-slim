# Branch/PR consolidation sweep (2026-12-10, user directive "commit and push, address all prs and merge all branches to production branch and rebase there")

## home-ops (main @ c36aefb, all pushed)

Commit `00bd7e1` first swept the dirty tree: wsl-apt-ops skill+tool, stack-image-sync DEPLOY_DIRS fix, mcp-seed secrets fallback, runner self-kill AGENTS.md note, li-*/meta/ci watcher scripts. Runtime state files (`.li-*`, `.nbg-case-watch.json`, watcher logs/state) moved to `.gitignore` — never commit those.

All 9 remote branches merged into main:
- 7 wip/salvage branches: real merges. Notable resolutions:
  - `wip/auto-home-ops-20261129-0900`: newsletter_verify_published.sh conflict → kept main's post-11-28-split version (branch's SIDECAR_HOST variant was equivalent-but-older).
  - `salvage/unlanded-ops`: content was ALREADY landed via PR #4 (`6cdb241`) — merge is ancestry-only EXCEPT it repaired `scripts/li_archive_watch.sh`: the original landing mangled every `linkedin-browser-sidecar` container reference (`docker ps --filter name=-q`, `docker exec -i python3`, `docker cp:`) — took branch version.
  - `wip/auto-home-ops-20261207-1600`: excluded `tmp/` (37 throwaway agent scripts) + two `.bak` files from the merge; kept maintenance-window suite, phone_unlock_harvester.py, stack-image-sync `heal_created_containers()` (coexists with DEPLOY_DIRS), vhdx-compact `-Force`, win-hidden +x, LI captcha-wall serena memory.
- `rebuilt-5` + `rebuilt-6`: merged `-s ours` = RETIRED without content. rebuilt-5 would delete the AGENTS.md "MCP gates + publish-repair memory" section and swap the tiktok account UUID; rebuilt-6 would regress `cdp_eval.py` (drops documented `find` cmd), remove watchdog `resolve_critical`, add stale one-shots (pr2644-heal-watch, survey-980e-send). Branches are now ancestors of main — safe to delete on request.

## cu130-slim

`pr_sweep_all.py` run per pr-sweep-always rule: #3363/#3364/#3365 merged, #3366 retired. #3367 (branch-land-ops skill) BLOCKED w/ auto-merge armed = normal treadmill. #3368/#3369/#3373 = fresh parallel-agent PRs left to their own lanes. 14 extra remote branches belong to pr-land/branch-land tooling — do NOT hand-merge.

## Other repos

- cloudless-nextcloud: merged `docs/docker-mcp-gateway-ops-20261204` → main, pushed.
- OMV: merged `ci/self-hosted-runners` → main (38 jobs ubuntu-latest→`[self-hosted,Linux,X64,OMV]`; runner `wsl-OMV` verified online+idle). Needed `git -c user.name/user.email` one-shot ident — repo has no ident configured. `omv-reports` branch is INTENTIONAL (data branch for /omv-report command) — never merge/delete.
- cloudless.gr, omv-infrastructure, galaxy-s22-toolkit, interview-coach, devoptimizer: clean.

## Lessons

- Auto-stash `wip/auto-*` branches are snapshots of dirty state, often STALE vs main — always diff-review before merging; expect AGENTS.md/script regressions.
- `salvage/*` branches may already be landed via PR — check `git log --all --oneline -- <file>` before assuming content is missing.
- `git merge --no-commit --no-ff` + curate (git rm junk) beats cherry-picking for stash branches — preserves ancestry so branches show merged.
- Parallel agents commit during sweeps (commit `3682d61` landed mid-merge) — re-check `git status`/`git log` before claiming final state.
