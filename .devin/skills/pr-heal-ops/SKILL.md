---
name: pr-heal-ops
description: Heal DIRTY/BEHIND PRs when git push from WSL is auth-broken — BEHIND via gh pr update-branch; DIRTY via clean-rebuild (push only the files the PR adds/changes on top of latest master as a new PR, close the conflicted one) or, when the diff is only manifests + pnpm-lock.yaml, via lockfile_regen_k8s.py (k8s Job re-resolves the lockfile onto the same head branch). Use when mergeStateStatus=DIRTY/BEHIND on cu130-slim or cloudless.gr PRs.
---

# PR heal ops

## Triage
`gh pr view N --json mergeStateStatus` → `BEHIND` or `DIRTY`.

## BEHIND
`gh pr update-branch N` — merges master into the branch, CI re-runs,
auto-merge resumes. Works for most PRs.

## DIRTY (lockfile-only conflicts — dependabot/pnpm) — k8s regen
`scripts/lockfile_regen_k8s.py N [N...]` — when every changed file is a
manifest (`package.json`, `pnpm-workspace.yaml`, `.npmrc`) plus
`pnpm-lock.yaml`, pushing PR files can't fix the conflict (the lockfile
itself must be *re-resolved* against the new base). The script runs a
one-shot `pnpm-regen-*` Job in the `socialauto-ops` namespace (node image,
corepack pnpm): fetch base + head tarballs from codeload, overlay the PR's
manifest changes, `pnpm install --lockfile-only`, emit the artifact through
pod logs, then contents-PUT it onto the same head branch — same-PR merge,
no rebuild needed. Requires local `kubectl` on the omv k3s context + `gh`
auth. `--dry-run` prints the overlay plan; `--no-push` saves artifacts to
`./prlocks/`. Exit 3 = not a lockfile-surface PR → fall through to
pr_rebuild.

Verified on cloudless.gr dependabot #2587-#2589 (2026-12-07): three stacked
regens, artifacts confirmed pnpm-9 format before the bot self-healed first.

## DIRTY (real conflicts) — clean rebuild
`scripts/pr_rebuild.py N` does the proven sequence:
1. `gh pr diff N` → collect changed file paths.
2. For each path, fetch the PR-branch version (`?ref=<head>`) unless identical
   to master — skip files already on master (avoids stomping merged work).
3. blobs → tree(base=master HEAD) → commit → new branch `<head>-rebuilt` →
   PR → `gh pr merge --squash --auto` → close the old PR "superseded".
4. Deleted-file PRs can't be rebuilt this way — flag them for manual merge.

Verified on PR #1354 → chore/leftover-sync-v2 (13 files, zero conflicts).

## Reland drift — closed-unmerged PR relanded on a new branch
`scripts/reland_diff.py` catches fix commits lost in a reland: a lane closes
a PR unmerged and re-opens the same work on a fresh branch, but commits
pushed to the CLOSED tip (review fixes, CI heals, regression tests) do not
carry forward. Observed 2026-12-07: #3220 → #3223 dropped all three review
fixes and re-introduced the E402 the closed tip had healed.

1. Matches each open PR against recently-closed-unmerged PRs (same author
   or normalized branch name + title-token overlap + shared changed files).
2. Per shared file: `dropped = lines(closed_tip) - lines(closed_base)
   - lines(new_head)`, then suppresses pure reformats via an alphanumeric
   blob-substring check (one-term-per-line rewraps don't flag).
3. ≥3 dropped lines → deduped advisory comment `<!-- reland-diff -->` on the
   open PR listing the closed tail commits + per-file drop counts. Never
   auto-applies — a reland may legitimately rewrite.

`--days N` (default 7) lookback, `--dry-run`, `--no-comment`, `--verbose`.
Wired as phase 3 of `pr_sweep_all.py`; exits 0 always (advisory).

## k8s ops gotchas (learned 2026-12-07)
- `resources_create_or_update` (kubernetes MCP) is a Server-Side Apply of
  the FULL manifest — a partial object or placeholder `data` WIPES the live
  resource. Fetch via `resources_get`, edit, re-apply the complete object.
- `infrastructure` MCP: `check_inventory_health` re-reads inventory.yaml
  per call but the target resolver uses the startup-loaded copy — after
  editing `/home/tbaltzakis/.local/share/infrastructure-mcp/inventory.yaml`,
  kill the `infrastructure-mcp` process (client respawns on next call).
  Use absolute kubeconfig paths (`~` does not expand).
- ConfigMap `li-scout-heal` (ns socialauto-ops) = canonical heal.py for the
  */30 CronJob; keep it synced to master's `li_scout_session_heal.py`
  (`kubectl apply`, which also refreshes `last-applied-configuration`).
  The `li-scout-creds` Secret must match the sidecar container env —
  verify by sha256 of `printenv X` (trailing newline included), never
  print values.
- The k8s pod's `_alert` no-ops (no repo mount) — the host cron is the
  alert authority; k8s and host streaks are tracked in separate state
  files (PVC vs ~/.local/state), so consecutive failures can alert
  later than expected.

## Never
- Never `git push` to master (GH006) or `git reset --hard` (policy-blocked).
- Don't rebuild a DIRTY PR whose author is mid-review — comment instead.
