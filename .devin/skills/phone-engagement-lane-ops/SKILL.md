# phone-engagement-lane-ops

Operate the phone-ADB / Windows-PWA engagement lanes — the surface that
performs the acts platform APIs cannot (Meta mobile-apps-only rule,
TikTok likes/follows/comments) — and the **act recorder** that makes
those acts visible to the central brain, analytics and the 7d engagement
stats.

Use when: a lane stops acting, acts stop appearing in
`engagement_actions`, a new lane is added, FB/Threads/TikTok/IG
engagement looks dead in reports, or the brain under-scores a channel
that is actually active.

## Architecture

```
cron (hourly, per-lane minute)
  -> engagement_daily_vary.py <lane>     (~/scripts — host-only, NOT tracked)
       rotating slot: lane runs only on today's md5-seeded hours, window 08-22
  -> <lane>_pass.sh wrapper              (flock-guarded, .devin/skills/<platform>-engagement/scripts/)
       PWA-first (threads/tiktok) or phone-ADB, serial autodetect
  -> act lines in ~/logs/<lane>.log      ("like: @x", "follow: @x", "like -> OK")
  -> engagement_act_recorder.py          (.devin/skills/engagement-ops/scripts/)
       parses the pass's log slice -> INSERT engagement_actions (status='acted',
       meta source=phone-pwa-lane, lane tagged)
```

**If acts happen but rows don't appear, the brain is blind — check the
recorder wiring before assuming the lane is dead.** (2026-12-12: threads
acted daily for weeks with ZERO rows; the brain scored it dead.)

## Lanes (2026-12-12 state)

| lane | surface | cadence | constraint |
|---|---|---|---|
| tiktok-pwa-engage | Win11 TikTok PWA (UIA) | 3x/day | main lane; moves real cursor — idle hours |
| tiktok-engage-pass | phone-ADB | 1x/day | backup; intermittent rc=4 search flakiness, self-retries |
| threads-engage-pass | Threads PWA first, phone fallback | 1x/day | replies gated off pending composer verification |
| ig-engage-pass | phone-ADB | 1x/day | likes + follow-backs |
| fb-engage-pass | phone-ADB | 1x/day minute :53 | **STRICTLY likes-only** — `--comments 0` hardwired (PR #3347 compliance: comments stay off until per-post grounded). Re-enabled owner directive 2026-12-12, superseding the 2026-12-09 revert |

## Tool — is the equation counting?

```bash
python3 .devin/skills/phone-engagement-lane-ops/scripts/engagement_lane_status.py [--days 7]
```

One table: per-lane recorded acts + engine acts + cron/dispatcher
registration + last pass rc. Ends with `WARNING zero-visibility lanes`
for any lane with neither recorded nor engine acts. Run this BEFORE
diagnosing any "platform X looks dead" report, and after any wiring change.

## Wiring a NEW lane (the contract)

1. The engager must print one line per act: `like: @author`,
   `follow: @author`, or `like -> OK` (unattributed). Lines with
   `unconfirmed` are NOT recorded. `[dry]` lines are never recorded.
2. Wrapper post-pass block (copy from any existing wrapper):

```bash
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${<LANE>_DRY:-0}" != "1" ]; then
  awk '/pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform <platform> --lane <lane-name> 2>>"$LOG" || true
fi
```

3. Register in `~/scripts/engagement_daily_vary.py` LANES dict
   (runs/day, window 8-22, unique minute) + add the crontab line.
4. Mirror the wrapper in `.cursor/skills/` — **the mirrors are separate
   copies, NOT hardlinks**; edit both or copy one over the other.
5. Verify with `--dry` first, then a supervised real pass, then
   `engagement_lane_status.py` must show the lane's acts within a day.

## Traps (all hit live 2026-12-12)

- **CRLF-through-UNC**: files written via `\\wsl.localhost\...` paths get
  `\r` endings — bash dies with `set: -: invalid option` / `$'\r':
  command not found`. Always `sed -i 's/\r$//'` after any Windows-side write.
- **checkout-master wipe**: lanes execute from the shared checkout, but
  `git checkout master` (or any branch switch by a parallel lane) WIPES
  freshly committed files from the working tree. After committing lane
  files to a branch you MUST restore them:
  `git checkout <branch-or-origin/master> -- <paths>` — or lanes silently
  run un-wired code (or nothing). Verify with `grep -c RECORDER <wrapper>`.
- **psql quoting**: never nest SQL inside `sh -c "..."` strings — pipe it
  on stdin (`docker exec -i social-postgres sh -c 'psql ...'` with
  `input=sql.encode()`). `$POSTGRES_USER` must NOT be backslash-escaped
  (that defeats expansion inside the container shell).
- **engagement_actions columns have no DB defaults** — inserts must set
  `id` (gen_random_uuid()), `created_at` and `acted_at` explicitly.
- **Recorder must never fail the lane** — it swallows all errors and
  exits 0. Keep it that way; a recording outage is not worth a dead lane.

## Non-goals / boundaries

- Engine lanes (celery ingest -> score -> gate -> actor) record natively —
  this skill is only for acts performed OUTSIDE the engine.
- Threads engine lane (ingest + comment-capable actor) is unbuilt by
  design decision 2026-12-12 — phone/PWA is the acting surface.
- X engagement does not exist (write-only free tier, owner directive).
- LinkedIn is fully engine-recorded — do NOT wire LinkedIn lanes here.
