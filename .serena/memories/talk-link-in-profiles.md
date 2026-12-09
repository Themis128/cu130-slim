# Talk link in all business profiles (owner directive 2026-12-09)

Serena must add the Nextcloud Talk link to ALL business profiles' link
surfaces (like the other bio links) so customer communication is
user-friendly: LinkedIn company page, FB page, IG bio, X profile, TikTok,
Threads, Bluesky — every platform bio/website/link field SocialAuto manages.
The link target is the public guest-accessible Talk room (cloud.cloudless.gr
call URL) — the customer-facing contact channel. Profile updates go through
the social-profile-update lanes (API/sidecar per platform) — never manual
edits. Serena owns: room provisioning, link propagation, verification that
each profile actually displays it.

## Propagation state 2026-12-09

- Public customer room provisioned: `https://cloud.cloudless.gr/call/7837402089`
  ("Cloudless Contact", room_type 3 public, guest URL verified 200).
- Facebook Page `cloudless.gr` — DONE: contact line appended to `about`
  (Graph v21.0 POST /{page_id}, verified success:true).
- LinkedIn org 108614163 — PLATFORM-GATED: GET /rest/organizations/{id} 200
  but PARTIAL_UPDATE POST 404 "No virtual resource found" at both 202608 and
  202610, with both body shapes. Organization profile writes are
  partner-restricted on LinkedIn — no automation lane at our tier. Treat as a
  platform gate, not a bug; the one manual edit (paste the contact line into
  the page description) is a 1-minute owner action, then verification is
  automatable.
- IG/Threads/TikTok/X — read-only via official APIs (platform capability
  matrix); X bio needs the private lane, IG bio via instagrapi
  account_set_biography. Never clobber existing funnel links — append only.
