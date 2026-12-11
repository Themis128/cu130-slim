# BM passkey requirement — human gate (ledger: winhello-passkeys)

BM Security Center: "1 out of 2 people need to turn on passkeys". The
missing person is `cloudlessgr` (@cloudless.gr, Full access, last active
Dec 10).

Surface audit 2026-12-12 (exhaustive): cloudlessgr is NOT among the 7
profiles of the baltzakis.themis@gmail.com Meta Account, NOT in the phone
FB app profile switcher, NOT in Edge Personal/PWA or headless debug
chrome. It is a separate Meta Account with NO creds stored anywhere in
the estate.

Two owner options:
  (a) log cloudlessgr into any CDP surface once (~30s) →
      meta_passkey.py enrolls its passkey programmatically
      (skill meta-passkey-ops; virtual-authenticator lane satisfies the
      BM requirement — no WinHello biometric needed), or
  (b) owner decision: demote/remove cloudlessgr as second BM admin
      (may itself be 2859015-gated until the ID review clears).

Themis's own passkey enrolled Dec 10. WinHello biometric enrollment
remains never-automate. Related: `mem:meta-passkey-webauthn-lane-2026-12-10`.
