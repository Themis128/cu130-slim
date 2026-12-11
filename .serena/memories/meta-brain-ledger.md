# Meta-brain ledger — canonical outstanding-items register

Owned by the meta-brain tick (.devin/skills/meta-brain-ops). Schema per item:
`state` one of actionable | waiting | human-gate | done; `lane` the owning
skill/watcher; `last_reported` dedups TG escalation. Agents may ADD items
but not rewrite state — write a dated memory instead, the brain merges.

last_tick: 2026-12-11T18:44:00Z
tick_note: delegated three bounded lanes (Viber direct application, t_baltzakis IG TOTP autoheal wiring, meta-brain status topology repair); verified waiting watchers alive after the 20:23 EET WSL/cron restart, confirmed pr-ci-fix-watch recovered to ARMED-A, observed social-postgres automatic WAL recovery complete after the host restart wave. Delegations were still in flight at writeback; next tick must harvest their results.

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
bug fixed this tick: previous scan of only the last 60/80 bulk INBOX messages
missed the reply after newer mail arrived. `.devin` + `.cursor`
`viber_apply.py` and `viber_terms.py` now use targeted IMAP FROM/SUBJECT
searches; compile clean; in-container probe now prints HITS:1. In-container
`/tmp/viber-application-state.json` was lost in the stack recreate, so one
duplicate ops alert may fire; harmless.
2026-12-11T18:44Z: delegated direct-form drive to background subagent
`07515a3a` with strict no-pay/no-sign/no-terms-acceptance bounds. Result not
harvested yet; next tick must read the subagent outcome or re-probe the form.
Watcher evidence this tick: cron entry exists; 20:30 EET run hit the temporary
docker daemon outage during the WSL restart, but docker/social-api were healthy
again by 20:34 EET, so the next cron pass should succeed without intervention.
last_reported: 2026-12-11T17:56:00Z

### ig-totp-autoheal-t-baltzakis — state: actionable
Opened from `ig-totp-tbaltzakis-verified-2026-12-11`: both IG profiles now
have server-verified TOTP/backups, but `INSTAGRAM_TOTP_SECRET_T_BALTZAKIS`
still needs wiring into the ig-session autoheal probe via secret_store reads.
2026-12-11T18:44Z: delegated implementation/audit to background subagent
`a6b9b0c0` (branch/worktree only, no master push, no secret disclosure).
Result not harvested yet.
last_reported: -

### meta-brain-status-topology — state: actionable
Opened from `meta-brain-cross-lane-lock-2026-12-11`: `meta_brain_status.py`
still reads stale WSL-only paths after the shared Windows/WSL lockdir/state
arbitration fix. 2026-12-11T18:44Z: delegated repair to background subagent
`e0825755`. Result not harvested yet.
last_reported: -

### gbp-video-verification — state: human-gate
GBP verification remains pending-video. Probe is healthy again and latest
fresh state is `STATE=pending-video` (2026-12-11T17:43:44Z); the business
flow is around the mailing-address/video step. OWNER ACTION: on the phone
Chrome GBP tab, complete the live business-context verification flow/video
per Google's rules. Do not upload pre-recorded video or automate the camera.
last_reported: -

### meta-id-scan-upload — state: human-gate
Meta identity verification needs one ID scan file dropped OUTSIDE the repo
(Downloads/Documents/Desktop scanned already, none found). Lane ready:
meta-appeals-ops/scripts/meta_id_upload.py (+meta_verify_drive walk-first).
OWNER ACTION: drop one ID scan pdf/jpg in Downloads.
last_reported: -

### winhello-passkeys — state: human-gate
Meta Security Center passkeys 2/2 outstanding — physical Windows Hello
enrollment. Never automate.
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
