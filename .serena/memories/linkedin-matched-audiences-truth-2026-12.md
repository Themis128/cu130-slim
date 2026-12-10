# LinkedIn Matched Audiences — permission truth (verified 2026-12-10)

Probed live with the org token (account 9c4451bb…, ad account
`urn:li:sponsoredAccount:512642510` "Baltzakis Ad Account", ACTIVE):

- **READ works today**: `GET /rest/dmpSegments?q=account&account={acct}`
  → 200, now **2 segments** (was 5): `espo-crm-leads` id 81972535 (USER,
  DIRECT_API, READY) + `SMBs` (LINKEDIN_WEBSITE_SIGNAL, ARCHIVED).
  All audienceSize=0 — member upload still gated.
- **Segment manage (create/delete) IS permitted**: DELETE on the 3 stale
  duplicate `espo-crm-leads` segments returned 204 (done 2026-12-10).
  Duplicates had accumulated because `_segment_urn` created a new segment
  on every Redis miss — fixed in PR #3472 (fix/dmp-segment-dedupe):
  `linkedin_advanced.list_dmp_segments()` + reuse-newest-same-name.
- **Member WRITE still denied**: `POST /rest/dmpSegments/{id}/users` →
  `403 partnerApiDmpSegments.BATCH_CREATE` — needs `rw_dmp_segments`.
  Appeal `CAS-12515147-Z9F1G9` (filed 2026-11-28, app 264925843) is the
  live lane — do NOT file duplicates. `li_grant_watch.py` auto-detects
  the grant and dispatches the sync.
- **Redis seeded**: `linkedin:dmp:espo-crm-leads-urn` = `81972535` —
  next sync reuses it; 404 on upload still triggers one recreate.

## Tooling already in repo
- `app/services/linkedin_advanced.py` — `list_dmp_segments` (new),
  `create_dmp_segment`, `upload_dmp_users` / `upload_dmp_elements`.
- `app/worker/tasks/linkedin_dmp_sync.py` — Celery beat task
  `sync_linkedin_dmp_audiences` syncing EspoCRM leads → hashed
  SHA256_EMAIL TypedIds + name profiles, 5000/1000 chunking.

## Endpoint cheat sheet
- List: `GET /rest/dmpSegments?q=account&account=urn%3Ali%3AsponsoredAccount%3A512642510` (Linkedin-Version monthly, e.g. 202610)
- Read one: `GET /rest/dmpSegments/{id}`
- Delete: `DELETE /rest/dmpSegments/{id}` → 204 (works today)
- Write members: `POST /rest/dmpSegments/{id}/users` body `{"elements":[{"action":"ADD","userIds":[{"idType":"SHA256_EMAIL","idValue":"…"}]}]}` + `X-RestLi-Method: BATCH_CREATE` (403 until grant)