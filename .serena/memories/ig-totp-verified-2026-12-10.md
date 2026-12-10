# IG cloudless.gr TOTP + backup codes — VERIFIED LIVE, ROTATED 2026-12-10

## State (goal achieved — post-rotation)
- INSTAGRAM_TOTP_SECRET = NEW seed enrolled 2026-12-10 ~22:10 EET as
  authenticator 'socialauto-vault-2026' on the cloudless.gr IG account;
  Meta accepted the pyotp verification code live at enrollment. PARITY-OK
  across store (d1+postgres) and root .env mirror (decryption-aware hash
  check 2026-12-10 ~22:45 UTC). Valid base32, 16 chars, pyotp-ready.
- ALL 4 old authenticator enrollments REMOVED (socialauto-vault, -2, -3,
  My Authenticator app) — the seed that leaked into git history in PR
  #3497 is DEAD. History rewrite deliberately skipped (cosmetic — GitHub
  retains PR refs server-side; rotation is the real remediation).
- INSTAGRAM_TOTP_SECRET_T_BALTZAKIS: separate t_baltzakis-account seed,
  unaffected by the rotation (2FA enrollments are per-IG-account in
  Accounts Center). Was ENV-MISSING — mirror-synced into root .env
  2026-12-10 ~22:50 UTC, parity verified.
- META_BACKUP_CODES: 5 fresh codes (minted 2026-12-10 ~21:02 UTC), JSON
  array of joined 8-digit strings, PARITY-OK store/env. Encrypted file
  ~/ig_backup_codes.enc (openssl pbkdf2, passphrase
  RESTIC_CONFIG_BACKUP_PASSWORD). Backup codes are a separate mechanism —
  NOT invalidated by authenticator rotation.

## Verification recipe (decryption-aware parity, API-independent)
The cred_audit API path flaps under memory-floor watchdog restarts. Direct
recipe: docker exec social-postgres psql -U social_user -d social_automation
pulls ciphertext; decrypt locally with Fernet(urlsafe_b64encode(ENCRYPTION_KEY
bytes)) stripping the 'enc:v1:' prefix; md5-compare against .env mirror.

## Lessons for future drives
- ig_backup_codes.py account probe FALSE-FAILS when IG resumes deep inside
  Accounts Center — force-stop cold-start first (PR #3520).
- Backup-codes regeneration on the phone trusted session has NO
  verification wall — free rotation anytime.
- IG settings entry is 'Meta Account'; 'Password and security' is now
  'Login and security'; the 2FA row is 'Authentication app' NOT
  'Authenticator'; enrollment = Add (Connected devices) → name device →
  copy key → enter code.
- preflight() returns (ok, reason) tuple — never bare False; launch IG
  BEFORE preflight since preflight itself requires IG focus. Bug class
  fixed in ig_totp_rotate (#3511) and ig_backup_codes (#3523).
- cred_audit inventory now includes both INSTAGRAM_TOTP_SECRET keys
  (#3523) — they parity-check as real rows instead of informational '?'.
- cred_set exits 1 on ANY audit divergence — mirror sync must never be
  gated on that exit code (fixed in store_codes, 2026-12-10).

## STORE FORMAT TRUTH
social_secrets META_BACKUP_CODES = JSON ARRAY OF JOINED 8-DIGIT strings.
CSV plaintext kills the heal lane (probe reads 0 remaining). .env mirrors
carry the SAME JSON string for hash parity. (PR #3498)
