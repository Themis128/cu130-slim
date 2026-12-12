# Cursor removal — 2026-12-12 (user directive: never use Cursor)

Full removal executed same day, local + cloud.

## Local (Windows host)
- Killed 11 Cursor.exe processes, ran Inno uninstaller `unins000.exe /VERYSILENT /NORESTART`.
- Deleted `%APPDATA%\Cursor`, `%LOCALAPPDATA%\Cursor` (25MB), `~\.cursor`, Start Menu `Cursor.lnk`.
- Registry cleaned: all `HKCU\Software\Classes\Cursor.*` progids, `*\shell\Cursor` verb, `OpenWithProgids` Cursor values, `HKCU\Software\Cursor`, stale Uninstall keys. PATH entry already removed by uninstaller.
- Deleted devin skill `cursor-automation-ops` (local-only, not in repo — no resync).
- Port gotcha: `:9229` squatted by stray `pythonw.exe` (PID 26592) listening on all EXCEPT 127.0.0.1 — chrome-debug-profile CDP lane must use `:9333` until identified/killed.

## Cloud (via playwright MCP, .devin-browser-profile, Google login baltzakis.themis)
- Deleted both Automations: "Dependabot + PR sweep daily", "CI triage + autofix (stack)". Mine tab = empty.
- Deleted deployed agent "Pull Request Router and Approver" → PR Routing & Approval feature now Disabled. Source of cursor[bot] PR-approval emails.
- Uninstalled Cursor GitHub App (installation 76029603) from all 145 repos. GitHub queued the job. cursor[bot] activity stops.
- Subscription: Pro $16/mo ALREADY set to cancel — won't renew, active until 2027-12-05, then Free.
- Bugbot repo coverage was 1/145 enabled — dead with app uninstall.

## Kept intentionally
- `cu130-slim/.cursor/` repo dir = shared agent rules+skills library (tracked, hundreds of files). Devin reads it via `read_config_from.cursor`. Just a dirname — do NOT delete.
- `~/cursor_products.md` = LinkedIn products/scope ops doc (misnomer filename).
- Global rule `.codeium/windsurf/memories/global_rules.md`: "Never use Cursor — MANDATORY".

## Follow-up resolution (same day)
- GitHub failed payment DIAGNOSED: $6.00 declined 2026-12-08 on Visa ••1007 (exp 2/2029, card on file) — insufficient funds. Dec metered gross $870.37 fully offset by included-usage discounts (net ~$0); the $6 is likely Pro-plan/overage residue. GitHub auto-retries. FIX = user funds card or updates payment method at github.com/settings/billing/payment_information — cannot be done agent-side (no card data).
- Google Payments (pay.google.com, baltzakis.themis) checked Active + Canceled tabs: NO Cursor/Grok subscription ever billed via Google Pay. Active = Google One 200GB, Cloudless, Google Cloud 01C705. Cursor billing is Stripe-only via cursor.com — already set to not renew (ends 2027-12-05).

## GitHub billing cleanup (2026-12-12, owner directive "remove all cards")
- DONE: GitHub Pro downgraded to Free (effective 2026-12-12) via billing/licensing Edit → Downgrade to Free → Keep Copilot Edu → confirm. Was $0/mo via $4-off coupon anyway.
- BLOCKED: Visa ••1007 cannot be removed — Copilot Edu ($0/mo, active until Jan 08 2027 renewal) is a GitHub Education student grant (verified 2025-07-14, benefits to 2027-07-14) that CANNOT be self-cancelled (docs + github/docs#44052). GitHub requires a payment method on file while any Copilot plan is active; payment_information page only offers Edit, no Remove.
- The $6 declines are harmless (card has no funds → charge fails → nothing moves). To actually remove the card: GitHub Support ticket, or wait for student-benefit expiry 2027-07-14.
- Playwright note: refs go stale fast on github.com billing pages — use browser_evaluate DOM clicks (button textContent match) + browser_tabs select to pin the tab while user browses other tabs.

## Cursor Stripe debt discovered (2026-12-12, "remove all cards" follow-up)
- Cursor plan: "Canceling" but paid-through Dec 5, 2027 (annual Pro). Won't renew.
- ROOT CAUSE of failed-payment emails: "Allow additional usage" was ON ($200/mo cap) → mid-month on-demand invoices ~$25/mo. TURNED OFF 2026-12-12 via cursor.com/v2/billing switch → no new usage invoices will accrue.
- OUTSTANDING DEBT: $225.30 across 7 unpaid Stripe invoices (FRZBIGT7-0011 $20 Pro, -0016 $80.25, -0018..-0027 ~$25 each usage). Stripe keeps retrying Visa ••1007 → the "$25.33 unsuccessful" emails. Charges fail harmlessly while card unfunded.
- Card CANNOT be removed: Stripe portal (billing.stripe.com/p/session) has no payment-method removal while invoices are open; only "Change payment method"/"Reactivate plan". Removing card ≠ erasing debt.
- Options for user: pay $225.30 then remove card; or ignore (fails forever, account dies at 2027-12-05 anyway); or email Cursor support to write off.

## Cursor refund case already in flight (discovered 2026-12-12)
- Thread hi@cursor.com, ticket T-M38082: refund request for annual Pro invoice FRZBIGT7-0025 ($238.08, charged Dec 5 2026 to Mastercard ••3816 via NBG — DIFFERENT card than the Visa ••1007 that gets the $25 usage-invoice declines).
- Bot denied refund Dec 7 → user escalated citing EU Directive 2011/83/EU 14-day withdrawal + Cursor's own refund policy (14d + no usage) → "Sam" cancelled renewal Dec 7, passed to human reviewer. Follow-ups Dec 8/9/11 ALL UNANSWERED as of Dec 12. **EU window closes ~Dec 19, 2026.**
- Bank dispute already open: NBG case ref 742805 on the $238.08 charge.
- Dec 12: escalation follow-up SENT (msg 1a26b57f20b88020) reusing the draft text. $225.30 usage-invoice write-off request SENT same day as its own thread (msg 1a26b5950a150561); leftover duplicate draft 1a26b58132165593 still in Drafts — safe to delete.
- Next action if no reply by ~Dec 15-16: final-warning follow-up in thread, then NBG chargeback + ECC complaint.
## Google Cloud billing 01C705-5AD25B-2EF81F (verified 2026-12-12)
- "My Maps Billing Account" is ALREADY CLOSED — console shows "This billing account is closed. Reopen it to continue using linked projects." Zero projects linked, cannot charge Visa ••1007. No action needed; earlier "auto-charges monthly" note was stale.
- Visa ••1007 remains in Google Wallet as a payment method but no open GCP billing account can debit it.
