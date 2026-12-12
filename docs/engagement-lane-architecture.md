# Engagement lane architecture

How SocialAuto performs and counts social-media engagement acts
(likes / comments / follows / reposts) across every platform.
Documented 2026-12-12 after the visibility repair session; canonical
ops skill: `.devin/skills/phone-engagement-lane-ops/SKILL.md`.

## The two-plane model

| Plane | Acts performed by | Counted in `engagement_actions`? |
|---|---|---|
| **Engine plane** | `social-worker` engagement engine (API-driven, mostly LinkedIn + Bluesky) | Yes — engine writes its own rows |
| **Lane plane** | phone-ADB and PWA wrappers (TikTok, Threads, Instagram, Facebook) | Yes — since 2026-12-12 via the act recorder (before that: **no**, the brain saw zeros) |

The central brain (`central-brain-daily`, 06:30 Athens) scores channels
from `engagement_actions`. Any act that never lands in that table is
invisible to steering — that was the core visibility bug fixed in
PR #3621: the lanes were acting daily but writing nothing.

## Lane plane anatomy

```
crontab (host WSL)
  └─ engagement_daily_vary.py      # rotating-hours dispatcher, ~/scripts/
       ├─ threads_pwa_engage_pass.sh   (3x/day)
       ├─ tiktok_pwa_engage_pass.sh    (3x/day)
       ├─ ig_engage_pass.sh            (phone-ADB primary)
       ├─ fb_engage_pass.sh            (1x/day, minute 53 — likes-only)
       ├─ threads_engage_pass.sh       (phone fallback)
       └─ tiktok_engage_pass.sh        (phone fallback)
            └─ pass output parsed by engagement_act_recorder.py
                 └─ INSERT rows into engagement_actions (acted)
```

Every wrapper mirrors into both `.devin/skills/` and `.cursor/skills/`
copies — they are separate files, both must receive every edit.

### Wrapper contract

- flock-guarded (no overlapping passes), log under `~/logs/engagement/`
- per-act output lines the recorder parses: `like: @user`, `follow: @user`,
  `like -> OK`, etc.
- recorder never fails the caller — a recording outage cannot break a lane
- `engagement_actions` has **no defaults on `id`/`created_at`** — inserts
  must supply both (`gen_random_uuid()`, `now()`)

### Recorder

`.devin/skills/engagement-ops/scripts/engagement_act_recorder.py` —
parses lane output, dedupes noise authors (`OK`, `unconfirmed`), inserts
`acted` rows tagged with the lane. Verify the whole equation with
`.devin/skills/phone-engagement-lane-ops/scripts/engagement_lane_status.py`
(per-lane recorded acts vs cron registration vs last pass rc).

## Platform posture (owner directives + verified reality)

| Platform | Posture | Why |
|---|---|---|
| LinkedIn | **The engine** — likes+comments+reposts, API-driven, only growing account (876→882 in 7d) | strongest lane, keep prioritized |
| Instagram | phone-ADB likes+reposts | no-comment posture |
| TikTok | PWA primary 3x/day + phone backup | backup lane rc=4 `search did not produce results` is intermittent stale-surface flakiness, self-recovers; revisit only if rc=0 passes stop |
| Threads | PWA 3x/day + phone fallback | in scope since 2026-12-12 (owner reversed deprioritization) |
| Facebook | **likes-only** phone lane, 1x/day | comments stay disabled per PR #3347 compliance design until per-post grounded; owner re-enabled the lane 2026-12-12 |
| X/Twitter | **publish-only** — engagement acts are waste | free API tier is write-only AND `@TBaltzakis` verifiably has 0 followers; 112 reposts/7d were going into a void |

## Repost gating (the dead pipe, fixed in PR #3594)

Comments and reposts the engine wants to make can be gated
(`pending_human_gate`, 48h TTL). Historically serena's gate review drained
only **comments** — every gated repost in history expired unacted
(twitter 103, instagram 28, linkedin 34). PR #3594 extended serena review
to reposts. Proof signal post-deploy: first `acted` repost rows on
linkedin/twitter/instagram.

## Operational traps (all battle-scarred)

1. **Shared checkout is mutated by parallel lanes** — a lane switching
   branches can wipe uncommitted lane files. After any merge affecting
   lane files, verify presence and restore with
   `git checkout origin/master -- <paths>` (or `/tmp/restore-lanes.sh` pattern).
2. **CRLF-through-UNC** — writing shell scripts via `\\wsl.localhost\`
   paths introduces CRLF; always `sed -i 's/\r$//'` before executing.
3. **Nested quoting** — bash→ssh→docker→psql layers mangle quotes
   unpredictably. Write scripts to files and execute them; pipe SQL via
   stdin instead of `-c` strings.
4. Container names differ from expectation: workers are
   `social-worker-default` etc.; postgres is `social-postgres`.

## Change log

| Date | Change |
|---|---|
| 2026-12-12 | Act recorder built + wired into all six wrappers (PR #3621); FB likes-only lane re-enabled; brain journal re-steered (TikTok/Threads/FB in scope, X publish-only); initial version of this document |
| 2026-12-12 | Repost dead-pipe fixed (PR #3594): serena review lane covers gated reposts |
