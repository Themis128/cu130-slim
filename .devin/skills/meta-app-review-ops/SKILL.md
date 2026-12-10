---
name: meta-app-review-ops
description: Meta App Review submission lifecycle for developer apps — permission test-call attribution, flip detection, the submit wizard drive, and the review-window verdict watch. Use for app-review submissions, "0 of N API call" counters, App Review rejections, or permission upgrades on developers.facebook.com.
---

# Meta App Review ops

End-to-end lane for Meta App Review submissions (proven on app
1936126137016578 / submission 2047300442565813, submitted 2026-12-10).

## The counter model (the actual gate)

- Each permission needing review has a **test-call counter** on
  `developers.facebook.com/apps/{app}/test` — "N of M API call(s) required".
- Counters only count **data-bearing calls**: reads that return real records,
  and genuine write operations (create+delete cycles count). Empty reads and
  synthetic/no-op calls do NOT attribute (verified empirically).
- A counter renders **"Completed"** when satisfied — it does NOT render
  "N of M" anymore. Any watcher regex must treat absence-of-zero as done,
  not require the "Completed" string.
- Token health is the hidden dependency: calls with dead/expired tokens
  produce API errors, not counter progress. Verify the stored token mints
  real 200s before assuming attribution is failing.

## Attribution playbook (what worked)

- **Write-tests for write permissions** (e.g. comments): POST a comment on a
  proven media object, verify 201/200, DELETE it, verify 200. Repeat across
  sessions — Meta's attribution window is hours, redundancy helps.
- **Data-bearing reads for read permissions** (e.g. leadgen): hit endpoints
  that return actual records from the connected assets.
- Decrypt machinery: `app.core.security.decrypt_token` (NOT `decrypt_field`),
  async SQLAlchemy, fields `access_token_enc`/`account_id`, run scripts via
  `docker exec -i` (the `-i` flag is mandatory or stdin never attaches).
  Full recipe in serena memory `meta-app-review-1936126137016578.md`.

## Lanes (in preference order)

1. **FB browser sidecar** `http://127.0.0.1:9226` (`/debug/eval`,
   `/debug/navigate`, `/debug/click`) — local, self-healing, preferred.
   Contention guard: defer when parked on interactive non-dev surfaces.
2. **Windows debug Chrome** via cdp_relay `100.83.120.93:9229` — the
   `app_review_watch.py` lane. Probe a neutral tab before blaming the
   relay: hung renderers mimic websocket death exactly.

## CDP driving gotchas (all verified the hard way)

- **Zero-height viewport trap**: occluded/minimized Chrome gives
  `innerHeight === 0` and nothing renders. Fix per tab:
  `Emulation.setDeviceMetricsOverride {width:1280, height:900...}`.
- **readyState gate**: eval during `interactive` can wedge the renderer
  under load — wait for `complete` (~12s on Meta SPAs).
- **Strip zero-width chars** (`\u200b\u200e\u200f\ufeff`) before text matching.
- Meta accordions: real-click the section header TEXT element; there is no
  separate chevron. But see below — you may not need them at all.

## Submit mechanics (VERIFIED 2026-12-10 — supersedes older notes)

Once every required counter shows Completed, the wizard's page-level
**"Submit for review"** button enables DIRECTLY — the per-section accordions
and "must complete all steps" text are static/irrelevant. Do NOT drive the
accordions; it's a red herring that invites scrambled state.

Path: fresh tab → `app-review/submissions/?submission_id={id}&business_id={biz}`
→ wait `readyState==='complete'` → click page-level "Submit for review" →
confirm modal opens → **tick the `input[type=checkbox]` acknowledgment FIRST**
(Submit stays aria-disabled until checked) → click modal "Submit" → page
navigates to "Review in progress".

## Tools

- `scripts/app_review_watch.py` — counter flip detector (Windows CDP lane,
  cron `37 */2 * * *`). Read-only, deduped TG alerts.
- `scripts/app_review_submit.py` — flip-responder that executes the submit
  drive on the sidecar (cron `13,43 * * * *`). Currently inert:
  `~/.local/state/app-review-submit/state.json` has `terminal=submitted`.
  Re-arm by resetting state for a future submission (edit APP/SUBMISSION ids
  or parameterize first).
- `scripts/meta_review_status.py` — review-window verdict watcher (cron
  `17 9 * * *`, daily). Detects in_review → approved/rejected/action_needed
  transitions on the submissions page, alerts on change. Read-only.
- `scripts/cdpdrive.py` — shared CDP tab helper for the Windows relay lane.
- `guided-submission.md` — human/agent click-path + paste-texts for the
  per-permission wizard (use-case-texts.md, screencast demo mp4).

## Review-window watch items

- Verdict ETA ≤20 days; rejections arrive with specific reasons — feed the
  exact text back into a session; the fix cycle is automatable except
  platform-side gates.
- Meta may surface tech-provider questions during review (unverified).
- Permission-name trap: test counters and submitted permission names can
  differ (e.g. counter `pages_manage_ads` shipped as `ads_management` +
  `ads_read`). Verify the submitted grant list matches intent.

## Memory

Canonical history: serena memory `meta-app-review-1936126137016578.md`
(~/.serena/memories/ — the GLOBAL store; do NOT write to the project
.serena/memories which land-watch parks as untracked).

## Verdict watch — Graph API lane (sidecar-free)

`scripts/meta_review_graph_status.py` probes `GET /{app-id}/permissions`
with the app access token (`{app_id}|{META_APP_SECRET}` from .env) — no
browser, no contention guard needed. Only `status=live` permissions
appear, so any submitted perm flipping to live = review granted.
`--watch` polls every 30min and TG-alerts on newly-granted perms;
`--json` for cron/dashboard use. Use this as the PRIMARY verdict lane;
`meta_review_status.py` (sidecar DOM) remains for in-review/rejected/
action-needed states the Graph edge can't see.
