# LinkedIn Matched Audiences — permission truth (verified 2026-12-10)

Probed live with the org token (account 9c4451bb…, ad account
`urn:li:sponsoredAccount:512642510` "Baltzakis Ad Account", ACTIVE):

- **READ works today**: `GET /rest/dmpSegments?q=account&account={acct}`
  → 200, 5 segments. `GET /rest/dmpSegments/{id}` → 200.
  Existing segments: 4× `espo-crm-leads` (USER, DIRECT_API, READY —
  uploaded historically via API) + `SMBs` (LINKEDIN_WEBSITE_SIGNAL,
  ARCHIVED). All audienceSize=0 currently.
- **WRITE denied**: `POST /rest/dmpSegments/{id}/users` →
  `403 ACCESS_DENIED — Not enough permissions to access:
  partnerApiDmpSegments.CREATE.20261001`. Needs `rw_dmp_segments`.
- The products-page "Access denied" = missing `rw_dmp_segments` product
  grant; appeal case `CAS-12515147-Z9F1G9` (filed 2026-11-28, app
  264925843) is the live lane — do NOT file duplicates.

## Tooling already in repo
- `app/services/linkedin_advanced.py::upload_dmp_users` /
  `upload_dmp_elements` / segment create (`POST /rest/dmpSegments`) —
  the full write path, ready to fire the moment the grant lands.
- `app/worker/tasks/linkedin_dmp_sync.py` — Celery beat task
  `sync_linkedin_dmp_audiences` syncing EspoCRM leads → hashed
  SHA256_EMAIL TypedIds, 5000/call chunking.

## Endpoint cheat sheet
- List: `GET /rest/dmpSegments?q=account&account=urn%3Ali%3AsponsoredAccount%3A512642510` (Linkedin-Version monthly, e.g. 202610)
- Read one: `GET /rest/dmpSegments/{id}`
- Write members: `POST /rest/dmpSegments/{id}/users` body `{"elements":[{"action":"ADD","userIds":[{"idType":"SHA256_EMAIL","idValue":"…"}]}]}`
