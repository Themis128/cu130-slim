---
name: meta-appeals-ops
description: File real numbered Meta appeals for restricted ad accounts and Business Managers through the official Appeals API (ad_review_requests / bm_review_requests -> appeal_case_id). Use when a Meta ad account, BM, or portfolio is restricted/banned and you need a trackable case ID instead of the browser wizard. Requires business_management scope on the stored Facebook token.
---

# Meta Appeals Ops

Meta's **official Appeals API** (Business Management API) files numbered
appeals programmatically — returns `appeal_case_id`, the real case ID the
browser wizard never mints. Doc:
`developers.facebook.com/docs/marketing-api/business-asset-management/guides/appeals`

## Endpoints

- `POST /v21.0/<parent_bm_id>/ad_review_requests` — appeal ad accounts
  (`ad_account_ids` list:numeric + `app` = partner app id). Max 50/call.
- `POST /v21.0/<parent_bm_id>/bm_review_requests` — appeal Business Managers
  (`business_manager_ids` + `app`).

Per-entity `status` in the response:

- `appeal_creation_success` — case created, `appeal_case_id` returned.
- `appeal_entity_invalid` — not eligible (e.g. review window expired —
  the "too much time has passed" dead-account class).
- `appeal_creation_failure` — eligible but pipeline refused (retry later).

## Token requirements

`business_management` scope, admin on the appealed assets, and a **User**
token (Page tokens 400 on `/me/businesses`). Verified sourcing: the
`facebook` account row holds a **Page** token — the USER token lives on the
**whatsapp** account row because `business_management` rides the WhatsApp
OAuth scope list (`whatsapp/authorize`, not `facebook/authorize`). If no
USER token exists, mint one: `meta-oauth-ops` → `mint_authorize.sh whatsapp`
then drive the URL through the sidecar/debug Chrome.

## Tool

```bash
# inside social-api (stdlib + repo deps only):
python /app/scripts/meta_appeals.py status            # token + BM + restriction map
python /app/scripts/meta_appeals.py appeal-accounts <ad_account_id> [...]
python /app/scripts/meta_appeals.py appeal-bm <bm_id> [...]
```

`status` prints: token type/scopes, owned Business Managers, and each ad
account's restriction info — run it before every appeal to pick the right
lane (dead accounts short-circuit as `appeal_entity_invalid`, saving a call).

Every run appends a JSONL transcript to `/app/uploads/meta-appeals-log.jsonl`
(never prints the token).

## Gotchas (verified 2026-11-22)

- A "temporarily blocked" Business Settings page is downstream of the
  personal-account restriction — appeal the BM/person, not just the ad account.
- Ad accounts restricted >~ a few months answer `appeal_entity_invalid`
  (window closed) — the fix is a NEW ad account, not another appeal.
- The `app` parameter is the Meta developer-app id that owns the
  `business_management` grant — read it from `debug_token`'s `app_id`,
  not from env guesswork.
- `ad_account_ids`/`business_manager_ids` must be a **JSON array**
  (`["123"]`), not repeated form params — Meta 400s with
  "param … must be an array" otherwise.
- Verified run 2026-11-22: BM 1558125105019725 + ad accounts
  2771400643144250 / 657781691826702 all answered `appeal_entity_invalid`
  (outside window) — the API confirmed what the wizard hinted.
- `appeal_case_id` IS the trackable number the support wizard fails to mint —
  archive it into `meta-support-comm` (meta-support-ops skill) when it lands.

## Personal-account 2859015 restriction — `meta_restriction_drive.py`
The "Your account is restricted right now" (code 10 / subcode 2859015)
block on `POST /system_users` is action-scoped to the PERSONAL account —
NOT a BM/ad-account appeal (meta_appeals.py covers those). Research
(verified 2026-12-10) shows the unblock is completing security steps:
2FA on FB + Meta dev + BM accounts, and BM info verification at
business.facebook.com/latest/settings/business_info.

- `probe` — Graph read on META_BUSINESS_ID with the user token; reports
  whether 2859015 still fires.
- `drive` — opens BM info + business-support-home on debug Chrome :9229
  (session seeded by oauth_drive.py), dumps restricted items and their
  "What you can do" steps, snapshots to
  `~/.local/state/meta-bsh-snapshot.json` for the next agent run.
  Anything needing ID upload / passkey / card is the single remaining
  human action — surface it, don't fake it.

## Identity-verification wizard walk — `meta_verify_drive.py`
When BSH's "What you can do" leads to an identity check, this driver
walks the wizard on debug Chrome :9229: classifies each step
(otp-email / otp-phone / upload-id / passkey / card), auto-fetches OTPs
via phone_gmail_otp.py / ADB SMS, submits them, and stops with the exact
remaining human action at any physical step (ID upload, passkey, card).
Full step transcript → `~/.local/state/meta-verify-walk.jsonl`.
Requires live FB session in debug Chrome (FB_COOKIES_JSON seed) — if it
lands on a login wall, run the fb_reauth lane first.

## ID-upload completion — `meta_id_upload.py`
When meta_verify_drive.py stops at an upload-id step, this injects the
document via CDP `DOM.setFileInputFiles` (no OS dialog) and submits.
`--id-file <path>` (must live OUTSIDE the repo — script refuses repo
paths), `--walk-first` runs the wizard walker first. The ID document
itself is the only physical input; once the owner drops a scan on disk
the upload is fully automated. Never logs/copies the file.
