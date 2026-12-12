# The Loop Contract — index

Every department owns closed loops, not features. A loop is live only when **input → action → output → health signal** is verifiable in production data. This page is the contract of record: what each loop must guarantee, where it runs, how we know it's healthy, and its current verified state.

Mirrored to Nextcloud Collectives → collective **"Cloudless Ops"** (id 1), landing page `Readme.md` (page id 1316125). Edit this file, then update the page via the `nextcloud` MCP (`nc_webdav_write_file` on `.Collectives/Cloudless Ops/Readme.md` with the file's current etag).

Status verified 2026-10-19: 28 containers Up (sleeping sidecars idle via stack-ops wake-proxy — `Exited` is asleep-not-broken), 43 beat entries scheduled across 44 task modules, every row below checked against live state (not prose).

## Contract format

Each loop must answer: **Trigger** (when it fires) · **Code** (where it lives) · **Signal** (the artifact that proves it ran — Slack msg, DB row, NC record, email) · **Escalation** (where a human sees failure).

---

## 1. Executive Office

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| Daily strategy brief → playbook JSON | `0 9 * * *` | `worker/tasks/notebook_reports.py` (`daily-strategy-report`) | Slack digest + report row | ✅ live |
| Central brain daily decision sweep | `30 6 * * *` | `worker/tasks/central_brain.py` (`central-brain-daily`) | `central-brain-YYYY-MM-DD` company_brain journal + posts tagged `meta_data.central_brain_action` | ✅ live (post-merge) |
| Company brain journal | `45 23 * * *` | `worker/tasks/company_brain.py` | Chroma journal entry | ✅ live |
| Meta-brain supervisor sweep | `7,37 * * * *` | `worker/tasks/meta_brain.py` (`meta-brain-sweep`) | `audit_logs` row `meta-brain-sweep` + `meta_*` funnel decisions + company_brain journal | ✅ live (post-merge) |
| n8n digest → Slack + IntraVox news | n8n schedule | n8n `cloudless-daily-digest` workflows | Slack msg + IntraVox feed | ✅ live |
| Weekly CRM-hygiene report | `30 7 * * mon` | `services/crm_hygiene.py` | Slack report w/ quarantine/stale counts | ✅ live (verified today: +1 quarantine, +3 assigned, 0 err) |
| Weekly Slack rollup | `0 9 * * 1` | `worker/tasks/digest.py` | Slack rollup | ✅ live |
| Monthly Slack rollup | `0 9 1 * *` | `worker/tasks/digest.py` | Slack rollup | ✅ live |

## 2. Marketing & Content

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| NC News trend ingest | n8n fetch | NC News feeds → n8n | feed rows | ✅ live |
| 13 n8n post workflows | n8n schedules/webhooks | n8n `cloudless-*` | post rows created | ✅ live |
| NLP ≥80 gate (sofia_nlp_score) | pre-publish | `ai/*` quality pipeline | score field on drafts | ✅ enforced |
| Media pipeline (FLUX→brand compose→R2) | per-post | media workers + ComfyUI | `media_assets` rows, R2 objects | ✅ live |
| SKIP-LOCKED publish queue | `30s` + `60s` scans | `worker/tasks/publishing.py` | posts status transitions | ✅ live |
| Drop-folder → draft | file watch | drop-folder ingest | draft rows | ✅ live |
| Carousel pipeline (CF-only) | webhook `cloudless-carousel` | carousel pipeline + n8n | PDF in NC Files + post | ✅ live (asset visible 19:37 today) |
| NC Deck pipeline board sync | `25 */3 * * *` | `services/nextcloud_sync.py` | cards match post states (verified 0/111 drift) | ✅ live |

## 3. Sales & CRM

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| Capture (contact/playbook/Messenger) | ingress webhooks | API routes + EspoCRM client | Lead rows | ✅ live |
| Score (all ingress) | `50 8 * * *` | `services/crm_lifecycle.py` | `Lead score:` notes on all live leads | ✅ live (3/3 scored) |
| Hygiene: dedupe/quarantine/route | `30 7 * * mon` | `services/crm_hygiene.py` | Dead+note, assignedUserId set | ✅ live (auto-assign + self-domain quarantine added) |
| Lead research sweep | `40 8 * * *` | `services/lead_research.py` | dedup'd research notes | ✅ live |
| Daily email drip (first-approach + renewal) | `20 8 * * *` | `worker/tasks/email_drip.py` | sent notes on leads | ✅ live |
| AC (ActiveCampaign) enroll | drip send | enroll client | contact in list | ✅ live |
| Lifecycle convert → Contact/Account/Opp | hot≥65 in `crm-lifecycle` | `services/crm_lifecycle.py` | Espo convert → Contact+Opp links | ✅ live (gated) |
| Engagement write-back | `*/30` IMAP | `services/crm_engagement.py` | `Reply received` notes + In Process | ✅ live |

## 4. Revenue & Monetization

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| Polar checkout → webhook | purchase | `api/v1/billing` + `polar_api.py` | order/subscription rows | ✅ live |
| Creator-program threshold tracker | `30 8 * * *` | `services/monetization.py` | daily monetization report | ✅ live |
| LinkedIn credit-guarded ads (÷1.2) | campaign mgmt | `worker/tasks/linkedin_ads_report.py` `0 10` | daily ads report, spend ≤ credit/1.2 | ✅ live |
| UTM funnel loop | post CTA | platform_specific UTM + web_analytics | attributed sessions | ✅ live |
| Promo scan | `0 8 * * *` | `worker/tasks/promo_scan.py` | new-credit alerts | ✅ live |

## 5. Operations & SRE

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| Session healer ladder | `20 * * * *` | `worker/tasks/session_healer.py` | platform session states | ✅ live |
| IG session check | `30 */6 * * *` | `tasks/instagram_session_check.py` | session alerts only when needed | ✅ live |
| LinkedIn session check/refresh | `45 */12` + weekly | `tasks/linkedin_session_*.py` | session state | ✅ live |
| Wedge/DMR watchdog | `90s`+`300s`+`30m` | `tasks/dmr_health.py`, `dodo_live_check.py` | DMR real inference verified | ✅ live |
| Container health (28 Up) | Docker | compose stack (38 services + green slot) | `docker ps` | ✅ 28 up 2026-10-19 (idle-sleeping sidecars Exited by design) |
| Token refresh | `15,45 * * * *` | `tasks/token_refresh.py` | token expiry > horizon | ✅ live |
| TikTok inbox reconcile | `20 */6 * * *` | `tasks/tiktok_inbox_reconcile.py` | stuck inbox drained | ✅ live |
| Tailnet policy-as-code | GH workflow | `.github/workflows/tailscale-ops.yml` | audit reports | ✅ live |
| Notification archive ingest | `*/5 :03` + webhook + hourly sync | `tasks/notify_archive.py`, `api/telegram.py channel_post`, `scripts/telegram_archive.py`, `tg_alert.py` send-write | `telegram_channel_messages` rows (tg + `slack:`/`ntfy:`/`email:`) | ✅ live |
| Incident bridge | `*/5` | `tasks/telegram_incidents.py` | `ops_incidents` open rows (fingerprint dedup) | ✅ live |
| Ops-agent RCA sweep | `*/5` | `tasks/ops_agent.py` + `services/ops_runbooks.py` | resolved/escalated incidents | ✅ live |
| Notify→meta-brain delegation sweep | `*/30` WSL cron | `notify-brain-ops` `notify_ingest.py` → serena `meta-brain-ledger` `### notify-*` items → MetaBrainTick triage/delegation | staged ledger items; `notify_brain_status.py` outcome counts | ✅ live (PRs #3626, #3643) |
| Phone/PWA engagement lanes (FB/IG/Threads/TikTok acts via Galaxy ADB + Windows PWA) | per-platform pass cadence | `engagement-ops` `engagement_act_recorder.py` + `*_engage_pass.sh`; status via `phone-engagement-lane-ops` `engagement_lane_status.py` | recorded act rows; lane-status dashboard | ✅ live (PRs #3621, #3638 — FB likes-only re-enabled) |
| Inbox DM intent triage | `inbox-snapshot` 6h :15 | `tasks/inbox_snapshot.py` `run_inbox_snapshot` — unread-DM intent classify via detect_intent chain | `inbox_snapshots.meta.intent` rows + consolidated TG intel alert | 🟡 landing (PR #3628; ops: `inbox-triage-ops` `inbox_triage_report.py`) |

## 6. Data & Analytics

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| Analytics sync → snapshots | `1800s` | `tasks/analytics.py` | `follower_snapshots` rows | ✅ live |
| Plausibility guard | in-sync | `analytics_sync._plausible_*` | no absurd deltas in digests | ✅ live |
| Best-window computation | in strategy | `strategy_report` | playbook JSON window | ✅ live |
| ETL → R2 datalake | `10 */6 * * *` | `tasks/datalake_export.py` | R2 objects | ✅ live |
| NC Tables follower metrics | `25 */3` | `nextcloud_sync` Tables | table rows | ✅ live |
| Metabase | on demand | metabase-mcp | dashboards | ✅ live |

## 7. Customer Communications

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| Messenger polls (personal/IG/Threads/TikTok/X/LinkedIn) | `120s–21600s` | `tasks/*_messenger.py` | polled conversations | ✅ live |
| Telegram channel agent + group digests | `0 11` + `5 * * * *` | `tasks/telegram_*` | channel posts, digests | ✅ live |
| WhatsApp verify + sends | `*/30` verify | `tasks/whatsapp_verify.py` | verified number | ✅ live |
| omv mail stack | SMTP | postfix/dovecot | transactional mail | ✅ live |
| Slack escalation backbone | every loop | slack notify | alert msgs | ✅ live (webhook→bot-token fallback) |
| Viber bot | webhook | `viber` client | replies | ✅ live |
| Comment autoreply sweep (LinkedIn/FB/IG own-post comments) | `COMMENT_AUTOREPLY_INTERVAL_MIN` (30m) | `tasks/comment_autoreply.py` + `services/comment_autoreply.py` | `analytics_events` `comment_autoreply` outcomes; `autoreply_tool.py status` | 🟡 landing (PR #3625; `COMMENT_AUTOREPLY_ENABLED` staged in prod env) |
| Social community moderation (Meta comment classify/hide + lead/question ops alerts; replies defer to autoreply by default) | 2h RotatingPhaseSchedule | `services/social_community.py` + `tasks/social_community.py` | `analytics_events` `ig_community_comment` / `fb_community_comment` rows; ops alerts | 🟡 landing (PR #3672) |

One-reply-per-comment ownership contract shared by both lanes:
`docs/comment-reply-automation-architecture.md` — do not regress.

## 8. Platform & Security

| Loop | Trigger | Code | Health signal | State |
|---|---|---|---|---|
| CI gauntlet | per PR | GH workflows | checks green | ✅ live |
| Trivy/Dependabot | scheduled/PR | GH security | no crit CVEs on images | ✅ live (post-slim rebuild) |
| Secrets-sync workflows | GH workflow | `sync-*-secrets.yml` | secrets in sync | ✅ live |
| Tailscale ACLs | tailnet policy repo | tailscale-ops workflow | policy applied | ✅ live |
| CF Access / Zero Trust | always-on | CF config | protected paths gated | ✅ live |
| Media dedup (phash) | pre-publish | `media_dedup` | no duplicate media ships | ✅ live |
| Publish guard: media + caption | pre-publish | `worker/tasks/publishing.py` | no media-less or caption-less posts | ✅ live (empty-text now skipped unless `media_only`) |

---

## Open gaps

1. ~~Lead→Contact/Opportunity conversion~~ — **closed 2026-10-18**: `crm-lifecycle-sweep` converts hot (≥65) real-email leads via `Lead/action/convert` (Contact+Opportunity, +Account when company known). `CRM_CONVERT_ENABLED` gates it.
2. ~~Scoring coverage~~ — **closed**: `score_lead` in `crm_lifecycle.py` mirrors the cloudless.gr model against EspoCRM fields; all 3 live leads scored.
3. ~~Empty-caption publish~~ — **closed**: publish queue skips `content_text` ≤ empty unless `platform_specific.media_only=true`.
4. ~~EspoCRM ACL~~ — **closed**: role `6a6a556580c6efa5c` now grants `User`/`TargetList` read-all; verified live.
5. ~~Engagement write-back~~ — **closed**: `crm-engagement-sweep` (30-min IMAP poll) writes `Reply received` notes + bumps leads to In Process.
6. ~~Collectives not wired~~ — **closed**: collective "Cloudless Ops" (id 1) hosts this index; sync via `nc_webdav_write_file` on `.Collectives/Cloudless Ops/Readme.md`.
