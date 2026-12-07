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

## Never
- Never `git push` to master (GH006) or `git reset --hard` (policy-blocked).
- Don't rebuild a DIRTY PR whose author is mid-review — comment instead.
