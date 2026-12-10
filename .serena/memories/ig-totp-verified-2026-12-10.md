# IG cloudless.gr TOTP + backup codes — VERIFIED LIVE 2026-12-10

## State (goal achieved)
- INSTAGRAM_TOTP_SECRET (= IQON2UDNML76IXI6, store + both .env mirrors)
  corresponds to a LIVE enrolled authenticator on the cloudless.gr IG
  account. Evidence: entered a pyotp-generated code from this seed at the
  enrollment verification step on the phone — Meta accepted and advanced.
  The authenticator list on the account shows: My Authenticator app,
  socialauto-vault, socialauto-vault-2, socialauto-vault-3 (4 entries —
  eligible_for_multiple_totp confirmed in practice).
- META_BACKUP_CODES refreshed: 5 fresh codes minted 2026-12-10 ~21:02 UTC
  (the OLD set was invalidated by regeneration — only the new set works).
  Stored: secret store (d1+postgres), both .env mirrors, encrypted file
  ~/ig_backup_codes.enc (openssl pbkdf2, passphrase RESTIC_CONFIG_BACKUP_PASSWORD).

## Lessons for future drives
- ig_backup_codes.py account probe (ig_acct_drive.py account) FALSE-FAILS
  when IG resumes deep inside Accounts Center/settings — press Home +
  relaunch does NOT reset it (IG restores state). Fix: navigate back out
  manually or improve the probe. This makes the script bail at the switch
  gate even when the session is perfectly fine.
- The picker fix (PR #3492) is on master — drive works end-to-end.
- Backup-codes regeneration on the phone trusted session has NO
  verification wall — free rotation anytime.
- IG settings entry is labeled "Meta Account" (not Accounts Center) in
  current app versions; "Password and security" is now "Login and security".
- cred_set exits 1 on audit divergence — ig_backup_codes.py store_codes()
  treats nonzero as failure and skips env mirror sync. The mirror sync must
  run independently (did by hand this time).
