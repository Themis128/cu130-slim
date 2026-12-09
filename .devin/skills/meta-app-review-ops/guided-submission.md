# Meta App Review — guided finish (~15 min, one-time)

Everything below is prepared. You only click through Meta's wizard, paste, and upload.

## Artifacts (in this package)

- `use-case-texts.md` — ready-to-paste reviewer-facing descriptions per permission
- `socialauto-platform-demo.mp4` — 74-second screencast of the live platform
  (login → inbox → analytics → posts), reusable for every permission's screencast field
  (Meta accepts one video demonstrating the platform; per-permission videos are
  only strictly required when the permission has a distinct UI surface — the demo
  covers inbox (messaging), analytics (read_engagement/insights), posts (publishing))

## Click path

1. Open https://developers.facebook.com/apps/1936126137016578/app-review/requests/
   (already logged in — the debug Chrome profile carries the session)
2. The draft already lists the staged permissions under "New requests".
   For EACH permission row click **Edit** (or the permission name):
   - **"Tell us how you're using this permission"** → paste the matching section
     from use-case-texts.md (headers match permission names)
   - **Screencast upload** → upload `socialauto-platform-demo.mp4`
   - Save
3. When all rows show complete (green), click **Submit for review** at the bottom.
4. If Meta asks for business verification confirmation — it's already done
   (BM 1558125105019725 verified); just confirm the prompt.

## What happens after

- Review typically takes days-to-weeks; rejections come with specific reasons.
- If rejected: the exact rejection text determines the fix — feed it back to a
  Devin session and the re-submission is automatable except the final click.
- `leads_retrieval` approval activates the live lead→CRM validation lane
  (webhook already receives test leads in dev mode).

## If Meta asks for test credentials

- Reviewer login: `tbaltzakis+reviewer@cloudless.gr` / `Reviewer-2026-Cloudless!`
  on https://social.cloudless.gr (member of the owner team, full feature visibility)
- There is a "Reviewer instructions" field in the wizard — paste:
  "Sign in at https://social.cloudless.gr with the provided credentials.
  The workspace shows the connected Facebook Pages and Instagram professional
  accounts of the cloudless.gr business. Inbox shows unified messaging,
  Analytics shows engagement reporting, Posts shows the publishing pipeline."
