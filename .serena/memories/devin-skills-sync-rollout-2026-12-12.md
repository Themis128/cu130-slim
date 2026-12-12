# Devin skills sync rollout — 2026-12-12

## Final state

- The roaming Devin skill estate is continuously synchronized by `devin-skills-sync`.
- Inventory at verification: 76 valid roaming skills; 1 explicit-public skill (`devin-skills-sync`, also dual-routed), 75 private/default-private skills, 0 blocked. 46 runtime/evidence/cache files are intentionally excluded; the publishable estate subset is about 1.09 MiB / 329 files.
- Local policy lives at `~/.config/devin-skills-sync/policy.json` and is now mode 0600. Estate-specific sensitive vocabulary stays there, not in the public tool. If the policy is missing, the tool fails closed: no skill is public by default.
- The sync script copies only publishable text/source files, excludes runtime output/evidence/caches/state, normalizes line endings before drift comparison, scans for high-confidence secret shapes, uses temporary worktrees, never force-pushes, opens PRs instead of direct main pushes, and detects an already-open sync PR instead of creating duplicates.
- The tool now has an internal process lock as well as the cron wrapper lock, so manual runs cannot overlap scheduled runs.

## Scheduling and live verification

- WSL cron entry: `11,41 * * * * flock -n /tmp/devin-skills-sync.lock /home/tbaltzakis/scripts/devin-skills-sync-cron.sh >> /home/tbaltzakis/logs/devin-skills-sync.cron.log 2>&1`.
- The wrapper prefers the roaming live script, then canonical public/private copies, and now writes timestamped start/end lines plus rc.
- Organic cron verification at 2026-12-12T16:11:01+02:00: rc=0; public lane correctly waited for open PR #2632; private lane opened+merged home-ops PR #14; `misrouted_public_existing_count=0`.
- Final manual dry-run after public merge: public changed=[], private changed=[], both notes `no drift`, blocked=0, misrouted=0.
- Live roaming script and both canonical copies are hash-identical after CRLF normalization; observed canonical hash prefix `12711194aeb3`.

## Merged rollout PRs

cloudless.gr:
- #2627 — initial gmail-telegram-watch canonical repair mirror, merged earlier.
- #2628 — initial roaming-skill sync.
- #2629 — removed sensitive estate skills from the public tree.
- #2630 — base `devin-skills-sync` publication, merged 2026-12-12T13:51:10Z.
- #2631 — redacted AWS access-key-shaped operator documentation identifiers, merged 2026-12-12T13:58:26Z.
- #2632 — hardened `devin-skills-sync` with dual routing, origin-based misroute detection, internal locking, ruff-clean formatting, and fail-closed default-public policy, merged 2026-12-12T14:17:29Z.
- #2633 — replaced uncertain token-shaped Telegram documentation example with a clearly nonfunctional placeholder, merged 2026-12-12T14:04:06Z.

home-ops:
- #12, #13, #14 — private canonical `devin-skills-sync` copies and follow-up hardening, all merged. Private canonical copy is current.

## Security audit outcome

- Publishable roaming-skill scan: zero high-confidence secret hits; zero blocked skills at final verification.
- GitHub secret-scanning alerts for `Themis128/cloudless.gr`: zero open alerts. Existing alerts are resolved as revoked, false positive, or used-in-tests.
- Current cloudless.gr `origin/main` high-confidence regex scan still reports 26 matches, but triage classifies them as intentional non-live material: AWS's canonical fake example inside the security-scanner test, PEM markers in tests/docs/error strings, and Slack placeholder examples. No Telegram-token-shaped hit remains after #2633. No real credential was confirmed in the current tree.
- Historical `.devin` blob scan found two high-confidence regex hits. The private-key hit was a truncated instructional example, not usable key material. The AWS hits were access key IDs in operator docs, not secret access keys; current-tree instances were redacted by #2631.

## Remaining owner decision / human gate

- PR #2629 removed sensitive estate/case material from the current public tree, but public Git history can still contain the pre-removal blobs and the old AWS access key IDs. Access key IDs alone cannot authenticate, but they are stable account-specific identifiers.
- True historical erasure requires an explicit owner choice: destructive public-history rewrite + force-push, or making the repository private. Agents must not do either unilaterally. Rotation of any still-active AWS key paired with those IDs is also an owner-approved operational decision because cluster/SES propagation can break mail/backup flows.

Related: `mem:gmail-telegram-watch-sync-2026-12-12`, `mem:meta-brain-ledger`.
