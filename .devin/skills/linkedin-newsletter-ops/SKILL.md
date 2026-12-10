# LinkedIn Newsletter Ops — subscribers → CRM + publish pipeline

Owns the weekly subscriber sync and the newsletter publish path.

## Subscriber sync (`newsletter-subs-sync`, Sundays 09:15)

**No public API exists.** The sync calls the same authenticated Voyager
endpoint LinkedIn's own dashboard uses:

    GET /voyager/api/voyagerPublishingDashSeriesSubscribers
        ?q=contentSeries&seriesUrn=urn:li:fsd_contentSeries:<id>&count=50&start=N

via the **linkedin-sidecar's exported cookies** (`li_at` + `JSESSIONID` as
csrf-token). Each subscriber → name, headline, profile URL, URN.

- **Dedupe**: `LI-URN:<urn>` marker in the Espo Lead `description`
  (contains-search) + Redis set `linkedin-newsletter:synced-urns` — a
  re-run never double-creates.
- **No email**: subscribers become awareness-stage Leads with
  `source: "LinkedIn newsletter"`, `title` = headline. No outreach — they
  haven't given a contact channel.
- **Activation**: set `LINKEDIN_NEWSLETTER_SERIES_URN` in
  `deploy/socialauto-standalone/.env` (the compose env_file, not repo root).
  Until then the beat no-ops cleanly. `scripts/newsletter_urn_autoset.sh`
  (cron */15, flag `~/.cache/li-urn-autoset.done`, ops-plane watcher
  `cron-newsletter-urn-autoset-sh`) self-completes this once the sidecar
  session heals: discovers the URN, writes the env, recreates
  `social-worker-default`, fires the sync once.

## Scripts

- `scripts/find-series-urn.sh` — list your newsletter series + URNs so you
  can set the env var (opens the newsletter on the sidecar session).
- `scripts/test-sync.sh` — dry-run the sync against the live stack:
  exports sidecar cookies, fetches page 1, prints subscriber count +
  first names, makes NO CRM writes.
- `scripts/check-session.sh` — is the sidecar's LinkedIn session alive?
  (2FA-gated — if pending, approve the push first per human-gate-ops.)

## Publish path (context)

`POST /api/v1/newsletter/linkedin/issue` → `LinkedInSidecarClient.
publish_newsletter_issue` → sidecar `POST :9225/newsletter/publish`
(warm `/feed/` → `/article/new/` → ProseMirror wait ≤240s + one retry →
newsletter scope → base64 cover upload → title/body/SEO → publish or
schedule). `browser="sidecar"` forces it; default falls back to
`LinkedInNewsletterBridge` (browser-novnc :9223, persistent profile —
verified for Issue #2 on 2026-10-14, but its LinkedIn session can be
logged out independently of the sidecar's).

### Inline media + links (2026-11-24)

- **`media[]` payload field** — `[{type:"image"|"video", base64|url,
  filename}]` appended at the end of the article body via the editor's
  **"Add image or video"** toolbar dialog (hidden
  `input.media-editor-file-selector__upload-media-input`, accepts
  `image/*` + `video/*`). Flow: set file → dialog shows preview →
  **click `Next` → only then the media node lands in ProseMirror**.
  Waiting for the node before confirming deadlocks (the Nov-24 bug).
  Per-item budget 90s image / 5min video; failure reasons surface in
  `result.steps` as `media-N-failed:<reason>`; leftovers close via the
  dialog's **Dismiss** button (Escape does not close it).
- **Queued issues carry the spec in `result["_media"]`**
  (`{type, asset_id}` | `{type, base64|url, filename}`) — merge-preserved
  across publish results. `asset_id` resolves through
  `media_dedup.load_asset_bytes` at dispatch (private R2 403s anonymous
  fetches — never hand `public_url` to the sidecar).
- **`/article/new/` can redirect to the newsletter admin page** for
  members who own a newsletter — sometimes mid-edit, which used to kill
  the title-field lookup. The handler detects `/newsletters/` and clicks
  **"Create new edition"** → stable `?author=…` editor URL.
- **Anchors survive the paste path** — `<a href>` in `html_body` lands
  as `article-editor-link` with href intact; no toolbar link-drive needed.
- `scripts/newsletter_media_dryrun.py ISSUE_ID_OR_SLUG` — host-side
  dry-run of a queued issue incl. media (builds payload inside
  social-api, fires at `:9225` from host — survives api restarts;
  `--publish` for real).

### Draft-to-published orchestrator (2026-12-07)

`scripts/newsletter_pipeline.py` is the reusable Serena-authored control plane for newsletter packages. It chains the automatable steps and stops cleanly at human security gates:

1. audit the package with `linkedin-newsletter-optimizer`
2. upload media to the SocialAuto media library, cached by SHA256 in `.newsletter-pipeline-state.json`
3. enqueue idempotently through `POST /api/v1/newsletter/issues`
4. verify the LinkedIn sidecar session or transplant `li_at` from the controlled browser bridge
5. optionally run the media dry-run lane
6. dispatch and watch for `article_url`

Commands:

```bash
# Audit, upload missing media, and enqueue without duplicate slugs
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py enqueue \
  --package pipeline-assets/newsletter-java-gap --hold-hours 2

# Check or restore browser auth; exit 2 means human LinkedIn login is required
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py auth --wait-minutes 30

# Build and fire the media payload in dry-run mode; it may create a LinkedIn draft but skips publish
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py dryrun --issue ISSUE_ID

# Dispatch and watch through the SocialAuto queue
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py dispatch --issue ISSUE_ID --watch-minutes 25

# Full chain; add --dry-run-first for a preflight editor pass
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py run \
  --package pipeline-assets/newsletter-java-gap --dispatch-now --dry-run-first
```

The orchestrator never bypasses LinkedIn security. Missing `li_at`, login redirects, CAPTCHA, or checkpoint surfaces produce a `human_gate` JSON event with the noVNC URL. A human completes that lane once, then `auth` can transplant the session into the sidecar. Media upload is idempotent per package because content hashes are cached; issue enqueue is idempotent because `slug` is the database dedup key.

When WSL published-port forwarding resets connections to `:9223` or `:9225`, the orchestrator automatically falls back to `docker exec` + `curl` inside `engagement-browser` or `linkedin-browser-sidecar`, using the pinned Docker Desktop CLI when available. That fallback is only a transport to the SocialAuto-owned browser services; publishing still goes through the SocialAuto newsletter queue.

### Direct-sidecar bypass (engine-bounce survival)

`scripts/newsletter_publish_direct.sh` assembles the payload inside
social-api with app modules (`blog_articles.get_published_article` +
`newsletter_cover.render_newsletter_cover`), writes it to
`/app/uploads/newsletter_payload.json` (bind-mounted → host), then fires
a **detached host curl** straight at `http://<sidecar-ip>:9225/
newsletter/publish` with `--max-time 1500`. Survives social-api
restarts; only a full engine bounce kills it. Use when the API path
keeps 502ing to `ReadTimeout`/`RemoteProtocolError` while the sidecar
itself is healthy.

`scripts/newsletter_publish_autopilot.sh` wraps that in an
unattended retry loop that runs on the **WSL host** (survives engine
bounces that kill in-container callers): engine-down →
`wsl-docker-doctor fix` → wait for api+sidecar healthy → warm feed →
direct publish → poll result → definitive success exits 0, failures
cooldown+retry until `--deadline-min` (default 180). flock-guarded;
status in `~/logs/newsletter_autopilot.status.json`. Launch:

    setsid nohup .devin/skills/linkedin-newsletter-ops/scripts/newsletter_publish_autopilot.sh \
      > ~/logs/newsletter_autopilot.nohup 2>&1 &

### Sidecar code deployment gap (2026-12-08)

`linkedin-browser-sidecar/server.js` is baked into the image; the running
container only matches the repo after a manual `docker cp` + restart
(hot-copy). A `docker compose up --force-recreate` or image pull silently
reverts to the baked copy — re-verify
`docker exec dev-linkedin-browser-sidecar sha256sum /app/server.js` against the
checkout after any recreate, and land sidecar fixes on master so the next
image build carries them.

Publish-path throttle classification (2026-12-08): LinkedIn answers some
429/403 shells as `net::ERR_HTTP_RESPONSE_CODE_FAILURE` (chrome-error page,
no response object). `navigate()` and the newsletter publish flow now
detect that/throttle text, `tripRateLimit(..., 1h)` and throw the standard
`circuit open until <ts>` error so `record_publish_failure` self-schedules
the issue past the cooldown instead of failing it. `newsletter_recover.py`
now also resets `attempts`/`claimed_at` on manual requeue — a terminal
`failed` row with `attempts >= 3` would otherwise re-fail on the next
generic error.

### Issue recovery (`newsletter_recover.py`, 2026-11-24)

One command for a `failed`/stuck issue — classifies `last_error`, probes
the sidecar `/health` (never navigates, so it can't deepen a real
restriction), clears expired/`--clear-circuit` circuits, optionally
credential-relogins (`--relogin` for `session_dead` circuits — pushes a
2FA approval to the phone), requeues via SQL (`status=queued,
scheduled_for=now`), fires the celery dispatch, and `--watch`es to a
verdict:

    python3 newsletter_recover.py ISSUE_SLUG --watch 900

## Failure modes

- `session dead` → sidecar lost its cookies; re-auth (2FA) then re-export.
- `circuit open until <ts> (redirect_loop)` → **classified since
  2026-11-24**: the recovery nav's landing page tells transient loop
  (session alive → retryable error, NO trip) from dead session
  (`redirect_loop_session_dead`, full 6h — the hourly session healer
  auto-runs `/login` on this reason) from ambiguous (`redirect_loop`,
  short `LINKEDIN_REDIRECT_LOOP_COOLDOWN_MS`, default 1h). Check
  `GET :9225/health` → `rate_limit_reason`; never clear a live circuit
  blindly — a real restriction re-trips on the next navigation.
- Issue `failed` after 3 fast `circuit open` rejects → was permanent;
  `record_publish_failure` now parses the circuit `until` and
  reschedules just past it (bounded by `MAX_CIRCUIT_WAIT_ATTEMPTS=8`).
- `data-test-modal-id="article-editor-media-editor-dismiss-confirmation"
  ... intercepts pointer events` on the publish/Next click → an
  un-dismissed media editor re-arms a discard-confirm on navigation.
  Fixed in the sidecar by `dismissMediaEditorBlockers()` (clear overlay
  → click → retry once); if it recurs, look for a NEW modal id in the
  playwright call log.
- `Browser busy with <x> session` (bridge fallback) → shared
  browser-novnc contention — transient; the retry/backoff covers it.
- 403 on voyager → `rw_organization_admin` or member-role gap; or LinkedIn
  changed the endpoint shape — check `parse_subscriber` keys.
- Empty list → wrong `seriesUrn`, or the newsletter has zero subs.

### 2026-11-11 battle-test additions

- **`article_slug` resolves but body is empty** → R2 article JSON stores
  `html`/`content`, NOT `contentMarkdown`; `newsletter.py` only read
  `contentMarkdown` → sidecar got `html_body or text_body is required`.
  Fixed: prefer `article["html"]`, fall back to markdown→html of
  `contentMarkdown|content`. Verify slug resolution with
  `blog_articles.get_published_article(slug)` before blaming the sidecar.
- **Sidecar `ReadTimeout` at ~420s** → cold editor mount + fill + publish
  legitimately takes 10–18 min; `LinkedInSidecarClient` timeout raised
  420→900s. The sidecar keeps working after the client disconnects — a
  502 does NOT mean nothing published; always verify on LinkedIn before
  retrying (duplicate issue risk).
- **`article editor did not mount` / splash-loop** → warm the sidecar
  first (`POST :9225/debug/navigate {"url":".../feed/"}`, poll `/health`
  until `page_ok:true`), THEN fire publish. Cold-start inside the
  publish budget wastes the 240s editor wait on browser boot.
- **Docker/WSL engine bounces every ~10–20 min** (docker-recovery cron +
  vsock degradation) kill in-flight API requests → use the direct-sidecar
  script; run `wsl-docker-doctor fix` between attempts.
- **pr-land-watch merge treadmill restarts api+workers+beat** on every
  landed PR and `git pull`s the tree — uncommitted `app/` edits can be
  wiped mid-session (it now declines when modifications are <30min old,
  but older dirty files still get reset). Land backend fixes via PR
  promptly; check `git status` + `grep` your edits before retrying.
- **Verification surfaces** (sidecar `/debug/eval` needs `expr` wrapped
  so it `return`s a value; `/debug/eval` 500s while the page navigates —
  retry):
  - Newsletter manager: `/mynetwork/network-manager/newsletters/` lists
    "The Cloudless Build Log · Author — N subscribers" + series URL
    `/newsletters/the-cloudless-build-log-<id>/`.
  - Drafts count on `/in/<slug>/recent-activity/all/` — unchanged count
    after failed attempts means nothing was saved as draft.
  - `/article/manage/drafts/` = the draft manager.
  - Do NOT navigate the sidecar page while a publish is in-flight —
    `page.goto` aborts the handler's evaluate calls and can kill the run.

## Publish failure-class toolkit (validated 2026-12-09)

Fourteen failed attempts on one issue resolved into exactly three root
causes — never debug outside this list first:

| Symptom | Root cause | Fix |
|---|---|---|
| `Could not locate the title field` / `Could not find the Next/publish button` at random stages | Host memory pressure kills renderers mid-flow | `scripts/publish_memory_gate.sh open` before firing |
| noVNC "failed to connect" / empty RFB banner | Xvfb zombie (pgrep alive, display dead) | `scripts/xvfb_repair.sh` |
| `logged_in:false` after li_at injection, `device_approval` that never reaches the phone | li_at is fingerprint-bound; reCAPTCHA wall misclassified as device approval | Manual noVNC login once — session persists in `/data/chrome-profile` across restarts |

**`scripts/newsletter_diag_fire.sh <issue-uuid>`** — the full chain:
xvfb repair → session check → memory gate open → clear circuit → requeue →
fire → watch until `article_url` or failure. On failure, `last_error` carries
the step trace `[steps: newsletter-scope>cover>title>… @ url]` — read it
before theorizing. Every blind probe against a 429 wall extends the throttle.

Memory-gate strategy (serena directive 2026-12-09): reserve resources
proactively around publish windows — pause `ollama` + `tiktok-browser-sidecar`
(~1.4 GB), verify 1500 MB floor, restore after. Floor miss = warn, not block.

## Shared-tab hijack + flow mutex (validated 2026-12-10, PR #3515)

The decisive failure class of the day: publishes died at media-2/3 and at
the final Publish button with URLs like `/in/<prospect>/recent-activity/all/`,
`/feed/`, `/messaging/` — NOT LinkedIn drift. Other lanes
(`warm_linkedin_prospects` per-prospect `/debug/navigate`, every
`GET /session` health probe) navigated the sidecar's single shared tab
mid-flow. Fix shipped: `flowInFlight` + `withFlow` route wrappers +
middleware that 409s every non-readonly endpoint during a flow;
`GET /session` degrades to a cookie check. Full runbook + failure table:
`linkedin-article-ops` SKILL.md. Companion "Create post modal" details
(Quill `.ql-editor`, `.share-actions__primary-action`) are handled in the
handler — the Next button opens it in-place, it does not always navigate.

Ops notes: stale `publishing` rows after a worker restart need the Redis
lock `newsletter:issue-dispatch:lock` deleted + row reset (see
linkedin-article-ops table). `article_verify.py` (linkedin-article-ops)
confirms publish by DB row AND live URL 200 — `published` rows can lag.
