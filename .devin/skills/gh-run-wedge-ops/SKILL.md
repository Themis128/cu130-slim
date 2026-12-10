# gh-run-wedge-ops

Detect and heal **wedged GitHub Actions runs** — jobs stuck `in_progress`
far beyond their normal duration because the runner vanished mid-step or
the step deadlocked, so `cancel` silently no-ops and `gh run rerun`
refuses with a misleading error.

Observed live 2026-12-01 on cu130-slim PR #2962: `integration-test`'s
"Run backend integration tests" step ran 45+ min (normal ~1–12 min),
`POST .../cancel` was accepted but never processed, `gh run rerun`
returned "cannot be rerun; its workflow file may be broken", and the job
logs endpoint returned `BlobNotFound` — the runner-vanished signature.

## Tool

```bash
python3 .devin/skills/gh-run-wedge-ops/scripts/gh_wedge.py detect <run_id>
python3 .devin/skills/gh-run-wedge-ops/scripts/gh_wedge.py heal <run_id> --pr <N>
python3 .devin/skills/gh-run-wedge-ops/scripts/gh_wedge.py watch <pr> --minutes 60
```

- `detect` — classifies a run: `completed/*`, `running step_age=Nm`,
  `WEDGED step_age=Nm logs_blob_gone=true`, or `in_progress/no-active-step`.
- `heal` — the escalation ladder below, with waits built in.
- `watch` — polls a PR's checks each minute; prints `FAIL`/`WEDGED` lines
  and exits on merge, first failure, or window expiry.

## The wedge signatures

1. **Step age ≫ normal.** Compare the in-progress step's `started_at`
   against recent successful runs of the same workflow
   (`gh api repos/{o}/{r}/actions/workflows/{id}/runs?status=completed`).
   >3× the median ⇒ suspect. cu130-slim `integration-test` backend step
   normally finishes in ~1–12 min.
2. **`BlobNotFound` on logs.** `gh api repos/{o}/{r}/actions/jobs/{job_id}/logs`
   (or `/runs/{id}/logs`) returning `BlobNotFound`/404 while the job is
   still `in_progress` = the runner died before uploading — the job will
   never produce output (onnx-genai#2256 documents the same signature).
3. **Cancel accepted but ignored.** `POST .../cancel` returns 202/`{}`
   yet `status` stays `in_progress` for >5 min. GitHub's documented
   cancel path SIGINTs the step process, waits 7.5 s, SIGTERMs, waits
   2.5 s, then kills the tree — a dead runner never answers any of it.

## The escalation ladder (in order)

1. `POST /repos/{o}/{r}/actions/runs/{run_id}/cancel` — normal path.
   Give it ~3–5 min; `if: always()` conditions can legitimately keep a
   job alive (GitHub docs), so check the workflow for unconditional
   steps before declaring a wedge.
2. `POST /repos/{o}/{r}/actions/runs/{run_id}/force-cancel` — bypasses
   `if` conditions (GitHub changelog 2023-09-21). Accepted (`{}`) but
   the run can STILL stay `in_progress` when the runner itself is dead —
   the server has nothing to signal.
3. **Retrigger on a new head.** `gh run rerun` refuses while the run is
   in progress (cli/cli#9221 — the "workflow file may be broken" text is
   a hardcoded 403 wrapper; the real reason is "already running"). The
   clean unblock: `git commit --allow-empty -m "ci: retrigger" && git
   push`. PR checks bind to the head SHA, so the wedged run on the old
   SHA stops mattering — no need to wait for GitHub to reap it.
   Alternative for `pull_request` workflows: close + reopen the PR
   (fires `reopened`); only works if the workflow's `types:` includes it.
4. **Last resort:** GitHub Support — a stuck run can keep blocking
   later runs in the same `concurrency` group (actions/runner#3872).

## Rerun permissions gap (2026-12-10)

`GH_TOKEN`/`~/.git-credentials` lacks `actions:write` —
`POST .../rerun-failed` 404s even on completed runs. Working rerun lanes:

- `mcp-docker` toolbox `actions_run_trigger` (`rerun_failed_jobs`) — has
  proper actions:write; returns 403 "already running" while the run is
  still in progress, so only fire AFTER the run completes.
- `gh run rerun --failed` when the token DOES have scope (cloud agents
  with fuller tokens).
- The retrigger-on-new-head ladder above — always works, no scope needed.

## Facts that save time

- A cancelled-then-rerun attempt returns HTTP 409 "Cannot cancel a
  workflow re-run that has not yet queued" — don't confuse with a fresh
  run id.
- `gh pr checks` reflects the **head SHA only** — a wedged run on an
  older commit does not block merge once a new head is pushed.
- Don't cancel a run that is merely slow-but-alive: check the step list
  first (`gh api .../jobs` → `.steps[] | select(.status=="in_progress")`)
  and its `started_at`.
- Image-build/scan jobs (`build-and-push`, `Trivy`, `Generate SBOM`) are
  the long pole after `test` — a "pending" list dominated by them is
  normal, not a wedge.
