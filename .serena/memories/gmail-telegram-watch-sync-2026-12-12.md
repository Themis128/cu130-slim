# Gmail Telegram watch canonical sync — 2026-12-12

- The repaired live Windows `gmail-telegram-watch` skill was mirrored into canonical cloudless.gr through `devin-skills-sync`.
- cloudless.gr PR #2627 merged as commit `4a7ca6533` after green CI.
- Verified canonical/live equivalence for the repaired runner, watcher, self-test, batch wrapper, and SKILL.md modulo CRLF normalization; `run-all-watches.py` was byte-identical.
- Runtime mail-fetch output and attachments under `scripts/gmail-fetch-out` are not canonical skill material and must remain excluded from publication.
