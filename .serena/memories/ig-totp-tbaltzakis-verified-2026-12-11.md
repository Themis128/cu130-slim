# IG t_baltzakis TOTP — SERVER-VERIFIED enrollment + per-profile backup codes (2026-12-11)

Companion to `ig-totp-verified-2026-12-10` (which covered cloudless.gr). This one closes t_baltzakis — the last unproven 2FA lane. Both IG profiles now have verified TOTP + fresh backup codes.

## What exists now (canonical secret store, D1+Postgres confirmed)

| key | status |
|---|---|
| `INSTAGRAM_TOTP_SECRET_T_BALTZAKIS` | **SERVER-VERIFIED 2026-12-11** — fresh enrollment as device `socialauto-vault-20261211`; IG accepted the live pyotp code at enrollment (cryptographic proof). OVERWRITES the prior unproven seed (different sha — old one was never validated). len=16, pyotp-ready. |
| `IG_BACKUP_CODES_T_BALTZAKIS` | 5 single-use codes, JSON array of JOINED 8-digit strings (canonical heal-lane format per #3498) |
| `IG_BACKUP_CODES_CLOUDLESS` | 5 single-use codes, same format — redundant backup to the 2026-12-10 `META_BACKUP_CODES` set |

The irreducible human gate for t_baltzakis IG 2FA is broken: TOTP seed AND backup codes both unattended. Next step (open): wire `INSTAGRAM_TOTP_SECRET_T_BALTZAKIS` into the ig-session autoheal probe via secret_store reads.

## Per-profile scoping is confirmed fact (not novel — correcting home-ops memory)

Already documented 2026-12-10 ("enrollments are per-IG-account in Accounts Center") but the OLDER home-ops memory `meta-backup-codes-2026-12.md` still wrongly claims Meta-Account-level 2FA covers all IG profiles. Today's empirical proof: same Meta Account, same phone — cloudless.gr and t_baltzakis yield COMPLETELY DIFFERENT backup-code sets and separate authenticator lists. Capture/store per profile always.

## Phone-drive lessons (wireless ADB, IG app) — incremental to 2026-12-10 notes

- Account switcher = profile-tab username dropdown; Accounts Center inherits the ACTIVE profile. No picker inside 2FA screens — switch FIRST.
- KEYBOARD TRAP: soft keyboard covers the bottom Next button. Tapping Next's no-keyboard coords hits keys instead. `input keyevent 4` (BACK) dismisses IME but on the code-entry screen it also CLEARS the field. **Working sequence: tap field → `input text` digits → `input keyevent 66` (IME action/enter) — keyboard closes AND field keeps content → tap Next at no-keyboard coords.**
- uiautomator dump > screencap: screenshots can return byte-identical stale buffers during fast transitions; the XML tree is ground truth.
- Backup-codes sheet = exactly 5 codes per profile, displayed grouped as `XXXX XXXX` — store JOINED (strip spaces) per the heal-lane format.
- social-api memory-floor watchdog restarts reset secret-write connections mid-batch — retry after health returns; verify every write with readback (len+sha8, never print values).
- Wireless ADB lane is ephemeral: port dies with the session; mDNS doesn't cross tailnet. When down, only the phone's wireless-debugging screen or USB re-seed recovers it.

## Encrypted offline copy (openssl aes-256-cbc pbkdf2 iter 210000; passphrase = RESTIC_CONFIG_BACKUP_PASSWORD from cu130-slim .env — never copy it anywhere)

NOTE: blob preserves the as-displayed spaced grouping `XXXX XXXX`; canonical store format is joined. Either normalizes trivially.

```
ENCRYPTED_IG_2FA_AES256_PBKDF2_B64:
U2FsdGVkX19uLaKj/2boJHZVef6rHg7KX2GIAqHkwpK/RIZRvy50xd+nFRRkTXZeURDWg7LOXnR2qGfFQ/JEUuxHQSQI7HwvUb2gRCzyXzwLS6Khs/W13ajwhQDNLaYleKQ2GBWOhhBHX+/9xxc90bjilNCp9CMNG/2ErOnLbOGMKrWlpMtk38sluX/WHGrUmxcMK2w9ElJdjZIfabhUFcOTUVatplt/tjr7Akco1fwu3KdnMojzcywvJPmLXs8mvtpjnjamNeUAucphPdNK6IRjl+SNflZpYanS7RUBKV2jWIiR1uLOt1PKtXcby5nkVo9Cbbl8l7sGCG/uJGiOMBlct2eZSZmqe34BMVq8CBpytRsAR4wVTe7YXXUOjyY2PXrXXF0t4ArB5qNdBhMmX3y7YY/xTQN5W4tBnEA1R0/uxfRQSWmbUXmf0E1284infbIlvyfQlsW+4vxDY04H0Emwk3SUo6u8ffbZPSp+bOjDb7jtlpsUb/CVzUnXnkk+zWNOuDcQ/GCdT87ojxfN2bhqiJmWIxJdVPN8/IVjg/6fzKYWYiBg4eHYLUQiLtHyA6HMZn/jOegn4tc3Z5AbNnVqih56LpgnYyw14sEBh3YTorkqVOTf9OfStzVT6+A1AGBGdwgVLpLuKCW9jKyLTjlKmbgmkkhkSthpWb4rGuLzZ3DadGH7LGuT0W8zQbiN
```

Decrypt ephemerally: `echo '<blob>' | openssl enc -d -aes-256-cbc -pbkdf2 -iter 210000 -base64 -A -pass pass:$RESTIC_CONFIG_BACKUP_PASSWORD`
