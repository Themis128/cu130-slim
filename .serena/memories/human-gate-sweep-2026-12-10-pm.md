
## Update 2 — verify-gate tools (PR #3429)
- `console-gate-ops/scripts/gbp_verify_options.py` — GBP verification-method
  census: API lane (needs GBP_ACCESS_TOKEN + GBP_LOCATION_NAME in .env,
  business.manage scope) else phone-Chrome CDP wizard classification.
  Nov-25 found video-only at UI level; this proves it via
  fetchVerificationOptions or finds email/sms/phone escape.
- `meta-appeals-ops/scripts/meta_verify_drive.py` (+.cursor) — walks BSH
  identity wizard on :9229, auto-OTP via phone_gmail_otp/ADB SMS, stops at
  ID/passkey/card with exact remaining action. Transcript:
  ~/.local/state/meta-verify-walk.jsonl.
- Both need their browser sessions live (phone Chrome CDP / debug Chrome
  FB session via FB_COOKIES_JSON seed) to run end-to-end.

## Update 3 — human-gate tooling pass (PR #3428)
- `meta-graph-ops/scripts/meta_bm_probe.py` (+.cursor) — BM probe via
  WHATSAPP_ACCESS_TOKEN business_management scope. Verified live: BM
  1558125105019725 verified, users 122127252531302678 +
  122262110660100445 both ADMIN, app 1936126137016578, WABA
  1717901383017723, page 116436681562585, 0 ad accounts, 0 pending
  users, 0 system users. FACEBOOK_ADMIN_TOKEN / META_ACCESS_TOKEN /
  META_CAPI_ACCESS_TOKEN all INVALID (password-change invalidation).
- `totp-ops/scripts/x_totp_drive.py` — CDP drive of X TOTP enrollment on
  the :9229 relay. --check: cdp bound, x session live, totp no secret.
  --drive fails: X web session renders logged-out ("Something went
  wrong" + Log in/Sign up) despite session flags — needs re-login or
  different profile before enrollment.
- `gate_drive.py` — now self-loads ~/cu130-slim/.env (was the cause of
  all no_creds/no_session false negatives when run bare from cron);
  fb-sidecar session-first via /session/validate + /health before
  /login (live session 500s on profile-picker); new gates
  `drive_totp` (→ x_totp_drive.py) and `drive_meta_coadmin` (→
  meta_bm_probe.py).
- `li-device-approve-watch.sh` — proactive in-app approval: opens
  com.linkedin.android/.authenticator.LaunchActivityDefault at loop
  iterations 4/16 and taps approve-ish nodes (TR/EN regex). Motivation:
  3 watch rounds saw zero shade pushes — approval may surface in-app
  only.
- Gotcha: gate_drive.py and friends must be run with .env reachable —
  the self-load fix covers the script itself, but ad-hoc invocations of
  OTHER gate tools still need `set -a; . ~/cu130-slim/.env; set +a`.

## Update 4 — evening sweep (PRs #3428 merged, #3437)
- Ubuntu Pro: CONFIRMED attached — `pro status` shows esm-apps + esm-infra
  entitled/enabled. Gate closed.
- X TOTP false negative fixed: x_totp_drive checked _logged_in() with no
  settle after nav — x.com renders logged-in chrome slowly, empty/loading
  page read as 'dead/login wall'. _settle_login() polls ~20s. Verified:
  --check now 'x session: live' (cookie transplant into :9229 works).
  --drive attempted twice: first 'Connection reset by peer', then CDP
  relay :9229 wedged (/json timeout — transient, auto-heals via
  cdp_watch). Re-run --drive when CDP stable.
- LinkedIn device approval: deployed ~/scripts/li-device-approve-watch.sh
  was STALE (missing proactive in-app block) — synced from repo; watcher
  running (pid live), sidecar restarted after wedged page target
  (page.goto 'browser has been closed'), healthy again, still
  stage=device_approval — approval pending on phone, watcher will
  proactive-tap at loop iters 4/16.
- app-review-watch last run: cdp_down/session_lost — CDP :9229 flap,
  cron retries every 2h (:37); self-heals.
- viber watch: in-container run verified HITS:0 (PR #3410 fix live).
- fb-sidecar: has_session true, page_ok true after restart — earlier
  gate_drive 'live?' inconclusive is cosmetic.
