# Meta-brain ledger — canonical outstanding-items register

Owned by the meta-brain tick (.devin/skills/meta-brain-ops). Schema per item:
`state` one of actionable | waiting | human-gate | done; `lane` the owning
skill/watcher; `last_reported` dedups TG escalation. Agents may ADD items
but not rewrite state — write a dated memory instead, the brain merges.

last_tick: never (seeded 2026-12-11 by the build session)
tick_note: initial seed compiled from gate-status/human-gate-sweep memories of 2026-12-10 — re-verify live before trusting any line.

## Items

### li-device-approval — state: actionable
LinkedIn sidecar login stuck at device_approval; watcher
~/scripts/li-device-approve-watch.sh does proactive in-app taps at loop
iters 4/16. Lane: session-ops / linkedin-browser-ops. Push notifications
never fire — if watcher exhausts again, treat as chronic and re-evaluate.
last_reported: -

### sc-domain-verify — state: actionable
gbp_unblock.py --add-txt writes google-site-verification TXT via CF API
(zone 7025298073d6a5c645a6ad9add0cbf0e). Listed as remaining owner action
2026-12-10 but is agent-executable. Lane: console-gate-ops.
last_reported: -

### newsletter-wip-recovery — state: actionable
~15 linkedin-newsletter-ops script files + docker-compose.yml + xvfb_repair.sh
destroyed by reset --hard 2026-12-10 16:51 UTC; partially recovered via
rebase-autostash unreachable commit 0a5ba210. wip-snapshot-watch (*/10) now
armed. Remaining: regenerate/verify what is still missing. Lane: linkedin-newsletter-ops.
last_reported: -

### gbp-video-verification — state: human-gate
GBP wizard driven to "Start recording" (27%) on phone Chrome; video is the
ONLY method. OWNER ACTION: open the phone Chrome tab, film 1-2min live
(shopfront/signage/workspace per GBP rules). Watch: gbp-verify-watch probe
STATE=pending-video via tcp:19333 forward.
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
Submitted ~Dec 9-10, ≤20d window. app-review-watch cron 37 */2 self-heals
on CDP flaps; verdict email is backstop (gmail watch). Nothing to do.
last_reported: -

### li-matched-audiences — state: waiting
Identity vetting cases CAS-12610168-B9D2K5, CAS-12610212-Y3D9F1,
CAS-12610269-F6N2G0, CAS-12610427-K1G2P9 (Dec 9). No replies yet. If
LinkedIn asks, owner must supply ΓΕΜΗ certificate.
last_reported: -

### meta-2859015-escalation — state: waiting
Ad-account restriction case filed via fb_escalate (Meta AI confirmed manual
review, thread "Ad Account Restriction"). meta_reply_watch cron */30 armed.
meta_infra chain retries daily 10:00 UTC.
last_reported: -

### viber-commercial-application — state: waiting
Rakuten commercial application is the only bot path; viber_watch HITS:0
ongoing, */30 armed. Owner decision pending on commercial terms when
Rakuten replies.
last_reported: -

### li-browser-sessions — state: waiting
LinkedIn browser sessions dead (reCAPTCHA wall) — dead lane, do not hammer.
Member DP data pulls unaffected (token lane live, memory
linkedin-member-dp-live-2026-12). Portal UI gates still need a login eventually.
last_reported: -

### postgres-stop-grace-verify — state: waiting
PR #3552 (stop_grace_period 150s both postgres services) auto-merge armed
2026-12-11 evening; the fix only applies on container RECREATE, not restart.
VERIFY after next deploy wave: `docker inspect social-postgres` stop timeout
= 150s, and after the next engine restart wave: clean `database system is
shut down` log lines instead of `invalid record length`. Full evidence in
postgres-torn-wal-stop-grace-2026-12-11. Lane: social-stack-ops /
postgres-recovery-ops.
last_reported: -

### lead-drain-morning-verify — state: actionable
755/789 funnel_persons stuck at lead_new (95.7%); lanes (connections-nurture,
linkedin invite) lost all of 2026-12-11 to the infra restart waves.
VERIFY in the Dec-12 morning window (Athens): nurture lane fires, invite
lane stamps advance, funnel-sync/score write fresh projection rows. The
in-stack meta_brain (#3545) should auto-requeue the monitor leg if starved
>150min — check funnel_decisions for `meta_%` rows as first-live-proof too.
Lane: funnel-brain-ops / nurture-lane.
last_reported: -

### x-totp-chain — state: done
X TOTP enrolled, password truth restored, full credential+2FA chain
unattended-capable, cookies synced (closed 2026-12-10, updates 7-8).
last_reported: -

### telegram-archive — state: done
TG_API session live, hourly cron sync verified (closed 2026-12-10).
last_reported: -
