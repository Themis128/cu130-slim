# LinkedIn sidecar ctx-destroyed fix + ops lessons (2026-12-10)

## The fix (PR branch fix/li-sidecar-ctx-destroyed, hot-deployed)

`linkedin-browser-sidecar/server.js` `handleSendProfileMessage` + `handleConnect` ran their whole Voyager chain in ONE long `page.evaluate` — LinkedIn SPA navigation mid-flight destroys the execution context → 500 `Execution context was destroyed` even when the POST already fired (~40% of connections-nurture touches failing).

Fix shape: phased evaluates with per-phase retry (`_withCtxRetry`). Phase 1 `_resolveMember` (read-only, freely retryable); phase 2 the mutation POST. Message POST carries LinkedIn's native `originToken` (server-side dedupe — verified via web research) so a retried/ambiguous send can't double-post. Connect invites are inherently server-deduped (`CANT_RESEND_YET` — verified from live API response).

Hot-deploy: `docker cp` to dev-linkedin-browser-sidecar + restart (deploy-lock protocol). Image is stale vs repo — docker cp is the established lane.

## Ops lessons — READ BEFORE EDITING IN THIS CHECKOUT

1. **dw-auto stash lane wipes working-tree edits mid-session.** An auto-hygiene daemon created stashes `dw-auto-<epoch>` and my server.js edits vanished from the working tree mid-verification (git status clean). Recovery: the hot-deployed container copy was canonical — `docker cp dev-linkedin-browser-sidecar:/app/server.js` back into the repo. LESSON: commit work-in-progress EARLY on a branch in this repo; never leave critical edits uncommitted for a long verification tail.
2. **Endpoint path trap**: the profile-DM endpoint is `/messages/profile/send`, NOT `/api/send-profile-message` (404 otherwise). Dry-run support: `dry_run: true` exercises everything except the POST — safe smoke test against real vanities.
3. **Post-restart instability**: first minutes after sidecar restart can throw `Target page, context or browser has been closed` — transient browser re-attach, retry after health shows `browser_connected+page_ok`.
4. **Voyager identity 403s**: after the restart, `_resolveMember` hit `identity API 403` — possibly session-scoped throttling or permission wall. If it persists into tomorrow's batch, it's a session-refresh issue, NOT the ctx fix. Watch the 08:45/12:45/16:45 batch logs.
5. Killing a host-side wrapper orphans in-container python — batches must be `setsid`-detached (from earlier same-day work, memory nurture-lane-resilience-2026-12-10).

## Lane state at close

- connections-nurture batch COMPLETE for the day: 4 sent (ILIAS TASIOS, Kotsios Athanasios, Sotiris Koutsouradis, Christos Aliprantis), 1 skipped (Eirini Kampouri — the ctx-destroyed victim, retried by tomorrow's batch), 0 failed. 536 pending, hot-tier-first.
- PR #3496 (nurture-lane resilience) still needs merge/auto-merge.
- PR fix/li-sidecar-ctx-destroyed opened for the ctx fix.
