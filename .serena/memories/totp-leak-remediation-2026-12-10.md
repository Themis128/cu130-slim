# TOTP seed leak remediation — state 2026-12-10

## Incident
- INSTAGRAM_TOTP_SECRET seed rode plaintext in a .serena memory file to
  master via PR #3497 (scan evidence truncated in the committing session).
  Redacted in PR #3499, but git history + refs/pull/3497 still carry it.
- Decision (owner: 'do the optimal'): NO force-push history rewrite —
  cosmetic only since GitHub retains PR refs server-side, and it breaks
  every parallel agent lane. Rotation is the real remediation.

## Prevention (all live)
- scripts/memory-secret-scan.py — regex scanner (base32 seeds, backup-code
  arrays, cloud tokens, context-gated hex); CI step in secret-scan.yml;
  pre-push hooks in cu130-slim + home-ops; fleet cron memory-secret-watch.sh
  (6h, TG #ops). Mirrored: ~/scripts/memory-secret-scan.py (home-ops repo).

## ROTATION COMPLETE 2026-12-10 ~22:10 EET (supervised live drive)
- New seed enrolled as 'socialauto-vault-2026' on the cloudless.gr IG
  account; Meta ACCEPTED the pyotp verification code live. Stored via
  cred_set INSTAGRAM_TOTP_SECRET (d1+postgres) + cu130-slim .env mirror.
- ALL 4 old enrollments removed (socialauto-vault, -2, -3, My Authenticator
  app) — the git-exposed seed is DEAD regardless of which entry it was.
- Backup codes unaffected (separate mechanism). ig autoheal lanes reading
  INSTAGRAM_TOTP_SECRET now generate valid codes again.
- Drive lessons: force-stop cold-start mandatory (IG resume shows stories,
  hides nav); 2FA row is 'Authentication app' NOT 'Authenticator';
  management rows need exact row-text taps (headers false-match); enrollment
  flow = Add (Connected devices) → name device → key visible as spaced
  base32 groups → Enter code button at bottom (540,2098) NOT the inline
  instruction text; input field taps need exact field coords.
- Nightly rotation cron DISARMED (job done). x_phone_bridge/phone-adb-watch/
  ig_fb_session_heal lanes restored.

## Rotation state (historical, pre-completion)
- Lane: ig-phone-config/scripts/ig_totp_rotate.py (PR #3508) — enrolls a new
  authenticator on the phone, captures+verifies+stores the seed, removes old
  enrollments. Safety contract: nothing removed before new seed verified;
  bail-on-unknown with forensic TG alert.
- cron 03:40 EET nightly until it completes. First attempt tonight.
- 2026-12-10 ~21:40 direct drive was aborted: phone foreground contended
  (LinkedIn/Facebook/Chrome/WhatsApp-verify in 10 min) — lanes paused then
  restored; rotation needs the quiet window.
- IF THE NIGHT LANE BAILS: the bail TG posts the visible node labels —
  finish the drive by hand from those, or iterate the script's PATH.

## Fleet automation added same session
- fleet-sweep-watch.sh (daily 08:06) — triage + TG alert on DIRTY/AHEAD/PRS
  flags; merging stays review-first by design.
- fleet-sweep-review.sh exemptions: all-in-one is an ARCHIVED read-only
  reference fork (branches can never be deleted — flag was permanent noise),
  OMV omv-reports intentional data branch.
