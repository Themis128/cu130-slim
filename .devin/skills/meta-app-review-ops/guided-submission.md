# Meta App Review — guided finish (~15 min, one-time)

> **STATUS 2026-12-10: submission 2047300442565813 is IN REVIEW.** This doc is
> preserved as the template for the NEXT submission (rejection fix cycle or a
> new app). The verified submit mechanics are in SKILL.md — read it first;
> the accordion click-path below was superseded (page-level Submit enables
> directly once counters read Completed; only the confirm-modal checkbox
> matters).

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

## Automation state (2026-12-09 evening drive)

**Critical CDP discovery: the debug-Chrome window has zero height** (`window.innerHeight === 0` when minimized/occluded). Every coordinate click lands in a degenerate viewport and scrolling never happens. Fix per tab before ANY driving:
`Emulation.setDeviceMetricsOverride {width:1280, height:900, deviceScaleFactor:1, mobile:false}` — reapply after every navigation.
Section expansion mechanic: real-click the section header TEXT element itself (e.g. the div whose stripped innerText === 'Data handling'); there is no separate chevron button. Strip zero-width chars (\u200b\u200e\u200f\ufeff) before matching.
The cdp relay chokes on large payloads: Page.captureScreenshot always times out; document.body.innerText on big pages can too — read in slices. Never enable Page.enable (event floods).

**Completion state verified by audit:**
- Allowed usage: 21/23 permissions fully answered (description ~1205 chars, screencast uploaded, compliance checked). Stragglers: instagram_business_manage_comments (extra tech-provider questions + requires instagram_business_basic ordering) and leads_retrieval (row not rendering in DOM — possibly lazy-render or not staged). Meta banner still reads "Complete all allowed usage steps" because of these.
- Data handling / Reviewer instructions: not yet completed; reviewer-instructions textareas accept the mp4 upload (`input[type=file]` present, drag-drop or choose-files).
- submission_id 2047300442565813 auto-saves everything.
