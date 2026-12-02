# linkedin-audience-ops

Audit the LinkedIn-native CRM audience boundary — especially EspoCRM leads that intentionally have no email address.

Use when asking:

- "why do most CRM leads have no email?"
- "is Mautic losing contacts?"
- "are newsletter subscribers noise, enrichment candidates, or a valid audience?"
- "should these leads enter email nurture or LinkedIn connect/DM nurture?"

## Operating model

LinkedIn newsletter subscribers often arrive with a name, headline, profile URL, and `LI-URN`, but **no email**. That is not a sync failure. They are a LinkedIn-native audience:

- Mautic/email nurture requires a real email address.
- LinkedIn-native nurture uses profile/message/connect lanes with strict pacing and consent-aware copy.
- The funnel projection can still represent these people through `linkedin_reachable` and the brain's `linkedin_only` cohort.

## Tool

```bash
python3 .devin/skills/linkedin-audience-ops/scripts/linkedin_audience_audit.py
python3 .devin/skills/linkedin-audience-ops/scripts/linkedin_audience_audit.py --json
python3 .devin/skills/linkedin-audience-ops/scripts/linkedin_audience_audit.py --strict
```

The script runs inside `social-api`, reads EspoCRM leads, and prints aggregate-only evidence:

- total leads / with email / missing email
- how many missing-email leads carry LinkedIn identity markers
- source/status/campaign/month composition
- title/account/phone enrichment signals
- `Inbox action` distribution
- `LinkedIn newsletter` TargetList membership/action/status counts

## Verdicts

- `ok-no-email-gap` — no missing-email cohort exists.
- `linkedin-native-audience` — at least 80% of missing-email leads carry LinkedIn identity markers. Treat as a valid LinkedIn-native audience, not Mautic data loss.
- `possible-capture-gap` — a material share lacks LinkedIn markers and looks like web/social/email capture that should have carried an email. Inspect capture/enrichment.
- `mixed-review-needed` — neither clean boundary applies; review aggregate composition before acting.
- `probe-error` — the CRM/API probe could not run.

## Action rules

- Do **not** bulk-enrich, guess emails, or scrape private data.
- Do **not** push no-email leads to Mautic.
- For `linkedin-native-audience`, use the existing `newsletter_nurture.py` lane only in dry-run first; live sends/invites require explicit approval and stay within its hard caps.
- For `possible-capture-gap`, inspect the capture surface and enrichment chain before changing funnel volume metrics.
- Never print lead names, emails, profile URLs, or descriptions in reports.
