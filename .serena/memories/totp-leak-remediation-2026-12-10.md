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

## Rotation state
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
