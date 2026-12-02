# funnel-sync-ops

Operate the SocialAuto monetization backbone — the hourly `run_funnel_sync`
beat (EspoCRM→Mautic contacts + MinIO/datalake funnel export + funnel-state
projection). **Do not assume health from memory**: verify the latest per-leg
return codes (`mautic_rc`, `lake_rc`, `funnel_state_rc`). Historical saturation
notes are not current operational truth.

## Architecture — the monetization loop

```text
Lead sources                       CRM / automation loop                         Monetization + learning
LinkedIn → cloudless.gr/contact ─┐ EspoCRM leads/deals ──→ Mautic segments ────→ nurture/email campaigns
Survey responses ───────────────┤        │                     │
X → social.cloudless.gr/pricing ┘        └→ funnel-state/lake ─┴→ reports + funnel brain
```

`run_funnel_sync` (hourly, `default` queue) is multi-leg. A zero result for one
leg does not imply the others are healthy. Read the return codes separately:

- `mautic_rc` — EspoCRM/Postgres lead tier sync into Mautic.
- `lake_rc` — funnel-zone export into the lake.
- `funnel_state_rc` — projection into `funnel_persons` / snapshots.

## Verify first

Run the doctors — they separate projection health from Mautic failure:

```bash
python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py --no-preview
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py
```

`celery_app.tasks` does not show `include` modules — false negative. Always
check the live worker:

```bash
docker exec social-worker-default celery -A app.worker.celery_app inspect registered | grep funnel
```

## Tool — `scripts/funnel_sync_tool.py` (inside `social-worker-default`)

`status` | `trigger` | `check` | `logs`

Use `status/check/logs` for diagnosis. Treat `trigger` as a production sync
run: it is not merely a read-only probe and may mutate Mautic/lake/projection
state.

## CRM email-quality audit

When `mautic_sync` is green but the synced count looks small, do not guess
whether Mautic lost contacts. Run the aggregate audit:

```bash
python3 .devin/skills/funnel-sync-ops/scripts/crm_email_quality.py
python3 .devin/skills/funnel-sync-ops/scripts/crm_email_quality.py --json
```

The audit runs inside `social-api`, compares EspoCRM lead email coverage with
the same junk/internal filter boundary used by `scripts/mautic_sync.py`, and
prints aggregate counts only — never lead email addresses. Verified baseline
on 2026-12-02:

```text
espocrm_leads=726 missing_email=700 (96.4%) syncable=21 junk_or_internal=5
mautic_contacts=27
missing_by_status=[new=698, in process=2]
syncable_by_status=[new=21]
```

Interpretation: WARN here means CRM capture/enrichment quality is the growth
constraint, not that the sync pipeline is broken. Decide whether the no-email
lead population is import noise, needs enrichment, or should be excluded from
funnel-volume reporting.

## If it fails

- EspoCRM credentials/API → `espocrm-ops` / CRM tooling.
- Mautic installer redirect, missing `site_url`, recreated config volume →
  `mautic-doctor-ops`.
- General Mautic API shape/basic-auth/container-direct path → `mautic-ops`.
- MinIO/lake export → inspect the lake/MinIO leg independently.
- Beat/queue delivery → `celery inspect active` and `celery-delivery-ops`.

## 2026-12-02 incident correction

The older note "sync is saturated, not broken" was a historical 2026-10-31
observation, not a current invariant. Live verification on 2026-12-02 showed:

```text
lake_rc=0
funnel_state_rc=0
mautic_rc=1
```

Root cause: Mautic's config volume contained only the stock 568-byte
`local.php` template. The database survived (`126` tables, `6` contacts, `4`
segments), but missing `site_url` made every API call redirect to `/installer`.
The funnel-state projection and lake export were therefore healthy while the
CRM→Mautic leg was down.

Resolution verified on the 20:20 UTC sync after the config-only repair:

```text
mautic_rc=0
lake_rc=0
dbt_rc=0
funnel_state_rc=0
mautic: espocrm leads=726, synced=21, skipped=705
```

`skipped=705` is primarily CRM data quality, not sync failure: 700 EspoCRM
leads have no email address and 5 match deliberate junk/internal filters.
Mautic repopulated to `contacts=27` (21 newly synced plus pre-existing rows).
The durable root-cause fix is explicit named compose volumes for Mautic
config/logs/media; see `mautic-doctor-ops`.

## Growth levers once the sync is green

Only after all three legs are green should optimization shift upstream:

1. Lead-gen volume — inbound at `cloudless.gr/contact`, survey responses,
   `/pricing` Polar conversions.
2. Segmentation — hot/warm/cold and by-source segments rather than one flat
   list.
3. Campaign execution — verify actual Mautic campaign sends/outcomes, not just
   segment membership.
