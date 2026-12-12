
## 2026-12-12 late — IG "Allow access to messages" automation attempt (ADB)

Drove the Galaxy S22+ IG app over uiautomator. FINDINGS:

- Toggle path (current app UI): profile ≡ menu → Settings and activity →
  (scroll) "How others can interact with you" → "Messages and story replies" →
  "Message requests" → "Connected tools" → "Allow access to messages".
  The row is a checkable View [0,y][1080,y2]; tap right side (~x=980, row mid-y)
  flips it; uiautomator checked attr on the row reflects state.
- t_baltzakis profile: toggle was already ON — tapped OFF then ON while probing,
  net state ON (verified checked=true). Harmless.
- BLOCKER: active IG app profile is t_baltzakis only. Meta Account →
  "7 profiles and more" lists cloudless.gr (Instagram) but tapping it opens a
  profile-DETAIL screen (Username/Name fields), not a live IG session switch.
  IG app bottom menu has "Add profile" (would need cloudless.gr credentials /
  possible Meta-Account SSO + 2FA — not attempted; Meta Account under 2859015
  review, new login checkpoints are risky).
- Web research confirms: setting is mobile-app-only, no API, not on
  instagram.com. Only remaining automated lane = Add-profile login on phone.
- OWNER 30s PATH: in phone IG app switch/add cloudless.gr profile, then the
  toggle drive above is fully scriptable (bounds stable across dumps).
