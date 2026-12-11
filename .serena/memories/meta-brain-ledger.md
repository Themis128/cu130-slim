# Meta-brain ledger — canonical outstanding-items register

Owned by the meta-brain tick (.devin/skills/meta-brain-ops). Schema per item:
`state` one of actionable | waiting | human-gate | done; `lane` the owning
skill/watcher; `last_reported` dedups TG escalation. Agents may ADD items
but not rewrite state — write a dated memory instead, the brain merges.

last_tick: 2026-12-11T20:43:00Z
tick_note: redelegated the three still-open lanes after finding no harvested outcomes; IG per-profile TOTP wiring completed as PR #3570 and moved to waiting-on-merge, meta-brain status topology repair and Viber direct-form drive remain in flight with fresh evidence, and the GBP watcher was recovered mechanically by reopening the phone-Chrome verification tab (STATE=pending-video again). Waiting watchers (Meta replies, LinkedIn grants/products/mail, app review, Viber mailbox) were alive; pr-ci-fix-watch is ARMED-A and no open-PR incident intervention is needed from this brain.

## Items

### memory-floor-heartbeat-false-stale — state: done
ops-control-plane marked cron-memory-floor-watchdog-sh stale because the script
only wrote its log on tier breaches/restores. Patched both .devin and .cursor
copies of memory_floor_watchdog.sh to emit a one-line ok heartbeat every run;
bash -n plus a safe manual run verified (free >4GB, no docker action). Posted
observed ok to the control plane.
last_reported: 2026-12-11T17:29:00Z

### meta-reply-watch-google-api-egress — state: done
Closed 2026-12-11T17:56Z: the handshake timeouts were transient network flake,
not a dead watcher. Manual probe rc=0 with `scanned=5 new=0 classes={}
state_saved=True`; direct oauth2.googleapis.com POST probe reached Google in
~0.26s (400 expected without credentials) and graph.facebook.com in ~0.15s.
meta_reply_watch cron */30 remains armed and fresh.
last_reported: 2026-12-11T17:56:00Z

### gbp-verify-probe-unreachable — state: done
Closed 2026-12-11T17:56Z by delegated probe repair. Root cause was not the
phone: `gbp-verify-watch.sh` hard-coded stale serial `100.84.31.85:5555` while
wireless debugging was live at `100.84.31.85:39987`. Script now resolves the
live serial dynamically from `adb devices`, with bounded scan-only rearm
fallback. Fresh evidence: `2026-12-11T17:43:44Z rc=0 :: STATE=pending-video`.
Phone wireless debugging remains ON; no human action was needed for the probe.
last_reported: 2026-12-11T17:56:00Z

### li-device-approval — state: done
Closed by 2026-12-11 linkedin-infra-crosscheck evidence: canonical
dev-linkedin-browser-sidecar is Up healthy with has_session=true; phone Chrome
:9444 holds the live LinkedIn portal lane. The stale host-side device-approval
loop is no longer the blocking lane. Do not re-hammer reCAPTCHAed host sessions.
last_reported: 2026-12-11T17:29:00Z

### li-browser-sessions — state: done
Superseded by the verified phone-Chrome LinkedIn lane: developer portal works via
CDP :9444 while host browser sessions remain a dead reCAPTCHA lane. Portal work
should use the phone lane; no further host-login retries.
last_reported: 2026-12-11T17:29:00Z

### sc-domain-verify — state: done
Closed 2026-12-11T17:56Z without a new DNS write: a
`google-site-verification` TXT for cloudless.gr already exists in Cloudflare,
created_on 2026-08-30T08:02:12Z. Therefore the agent-executable DNS step is
not outstanding. This does NOT remove the separate GBP video human gate; the
longstanding TXT also means domain verification alone did not flip GBP away
from video-only.
last_reported: 2026-12-11T17:56:00Z

### newsletter-wip-recovery — state: done
Closed 2026-12-11T17:56Z after delegated audit. All recoverable
linkedin-newsletter-ops script files are present and byte-identical to
rebase-autostash `0a5ba210` in both skill mirrors; bash/py compile validation
clean. Root-level `xvfb_repair.sh` never existed. The one lost compose hunk
(host publish 127.0.0.1:9225:9225) is obsolete by design after merged commit
`e38b8ef85` (#3525) made network-alias/no-host-port canonical. One actual fix
was made: `.cursor` mirror `newsletter_recover.py` synced from the fixed
`.devin` copy (rpartition unpack-order bug). No further recovery needed.
last_reported: 2026-12-11T17:56:00Z

### viber-commercial-application — state: actionable
Changed 2026-12-11T17:56Z: Rakuten/Viber replied from Maryia Veraksa
<devsupport@viber.com> on 2026-12-11 04:54 EST. The reply does not quote terms;
it instructs either using a verified official partner or the direct
forbusiness.viber.com "Talk to us" form (`#form_f2068195-d9a1-43a2-bd10-e4a6372fbec7`).
Next agent action: drive the direct application form with the existing package
and keep the mailbox watcher armed; do not accept/sign/pay anything. Watcher
bug fixed earlier: `.devin` + `.cursor` `viber_apply.py` and `viber_terms.py`
use targeted IMAP FROM/SUBJECT searches; latest watcher evidence at 22:00 EET
was HITS:1 for the Rakuten reply, so the watcher is armed and seeing the right mail.
2026-12-11T20:26Z: previous delegated drive left no harvested outcome, so the
direct-form drive was redelegated to background subagent `9a7dd688` with strict
no-pay/no-sign/no-terms-acceptance bounds. Fresh partial evidence at 20:43Z:
`/tmp/viber-inspect.json` shows the live forbusiness.viber.com URL loaded,
`businessType` radio inputs and a visible `Submit assessment` button, but no
submission/thank-you evidence yet. Result not harvested; next tick must read
the subagent outcome or re-probe whether the form was submitted. Do not accept
commercial terms programmatically.
last_reported: 2026-12-11T17:56:00Z

### ig-totp-autoheal-t-baltzakis — state: waiting
Opened from `ig-totp-tbaltzakis-verified-2026-12-11`: both IG profiles now
have server-verified TOTP/backups, but `INSTAGRAM_TOTP_SECRET_T_BALTZAKIS`
still needed wiring into the ig-session autoheal probe via secret_store reads.
2026-12-11T20:39Z: completed implementation is in PR #3570
(`fix/ig-totp-profile-lanes`, commit `8596b69c7`), auto-merge reportedly armed.
Evidence from delegated subagent `37f36a66`: per-profile key ordering in
`ig_session_heal.py`, autoheal probe key-name-only Postgres mirror discovery,
7/7 unit tests passed, mirrors identical, live store contains both key names,
and no secret values were read/printed. No unhealthy IG rows exist right now,
so no live heal fired (correct). Waiting on normal merge/CI; pr-agent-sweep
owns failures, do not duplicate.
last_reported: 2026-12-11T20:44:00Z

### meta-brain-status-topology — state: actionable
Opened from `meta-brain-cross-lane-lock-2026-12-11`: `meta_brain_status.py`
still reads stale WSL-only paths after the shared Windows/WSL lockdir/state
arbitration fix. 2026-12-11T20:26Z: previous delegation left no harvested
outcome, so repair was redelegated to background subagent `f4a5b66c`. Fresh
partial evidence at 20:43Z: worktree `.worktrees/meta-brain-status-shared-state`
has a large rewrite of `.devin/skills/meta-brain-ops/scripts/meta_brain_status.py`;
its probe output already distinguishes windows-primary vs wsl-backup lanes,
shared `/mnt/c/Users/tbaltzakis/.local/state/meta-brain` claim state, current
cross-lane claim `249586` owned by WSL, and verdict ARMED with only a warning
that Windows scheduler state is unknown through a vsock error. No commit/PR
evidence harvested yet; next tick must collect the subagent result.
last_reported: -

### gbp-verify-probe-tab-fragility — state: actionable
Opened 2026-12-11T20:43Z: the GBP watcher itself runs, but
`gbp_verify_probe.py` reports STATE=unreachable when phone Chrome has no
existing business.google.com tab, even though CDP is live. Mechanical recovery
this tick: opened the verification URL explicitly in `com.android.chrome` on
`100.84.31.85:33761`; the next probe returned `STATE=pending-video` at 20:31Z.
Needed repair: make the watcher/probe open or reuse a tab itself instead of
depending on a manually preserved tab. Lane: gbp-phone-manager / phone-access.
last_reported: 2026-12-11T20:44:00Z

### gbp-video-verification — state: human-gate (staged at record, 2026-12-11 ~23:4xZ)
Agent drove the GBP verify flow on phone Chrome CDP (adb forward 19333)
end-to-end to the camera step: mailing-address form filled with the
registered business address (Thermopilon 15, Koropi 19441 — the on-file
REGISTERED_BUSINESS_ADDRESS) + Name=Themistoklis Baltzakis + Org=Cloudless,
Next accepted → progress 7%→20% (method select) → 27% (record briefing) →
now parked on "Start recording" with tips (1 continuous take, 1-2 min,
outside first: street signs/business name/equipment). OWNER ACTION is now
minimal: on the phone, tap "Start recording" in that GBP tab and film the
business per Google's rules. Do not upload pre-recorded video or automate
the camera. Drive scripts: ~/scripts/gbp_fill.py, gbp_next.py, gbp_next2.py
(phone-side WS needs suppress_origin=True).
last_reported: -

### meta-id-scan-upload — state: done-pending-review (2026-12-11)
RESOLVED by agent: found Greek digital police ID PDF in repo-exports
attachments, converted to cropped JPG, drove facebook.com/id/hub identity
confirmation end-to-end over CDP :9229 (reason=political-ads path, National
ID, Browse Photos). Meta accepted upload — hub now shows "We are Reviewing
Your Information". Watch for approval notification; on approval the
2859015 hypothesis (security posture) gets another data point.
Lane notes: BSH loginpage SSO needed js DOM .click() (coordinate clicks
inert); facebook.com session was healed; ID-type picker is role=listbox/
option not radios; file input accept=image/* only (no PDF); Meta rejects
full-page renders — crop content bbox tight.
last_reported: 2026-12-11T23:05:00Z

### winhello-passkeys — state: human-gate (scoped 2026-12-11 ~23:5xZ)
BM Security Center: "1 out of 2 people need to turn on passkeys". Missing
person confirmed = `cloudlessgr` (@cloudless.gr, Full access, last active
Dec 10). VERIFIED tonight: cloudlessgr is NOT among the 7 profiles in the
baltzakis.themis@gmail.com Meta Account (account_overview enumerated:
FB Themistoklis, IG cloudless.gr + t_baltzakis, Threads cloudless.gr +
t_baltzakis, Meta AI rows) and NOT in the phone FB app profile switcher
(Themistoklis + cloudless.gr page + t_baltzakis only). It is a separate
Meta Account; no creds stored anywhere in the estate. Two owner options:
(a) log cloudlessgr into any CDP surface once (~30s) → meta_passkey.py
enrolls its passkey programmatically (skill meta-passkey-ops), or
(b) owner decision: demote/remove cloudlessgr as second BM admin in
People settings (may itself be 2859015-gated until ID review clears).
Themis's own passkey is enrolled (Dec 10); WinHello biometric enrollment
remains never-automate, but the BM requirement does NOT need it — the
virtual-authenticator lane satisfies it.
last_reported: -

### meta-app-review-verdict — state: waiting
Submitted ~Dec 9-10, ≤20d window. Watcher audit 20:38 EET: app-review-watch
cron 37 */2 alive/in-cadence after the WSL/cron restart (latest
`app-review-watch: ready zero=[]`); app_review_submit lane is intentionally
idle in terminal submitted state; meta_review_graph_status control-plane row
was freshly observed ok at 18:41 UTC. Nothing to do.
last_reported: -

### li-matched-audiences — state: waiting
Identity vetting cases CAS-12610168-B9D2K5, CAS-12610212-Y3D9F1,
CAS-12610269-F6N2G0, CAS-12610427-K1G2P9 (Dec 9). Watcher audit 20:37 EET:
li_grant_watch (last 20:07, `no transitions`), li_product_watch (last 20:37,
`apps probed: 5/5 transitions: 0`), devapp_mail_watch (last 20:07, `no new
hits`) are alive enough across the WSL restart window. Coverage is indirect —
no watcher keys on the exact CAS numbers; portal/product state and vetting-mail
regex are the tripwires. Matched Audiences currently DENIED on apps
265077368/264925843, REQ on 2, FORM on 227354605. If LinkedIn asks, owner
must supply ΓΕΜΗ certificate.
last_reported: -

### meta-2859015-escalation — state: waiting
Ad-account restriction case filed via fb_escalate. Watcher audit 20:30 EET:
meta_reply_watch cron */30 is alive after the restart (`scanned=5 new=0
classes={} state_saved=True`). celery beat and workers are back healthy after
the 20:23 EET WSL/docker restart; ops-agent sweep succeeded at 20:38 and
meta publish queue tasks are firing every 30s. `meta-infra-retry` remains a
daily 10:00 UTC lane; verify only if tomorrow's run also leaves no trace.
last_reported: -

### x-totp-chain — state: done
X TOTP enrolled, password truth restored, full credential+2FA chain
unattended-capable, cookies synced (closed 2026-12-10, updates 7-8).
last_reported: -

### telegram-archive — state: done
TG_API session live, hourly cron sync verified (closed 2026-12-10).
last_reported: -
