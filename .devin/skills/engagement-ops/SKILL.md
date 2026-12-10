# engagement-ops

Operate the autonomous outbound engagement engine (likes/comments/reposts
on connections' posts — the 5x/3x/1x algorithmic-multiplier system).

**Strategy first**: `LINKEDIN_STRATEGY.md` (same dir) — ICP targeting,
author watchlist rationale, member-vs-org voice split, full-lane map,
funnel flow, measurement. Read before changing engagement behavior.

## Architecture

```
engagement_candidates  ← ingestors (X API · LinkedIn sidecar · Threads)
        ↓ score_candidate()  — freshness decay, connection/CRM weight,
        ↓                     reciprocity tier, sentiment kill-switch
engagement_actions     ← queue_engagement() — jitter 143-412s, daily caps
        ↓ dispatch_engagements (*/15 beat)
        ├─ like            → auto-act via platform actor
        └─ comment/repost  → DMR 3C draft → pending_human_gate
        ↕ update_connection_tiers (daily 06:30) — closes the loop
```

Files: `services/engagement.py`, `models/engagement.py`,
`services/engagement_actors/{x,threads,linkedin}_actor.py`,
`worker/tasks/engagement{,_ingest,_ingest_li,_tiers}.py`.

## Platform reality

| Platform | Feed read | Engage write | Path |
|---|---|---|---|
| LinkedIn | sidecar → in-session Voyager `/feed/updatesV2` JSON (2026-11-23; DOM scrape dead — obfuscated markup) | post-permalink UI click (voyager reactions endpoint 400s — verified) | `engagement_ingest_li` + `linkedin_actor` |
| LinkedIn (2nd lane) | `linkedin_feed.list_posts` REST on `LINKEDIN_ENGAGE_AUTHORS` orgs/persons | `linkedin_feed.react`/`comment` REST — **no sidecar, works during sidecar cooldowns** | `engage_linkedin_watchlist` beat */45m |
| X | **disabled — free tier is write-only, no feed read** | posting API only; engagement ingest remains disabled by owner directive | no `like.write` re-auth |
| Threads | own-threads only (API limit) | reply OK | `threads_actor` |
| Instagram | ingest only (no text) | all acts → phone app ADB (Meta mobile-apps-only HARD RULE below) — `instagram-engagement` skill: `ig_phone_engage.py` | `engagement_ingest_ig` + `phone-app-ig` lane |
| Facebook | group feed ingest | comments → human gate; **all acts → phone app ADB (Meta mobile-apps-only HARD RULE below)** | `engagement_ingest_fb` + `fb_actor` / `phone-app-fb` lane |
| TikTok | tag-feed ingest (textless) | likes only — comment capped off | `engagement_ingest_tt` + `tiktok_actor` |

## Quality gates (2026-11-23 tuning)

- `ENGAGE_MIN_SCORE` (compose env, default 55): SEO floor for inbound target
  posts. Was 80 — rejected ~100% of real posts (casual posts score 50-78).
- Textless posts (video/image-only) skip the SEO gate but are capped at
  `like` — a 3C comment can't be grounded without post text.
- LI ingest filters: sponsored/promoted, company/group containers, own
  posts, post_id dedup, lone-surrogate strip (asyncpg rejects them).
- Stale `scored=true` candidates are never re-evaluated — reset
  `scored=false` for candidates without actions to re-queue under new rules.
- Groundedness gate (2026-11-28, `services/engagement_grounding.py`):
  drafts are rejected when they contain canned phrases (the old prompt's
  copyable "5s teardown in your pinned post nails this" hook is gone from
  `build_3c_prompt`), reference pinned media no ingestor provides,
  invent numbers/percentages/durations/entities absent from the post
  text, or make unsourced "in my experience / studies show" claims.
  Failing drafts retry once, then the action parks as `skipped` with
  `meta_data.skip_reason` + `rejected_draft` for audit. The same check
  re-runs in dispatch and inside `linkedin_actor` before posting.
- `normalize_llm_comment` unwraps `{"comment": ...}` JSON / code-fence /
  `Comment:`-label LLM output before it is stored or posted.
- `comment_style_check` (engagement_grounding.py) gates *voice*, not
  facts — rejects em/en dashes + canned openers ("I love", "Great point",
  "Spot on", "This resonates", "Well said", "magic happens", …). Runs in
  the draft retry loop, `_preflight_comment`, and `linkedin_actor`'s
  `_guard_comment` — no lane can post slop (LinkedIn demotes auto-comment
  style since Feb-2026; 2026-11-28 incident: three JSON-wrapped slop
  drafts reached live comments pre-guard, deleted via the lane below).

## Deleting our own LinkedIn comments (verified 2026-12-01)

- **Canonical lane: `/in/<me>/recent-activity/comments/` on the sidecar.**
  Post permalinks redirect-loop; `GET /rest/socialActions/{urn}/comments`
  403s. The activity page renders every own comment inline with a
  `View more options for <name>’ comment` menu (typographic `’` — match
  on `View more options for`, never the apostrophe).
- `/debug/eval` wraps `expr` in an async fn body — needs an explicit
  `return`; `await` works.
- Synthetic `.click()` is ignored on dropdown items — dispatch
  `pointerdown→mousedown→pointerup→mouseup→click` MouseEvents. Delete on
  this surface is **instant, no confirm dialog** — verify by recounting
  comment text, not by waiting for a modal.
- The comments tab re-renders a comment under multiple card groups — the
  same text appears 2-5×; recount body text, don't count menu buttons.

## Human gates

- Comments + reposts always `pending_human_gate` — approve before act.
- `COMMENT_REQUIRE_APPROVAL` (default **true**) makes the human gate
  non-bypassable: `AUTONOMY_LEVEL` 2/3 can never auto-approve or dispatch
  comment/repost/duet_flag rows — only likes stay automatic. The approve
  API stamps `meta_data.approved_via="human"`; dispatch refuses gated
  actions without it. To restore auto-posting set
  `COMMENT_REQUIRE_APPROVAL=false` plus `AUTONOMY_LEVEL=2` or `3`.
- Sentiment kill-switch (job loss, health, grief) — auto-skip, no override.
- Sidecar `rate_limited` — tasks skip cleanly; never force.

## Beat schedule (already automated on master)

- `engagement-dispatch` */10min — drains approved/pending actions via actors
- ingestors hourly staggered: x :45, ig :35, tt :15/:45, fb :0/:30, li :20
- `engagement-autoapprove` */10min (AUTONOMY_LEVEL gate), `engagement-tiers` daily 07:30, `engagement-archive` daily 04:10
- `LINKEDIN_SCRAPE_PAUSED=true` still pauses LI *write-ish* lanes (messenger, invites, newsletter, session checks) but NOT the read-only voyager ingest (unpaused 2026-11-23)
- `engagement_sweep.py` = manual/on-demand full pass; use it to force a run now
- **groupPost candidates are sidecar-only** (2026-11-29): ~99% of voyager-ingested LI candidates carry `urn:li:groupPost:`/`activity:` URNs the official REST reactions/comments API rejects (422 — allowed: activity/comment/share/ugcPost). API-incapable candidates wait for the sidecar permalink lane; `linkedin_actor._api_comment` falls back to the sidecar on URN-type refusals (PR #2851) instead of skip-killing the action.
- **Sidecar `rate_limited` cooldown gates the sidecar lanes** — ingest needs the sidecar browser. The watchlist worker's `_warmup_factor()` returns 0.0 while the circuit cools (post-restriction ramp: 10 member reactions/day, 3 comments/day, 3 org reactions/day, 72h max age) — but that gate lives ONLY in `linkedin_engagement.py`; direct `linkedin_feed.react`/`comment` service calls bypass it (verified 2026-11-29: reactions landed mid-cooldown).
- **`rate_limited` that survives its cooldown = dead `li_at`, not a longer block** (verified 2026-11-29): the stale/flagged `li_at` in storage state makes every `/feed/` nav redirect-loop forever (server.js:205) — each probe re-arms the circuit. If a post-expiry probe returns `SESSION_ERROR logged_in:false`, don't wait for another cooldown — re-login: `POST /login/start` (creds from container env; body needs `username`/`password`, env isn't auto-read) then `/login/verify` only if a pin page appears (SMS to account phone). Healed with zero 2FA on 2026-11-29.

## Ops scripts

- `scripts/engagement-status.sh` — pending/dispatched/acted/failed counts + cooldown state
- `scripts/li_engagement_ledger.sh` — LinkedIn watchlist act ledger (24h/7d/today by action). Journals live in `analytics_events` (`event_type='linkedin_engagement'`, `meta_data->>'action'` = reaction|comment|org_reaction) — NOT `engagement_actions`; querying the wrong table caused a false "lane dead" diagnosis on 2026-12-10.
- `scripts/engagement_sweep.py` — one-shot full engagement pass: fires every platform ingestor (X/LI/IG/TT/FB) + `dispatch_engagements` through Celery on `social-worker-default`, then prints the candidate/action ledger. `--wait N` polls the ledger; `--ingest-only` skips dispatch. Sidecar/browser failures surface as failed/skipped actions — never retried blindly.
- comment-draft approval goes through the content API (`action=approve` on the draft endpoint) — no dedicated script

## Meta engagement = MOBILE APPS ONLY (owner directive 2026-11-29)

**HARD RULE: all Meta-platform engagement acts (Facebook, Instagram,
Threads — likes, comments, reactions, follows) run ONLY through the
mobile apps on the Galaxy S22+ via ADB/uiautomator2. Never browsers,
never the Graph API, never sidecars for engagement acts.** The
desktop/web lanes are dead anyway — Meta's 2026-11-29 password change
invalidated every FB/IG token + sidecar session (OAuthException 190/460).
Even after re-auth, engagement stays on the phone apps.

Live lane = Galaxy S22+ FB app via ADB uiautomator2
(`100.84.31.85:35129`, `phone-access`/`phone-ui-automation` skills).
Automated driver: `facebook-engagement/scripts/fb_phone_engage.py`
(`--serial`, `--max-seconds`, `--dry`) — scrolls the feed, detects
organic posts (skips "Ad•Shared with"), double-tap likes with
"Reacted: Like" verification, comments via `set_text` (raw
`input text` truncates at spaces — use word-by-word + KEYCODE_SPACE
fallback). Runs in whatever identity context the app is in — switch
personal ↔ cloudless.gr Page via Menu → profile switcher.

- **Like**: tap the `Like button` action node (feed cards AND post
  detail, both identities) → confirm `content-desc` contains
  `Reacted: Like` (substring match — full desc is "Reacted: Like,
  change reaction"). Double-tap on `Photo`/`Image` media is fallback
  only — in Page context it opens the post viewer instead of liking.
  Ads show "Ad•Shared with" — skip them. Text-only posts: tap `React`
  button → reaction bar → but its `Like` node navigates to a profile
  instead of reacting — prefer double-tap on media posts.
- **Comment**: tap `Comment` → `AutoCompleteTextView` field →
  **`adb shell input text` TRUNCATES AT SPACES** — type word-by-word
  with `input text "word"` + `input keyevent KEYCODE_SPACE` between
  words → `Send` button (~[955,1207][1069,1321]).
- Delete own comment: long-press comment text → `Delete` → confirm
  `DELETE` dialog.
- Reels: like button is a side-rail toggle, single-tap flips state —
  verify `Reacted:` before moving on.
- Pacing: 10-20s between acts, scroll between posts, never burst.

## Common fixes

- `403 like` → re-auth X (scope list now includes like.write).
- `402 timeline` → X free tier can't read feeds — sidecar path needed.
- LI `no_session` → re-login at localhost:6080/vnc.html.
