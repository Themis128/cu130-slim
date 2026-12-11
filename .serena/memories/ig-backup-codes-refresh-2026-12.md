# IG backup codes refresh — 2026-12-10 (gate CLOSED)

Fresh Meta Account backup codes generated on the Galaxy S22+ and stored canonically. This was the last open seed for the IG/Meta credential-recovery lane.

## What was done
- Phone over tailnet ADB (100.84.31.85:34933; rearmed via adb_rearm.py → legacy :5555 when the TLS port dropped).
- IG already on the right surface: profile → Settings and activity → Meta Account → Password and security → Two-factor authentication → Backup codes → Get new codes.
- 5 fresh codes captured, stored THREE ways, all verified:
  - Secret store `META_BACKUP_CODES` via cred_set.py — value format is comma-separated `NNNN NNNN` pairs (NOT 8-digit joins, NOT JSON list — cred_set audit hashes diverge otherwise).
  - `.env` mirrors: `cu130-slim/.env:373` and `deploy/socialauto-standalone/.env:373` — cred_set does NOT realign this key (not in its mirror inventory), update both by hand.
  - `~/ig_backup_codes.enc` — openssl aes-256-cbc pbkdf2, passphrase = RESTIC_CONFIG_BACKUP_PASSWORD. Verified decrypt → 5 codes.
- cred_audit now reports 0 diverged for the key.

## ig_backup_codes.py bugs found (script needs a patch PR)
1. Teen-supervision interstitial inside Accounts Center ("supervision for teen accounts") blocks PATH[0] — needs back-navigation retry on MISS.
2. Assumes a `cloudless\.gr` account row after 2FA — this Meta Account scopes 2FA per-login-context; the row isn't always present. Make that step optional (skip on double-miss if screen already shows backup-codes area).
3. codes-extract regex joins `NNNN NNNN` into 8 digits — WRONG format; canonical storage is the spaced pairs (see above). store_codes() sends JSON list — wrong.
4. Working manual path used a /tmp patched copy (--skip-menu + back-retry); consider upstreaming.

## Still-open human gates (as of 2026-12-10)
- Ubuntu Pro attach (WSL OFFICE): `sudo pro attach <token>` — free token at ubuntu.com/pro; gates pip/wheel ESM fixes.
- Telegram MCP session (`~/tools/telegram-mcp`): one interactive phone-code login.
- Viber bot: Rakuten commercial application — business decision.
- Meta billing: no card on file — owner decision (daily reminder armed).
- X paid tier / like.write: owner spend decision (free tier is write-only).
- LinkedIn portal gates: member_dp_probe.py — CDP :9229 LinkedIn session logged out + dev-portal 429 cooldown; li_session_heal crons DISABLED ("li-sidecar-off" 2026-12-07).
- INSTAGRAM_TOTP_SECRET: goal state not reached — needs second-authenticator enrollment in IG Accounts Center on phone (META_TOTP_SECRET_IG exists and is mirrored; the IG-specific secret does not).
- IG t_baltzakis account still revoked — recovery lane now unblocked seed-wise (fresh backup codes in store + ADB live); next step is the phone-ADB recovery drive.
- Meta App Review: in review; post-approval cleanup = delete reviewer@cloudless.gr test account.

## UPDATE ~13:45Z — t_baltzakis RESOLVED + format note
- `t_baltzakis | business` flipped **active** (token_expires 2027-02-08); verified live via `instagram_tool.py -a 7155c5fd me` (52 followers, 493 media). Re-mint consumed 5 of the 10 stored codes — joined 8-digit format in the JSON array WORKED (contradicts the spaced-pairs note above; Meta's numeric field accepts joined digits — keep joined format, it's what ig_backup_codes.py extract_codes produces).
- META_BACKUP_CODES now 5 remaining. Store value = JSON array of joined codes; .env mirrors hand-aligned (cred_audit doesn't track this key).
- New master tools (PR #3400): `ig-business-login-ops/scripts/ig_recovery_status.py` (lane classifier + code count + TOTP check) and `meta-app-review-ops/scripts/meta_review_graph_status.py` (Graph-API verdict probe, cron 09:47 daily --alert).
- meta_flip_check.py "Completed" counter bug fixed (home-ops).
- Still open: Meta App Review 2047300442565813 in review (0/7 perms live); post-approval cleanup = delete reviewer@cloudless.gr.

## UPDATE ~18:45Z — phone lane re-verified end-to-end (wireless ADB on)
- Phone reachable at 100.84.31.85:36865 (fresh wireless-debug port; adb_rearm not needed).
- Accounts Center → 2FA ON (auth app primary); backup-codes sheet live = exactly the 5 stored META_BACKUP_CODES (joined-format compare, 5/5 MATCH).
- INSTAGRAM_TOTP_SECRET now SET in .env (the note above was stale on that point).
- IG profile live as cloudless.gr (130 posts / 15 followers) — earlier ig_backup_codes "SWITCH FAILED/SESSION_DEAD" was a Termux-foreground artifact, not a dead session.
- Interstitial quirks: persistent bottom sheets ignore text-taps on Close/Dismiss — tap the X icon coords (≈67,739); a stray "Install Facebook" interstitial + stale Chrome tab (linkedin developers 404) were left by older automations.

## UPDATE ~19:30Z — stale bug-list correction + "recommended action" resolved
- The flagged ig_backup_codes.py bugs are ALL already upstreamed: --skip-menu exists, back+retry on interstitial MISS exists, and the cloudless.gr row is optional=True in PATH. No patch needed — earlier "4 bugs" list was stale.
- Accounts Center "1 recommended action" identified = **Passkey enrollment** (Meta Security Checkup nudge). Benign — not a security problem; Windows Hello passkey already covers the Win11 Meta PWAs. No action taken (security-config changes need owner consent).
- Advanced Protection is ON for the Meta Account (covers cloudless.gr + 6 profiles).

## UPDATE ~19:00Z — codes rotated + INSTAGRAM_TOTP_SECRET verified live
- Backup codes rotated: the 5 previously stored codes were regenerated in-app (Meta Account → Login and security → Two-factor authentication → Backup codes → Get new codes). New 5 stored canonically: secret store `META_BACKUP_CODES` (cred_set) + both `.env` mirrors + `~/ig_backup_codes.enc`. Old set now INVALID.
- INSTAGRAM_TOTP_SECRET now VERIFIED-LIVE: enrolled a third authenticator `socialauto-vault-3` via Authentication app → Add → name → copied setup key → confirmed by submitting a pyotp-generated code (Meta accepted). Secret stored via cred_set + both `.env` mirrors (key outside cred_set mirror inventory — hand-align).
- Connected devices on the 2FA page now: socialauto-vault, socialauto-vault-2, socialauto-vault-3, My Authenticator app. The two older vault seeds may still be live but are unverified; the canonical key points at vault-3.
- Profile context: this Accounts Center 2FA surface entered via the IG app (cloudless.gr active) goes straight to the page — NO profile picker (picker only appears for Advanced Protection). Codes generated here proved IG-valid earlier (t_baltzakis re-mint consumed 5 of them).
- Nav gotcha: a keyboard can cover the "Enter code" button on the setup-key page — press ESC/back to dismiss, scroll, then tap.

## UPDATE 2026-12-11 ~16:00Z — second rotation (post-audit security sweep)
- Context: meta-infra crosscheck leaked a few .env secret VALUES into the session transcript (mask gap on mid-string key names). Recommendation was regenerate backup codes; Meta password rotation stays forbidden.
- Phone ADB lane (100.84.31.85:39673, wireless debugging): IG cold-start restores deep Accounts Center state — after force-stop+relaunch the app resumed ON the 2FA "How you get login codes" screen. Tapped Backup codes row → Get new codes → 5 fresh codes (Meta issues exactly 5; no scrollable container).
- ig_backup_codes.py FAILED twice this run — do not rely on it blind: (1) ensure_ig force-stop did NOT reset nav (app restored Accounts Center) → active-account probe found no profile-header username → SWITCH FAILED; (2) open_menu Options fallback coords (1010,150) tapped through to Chrome → Meta for Developers. Manual path that worked: launch IG → wait → dump → find "Backup codes" content-desc row → tap center → "Get new codes" → extract `NNNN NNNN` pairs from dump text.
- Storage: reused module functions extract_codes/write_encrypted/store_codes via import — codes never touched disk/stdout. Store GET verified: new set in secret store (JSON array of joined 8-digit codes).
- MIRROR BUG found+fixed: sync_env_mirrors only wrote `~/cu130-slim/.env` + deploy mirror resolved under WINDOWS python (C:\Users\tbaltzakis\cu130-slim). The WSL checkout `.env` kept the OLD codes → store↔mirror drift. Hand-aligned all 4 surfaces (WSL root+deploy, Win root+deploy), hash-verified vs store GET.
- Script patched: ENV_MIRRORS now resolves repo root from __file__ + keeps expanduser paths — covers whichever checkout it runs from.
- INSTAGRAM_TOTP_SECRET: NO action needed — already verified-live 2026-12-10 (socialauto-vault-3). ig_totp_rotate.py rotation NOT required.
- Phone left at launcher; IG session intact.
