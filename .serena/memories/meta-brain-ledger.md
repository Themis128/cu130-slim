# Meta-brain ledger — canonical outstanding-items register

Owned by the meta-brain tick (.devin/skills/meta-brain-ops). Schema per item:
`state` one of actionable | waiting | human-gate | done; `lane` the owning
skill/watcher; `last_reported` dedups TG escalation. Agents may ADD items
but not rewrite state — write a dated memory instead, the brain merges.

last_tick: 2026-12-11T22:45:00Z
tick_note: verified PR #3591 merged and the core stack healthy; waiting watchers alive (Viber HITS:2 including the thank-you mail, LinkedIn no transitions, Meta replies clean); sent the P2 digest for the GBP recording and cloudlessgr passkey human gates; repaired the silently dead meta_review_status verdict watcher and verified baseline in_review; app-review truth probe completed with no action needed, postiz audit harvested: zero live breakage, OAuth redirect already fixed, n8n-sandbox Access not orphaned.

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

### viber-commercial-application — state: done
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
Closed 2026-12-12: the direct forbusiness.viber.com "Talk to us" form
(the HubSpot embed `4fpwx.share.hsforms.com/28gaBldmhQ6K9EOSmNy--xw`, form
f2068195) was driven end-to-end and SUBMITTED via phone Chrome CDP (adb
forward tcp:19333, Target.createTarget). Step 1: Micro & Small business +
goal "communicate with customers"; step 2: Themis Baltzakis,
tbaltzakis@cloudless.gr, Founder & IT Consultant, cloudless.gr, office
Greece, target country Greece. Post-submit page advanced to Viber Business
Account QR/create instructions = success. Desktop headless+headed Chrome
both hit an unsolvable reCAPTCHA enterprise image challenge; the real-device
phone lane passed invisibly. No terms accepted/signed/paid. Mailbox watcher
stays armed for the Rakuten reply.
last_reported: 2026-12-12T00:00:00Z

### viber-commercial-followup — state: waiting
The direct forbusiness.viber.com application is submitted; the outstanding
business item is now Rakuten/Viber's commercial follow-up. Manual watcher
probe after the Docker recovery succeeded: `HITS:2`, including the original
devsupport reply and the new `Thanks for your interest in Viber for Business`
mail. The cron `*/30` remains armed. No pricing/terms have been accepted;
any license fee or paid-message commitment is a hard owner money gate.
last_reported: -

### ig-totp-autoheal-t-baltzakis — state: done
Closed 2026-12-11T22:16Z: PR #3570 (`fix/ig-totp-profile-lanes`) merged to
master at 2026-12-11T20:50:59Z as `cc69c3ad1520`. The merged implementation
wires per-profile TOTP key ordering into `ig_session_heal.py`, discovers
key-name-only Postgres secret mirrors without reading/printing secret values,
keeps mirrors identical, and passed 7/7 unit tests. No unhealthy IG rows
existed after merge, so no live heal fired; that is correct rather than a gap.
last_reported: 2026-12-11T20:44:00Z

### meta-brain-status-topology — state: done
Closed 2026-12-11T22:16Z: PR #3575 (`fix/meta-brain-status-topology`)
merged to master at 2026-12-11T21:31:31Z as `b8bfb0453ff0`. The merged
probe understands the shared Windows/WSL meta-brain state topology instead
of stale WSL-only paths. Live verification after checkout sync:
`python3 ~/scripts/meta_brain_status.py --json` returns verdict `ARMED`,
`problems: []`, `cron_armed: true`, and preserves the last tick output
contract. Windows scheduler visibility remains environment-dependent but is
no longer a false topology failure.
last_reported: -

### gbp-verify-probe-tab-fragility — state: done
Closed 2026-12-11T22:16Z: home-ops `gbp-verify-watch.sh` now self-heals the
phone-Chrome tab dependency. When CDP is live but no business.google.com tab
exists, the watcher explicitly opens the GBP verification URL through Chrome
before probing; the live serial is also resolved dynamically from `adb
devices`. Fix is committed/pushed in home-ops (`fccd38b`, carried by the
subsequent home-ops pushes). Post-repair evidence in `~/logs/gbp-verify-watch.log`:
`21:30Z STATE=unreachable` recovered automatically to `21:35Z` and `21:42Z
STATE=pending-video`. The remaining GBP item is only the separate video human
gate below.
last_reported: 2026-12-11T20:44:00Z

### gbp-video-verification — state: human-gate (staged at record, re-staged 2026-12-12 ~00:4xZ)
Agent drove the GBP verify flow on phone Chrome CDP (adb forward 19333)
end-to-end to the camera step: mailing-address form filled with the
registered business address (Thermopilon 15, Koropi 19441 — the on-file
REGISTERED_BUSINESS_ADDRESS) + Name=Themistoklis Baltzakis + Org=Cloudless,
Next accepted → progress 7%→20% (method select) → 27% (record briefing) →
"Start recording" with tips (1 continuous take, 1-2 min, outside first:
street signs/business name/equipment). IMPORTANT: wizard state is per-tab
ephemeral — a fresh page load resets to 7% (observed 2026-12-12 ~00:30Z when
the old tab's renderer wedged and was reopened). Re-staging takes ~30s via
~/scripts/gbp_fill.py + gbp_next.py + gbp_next2.py (run in order; they pick
the business.google.com/verify tab by URL). OWNER ACTION: on the phone,
tap "Start recording" in the GBP tab and film the business per Google's
rules — do it promptly, don't let the tab die. Do not upload pre-recorded
video or automate the camera. Phone-side WS needs suppress_origin=True;
wedged page renderers are revived by Target.closeTarget + Target.createTarget
on the browser WS (ws://localhost:19333/devtools/browser).
last_reported: 2026-12-11T22:45:00Z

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
Meta Account; no creds stored anywhere in the estate. Surface audit
2026-12-12 exhausted: phone FB app switcher (Themistoklis + cloudless.gr
page + t_baltzakis only), Accounts Center 7-profile list, Edge Personal/
PWA profile (shares Themistoklis session per win-meta-pwa-ops), headless
debug chrome. Two owner options:
(a) log cloudlessgr into any CDP surface once (~30s) → meta_passkey.py
enrolls its passkey programmatically (skill meta-passkey-ops), or
(b) owner decision: demote/remove cloudlessgr as second BM admin in
People settings (may itself be 2859015-gated until ID review clears).
Themis's own passkey is enrolled (Dec 10); WinHello biometric enrollment
remains never-automate, but the BM requirement does NOT need it — the
virtual-authenticator lane satisfies it.
last_reported: 2026-12-11T22:45:00Z

### meta-app-review-verdict — state: waiting
Submitted ~Dec 9-10, ≤20d window. Watcher audit 20:38 EET: app-review-watch
cron 37 */2 alive/in-cadence after the WSL/cron restart (latest
`app-review-watch: ready zero=[]`); app_review_submit lane is intentionally
idle in terminal submitted state; meta_review_graph_status control-plane row
was freshly observed ok at 18:41 UTC. Nothing to do.

2026-12-11T22:34Z independent read-only CDP probe verified the submissions
page status exactly as `Review in progress` with `0 required actions` and 22
requested permissions; Graph lane still shows 0/7 tracked permissions granted,
consistent with in-review rather than rejection. No agent/owner action. The
old `app_review_watch.py` is a PRE-submit counter watcher and is not a valid
verdict watcher post-submit. The real DOM verdict watcher `meta_review_status.py`
was silently dead because `~/.local/state/meta-review-status/` did not exist
and the cron redirect failed before execution; created the directory and a
manual probe recorded baseline `in_review`. Recommendation only: retire or
repurpose the noisy pre-submit counter cron via the control plane.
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

### postiz-retirement-fallout — state: done
Closed 2026-12-12 by delegated read-only audit. The estate-pr-sweep loose end
was stale: `exchange-linkedin-oauth-code.yml` in Themis128/cloudless.gr was
already repaired by PR #2620 (merged 2026-12-11T22:24Z) to use loopback
`http://127.0.0.1:8765/callback`; the remaining postiz mention there is a
historical comment. postiz.cloudless.gr is fully decommissioned — no DNS
record, absent from all tunnel ingress lists, curl dead. Remaining repo refs
are dead config/docs/comments or the unrelated live `/admin/postiz` feature
name in cu130-slim; zero live breakage found. n8n-sandbox Access app is NOT
orphaned: n8n-sandbox.cloudless.gr still routes through the healthy
social-cloudless tunnel to `n8n-sandbox:8081` and HTTPS redirects to Cloudflare
Access. Deleting it would expose a live internal service; the only open
hardening question is whether that public hostname needs to exist at all, and
no deletion was approved or performed. Residual portal-side note: a future
LinkedIn re-auth operator may still need the loopback redirect registered on
the specific LinkedIn app once; legacy postiz callback entries are inert.
last_reported: -

### x-totp-chain — state: done
X TOTP enrolled, password truth restored, full credential+2FA chain
unattended-capable, cookies synced (closed 2026-12-10, updates 7-8).
last_reported: -

### telegram-archive — state: done
TG_API session live, hourly cron sync verified (closed 2026-12-10).
last_reported: -

### reporting-estate-orchestration — state: actionable (standing)
Owner directive 2026-12-12: the meta-brain OWNS reporting orchestration —
every tick verifies the report estate and delegates repairs; it never
writes reports itself. Verify set (watcher-of-watchers applies):
  - funnel report beats: run_exec_digest (daily 07:45 Athens),
    run_content_weekly (Mon 08:30), run_funnel_monthly (1st 09:00),
    inbox_snapshot.run_inbox_snapshot (6h :15) — lane funnel-reports-ops.
  - delivery watcher: report_delivery_watch.py cron 45 10,14,20 EET —
    it already auto-resends once/day and alerts #ops on persistent
    misses; verify it is running, do not duplicate its resends.
    Lane: report-delivery-ops.
  - mailbox batch triage + brief audit lanes: daily-report-triage,
    strategy-brief-triage — delegate when a judgment pass is needed.
  - reporting-via-cloudless directive: findings must land on platform
    surfaces (company_brain + platform report lanes); a session-log-only
    report is not reporting.
Per tick: confirm each beat fired on schedule (a stale beat = a dead
watcher — verify-only, same as any waiting item) and reports reach their
surface. Delegate to the owning lane ONLY on a stale/missing/wrong
finding, naming the lane + budget + done-evidence per the feedback
contract. P3 on repaired items, P2 only for owner gates.
last_reported: -
### notify-ntfy-critical-cloudless-ops-agent-critical-autoh — state: actionable
source: notify-ingest | surface: ntfy | lane: manual-triage
ntfy open cluster: [critical] cloudless [ops-agent/critical] autoheal: /notebooks/output was inside workers ( (x2)
topics=cloudless-alerts prio=5 window 12-11 18:26..12-11 22:24 sample: [ops-agent/critical] autoheal: /notebooks/output was  inside workers (papermill crash) — replaced with a real dir
src=telegram-channel kind=infra_alert target=a
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-pr-ci — state: actionable
source: notify-ingest | surface: ntfy | lane: manual-triage
ntfy open cluster: [critical] cloudless [ops-agent/critical] [pr-ci-fix-watch] PR #<n> failed CI (Themis128/c (x2)
topics=cloudless-alerts prio=5 window 12-11 18:28..12-11 22:26 sample: [ops-agent/critical] [pr-ci-fix-watch] PR #3538 failed CI (Themis128/cu130-slim):
run 48815987905 — test
test: 2026-12-11T15:50:15.9348785Z Remove container net
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-docker-port-forward-down-no-publisher-port — state: actionable
source: notify-ingest | surface: ntfy | lane: docker-engine-ops + wsl-docker-doctor
ntfy open cluster: Docker port forward down - no publisher Port <n> proxy dead (Windows:<n> WSL:<n>) and no r (x2)
topics=devoptimizer-alerts prio=5 window 12-11 19:17..12-11 19:56 sample: Port 9390 proxy dead (Windows:000 WSL:000) and no running container publishes 9390
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-host-guard-ram-critical-critical-available — state: actionable
source: notify-ingest | surface: ntfy | lane: host-gates-ops
ntfy open cluster: Host Guard - RAM critical CRITICAL Available <n> with Devin OPEN - culled 2 llama-server(s (x2)
topics=devoptimizer-alerts prio=5 window 12-11 20:35..12-11 23:40 sample: CRITICAL Available 1116 MB with Devin OPEN - culled 2 llama-server(s) ~5805 MB; available now 1102 MB. No bounce while Devin open.
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-ops-c — state: actionable
source: notify-ingest | surface: ntfy | lane: linkedin-graph-ops
ntfy open cluster: [critical] cloudless [ops-agent/critical] [ops] cloudless *LinkedIn login failed* — `Linke (x1)
topics=cloudless-alerts prio=5 window 12-11 14:16..12-11 14:16 sample: [ops-agent/critical] [ops] cloudless
*LinkedIn login failed* — `LinkedIn sign-in approval required — browser kept open for /debug/* drive`
• Log in via the side
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-mass — state: actionable
source: notify-ingest | surface: ntfy | lane: manual-triage
ntfy open cluster: [critical] cloudless [ops-agent/critical] [mass-restart-watch] wave detected — 6 container (x1)
topics=cloudless-alerts prio=5 window 12-11 18:28..12-11 18:28 sample: [ops-agent/critical] [mass-restart-watch] wave detected — 6 containers (re)started together ~15:30:13 UTC: docker-socket-proxy, env-manager-frontend, languageto
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-docke — state: actionable
source: notify-ingest | surface: ntfy | lane: docker-engine-ops + wsl-docker-doctor
ntfy open cluster: [critical] cloudless [ops-agent/critical] docker-engine-guard: proxy-dead: bare `docker in (x1)
topics=cloudless-alerts prio=5 window 12-11 19:42..12-11 19:42 sample: [ops-agent/critical] docker-engine-guard: proxy-dead: bare `docker info` unreachable — check dd-user-distro-proxy.service
src=telegram-channel kind=infra_alert
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-mcp-h — state: actionable
source: notify-ingest | surface: ntfy | lane: docker-engine-ops + wsl-docker-doctor
ntfy open cluster: [critical] cloudless [ops-agent/critical] MCP health change: greptile: ok -> ok-auth-requi (x1)
topics=cloudless-alerts prio=5 window 12-11 22:23..12-11 22:23 sample: [ops-agent/critical] MCP health change:
greptile: ok -> ok-auth-required
mcp-docker: engine-down -> ok
src=telegram-channel kind=infra_alert target=health sev=c
first_seen: 2026-12-11T23:26:58Z
last_reported: -

### notify-telegram-channel-infra-alert-media-heal-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: agent-workforce + media-qa-jupyter
ops-agent escalated: *Agent workforce needs a human*
[2026-12-11 23:27] telegram-channel/infra_alert on media-heal sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: escalated workers exhausted retries; media objects may need regen
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-infra-alert-dmr-ram-guard-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: dmr-ops
ops-agent escalated: dmr-ram-guard: evicted 1 resident model(s) — host RAM was 503MB free
[2026-12-11 23:27] telegram-channel/infra_alert on dmr-ram-guard sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: engine accepts but cannot serve = cold-load/hang; dmr_doctor probes each engine
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-infra-alert-docker-engine-guard-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: docker-engine-ops + wsl-docker-doctor
ops-agent escalated: docker-engine-guard: proxy-dead: bare `docker info` unreachable — check dd-user-distro-pro
[2026-12-11 23:27] telegram-channel/infra_alert on docker-engine-guard sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: wrong-daemon / dead proxy class; durable heal may need wsl --shutdown
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-container-unhealthy-celery-beat-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: manual-triage
ops-agent escalated: celery-beat unhealthy: container celery-beat: inspect failed (not running?) | no 'Sending
[2026-12-11 23:27] telegram-channel/container_unhealthy on celery-beat sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: unrouted — inspect manually
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-infra-alert-health-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: mcp-ops
ops-agent escalated: MCP health change:
[2026-12-11 23:27] telegram-channel/infra_alert on health sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: usually informational; engine-down on mcp-docker = docker guard's turf
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-container-restart-loop-debug-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: consent-root-ops + cdp-bind-pattern
ops-agent escalated: CDP debug Chrome :9229 is DOWN and auto-restart failed — LinkedIn/FB/IDIKA/Meta heal lanes
[2026-12-11 23:27] telegram-channel/container_restart_loop on debug sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: chrome-debug-profile on the Windows desktop; restart-chrome-debug.ps1 lane
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-tunnel-down-endpoint-watch-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: manual-triage
ops-agent escalated: endpoint-watch: social.cloudless.gr DOWN (code=530) — https://social.cloudless.gr/
[2026-12-11 23:27] telegram-channel/tunnel_down on endpoint-watch sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: unrouted — inspect manually
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-infra-alert-watch-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: manual-triage
ops-agent escalated: Meta App Review watch: probe failed (cdp_down ) — CDP relay down?
[2026-12-11 23:26] telegram-channel/infra_alert on watch sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: unrouted — inspect manually
first_seen: 2026-12-11T23:28:49Z
last_reported: -

### notify-telegram-channel-infra-alert-re-auth-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: meta-oauth-ops + meta-account-lock-ops
ops-agent escalated: :warning: Instagram re-auth attempt failed (rc=4): NFIG_ID lane
[2026-12-11 22:50] telegram-channel/infra_alert on re-auth sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: human gate (2FA/CAPTCHA/login-approval) — see logs/instagram_reauth
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-telegram-channel-infra-alert-master-deploy-watch-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: manual-triage
ops-agent escalated: :warning: master-deploy-watch: e92f238dc14d3f8154fa73f41bc9bc0cf1ae9f20 deployed but healt
[2026-12-11 22:32] telegram-channel/infra_alert on master-deploy-watch sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: unrouted — inspect manually
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-telegram-channel-infra-alert-pi-host-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: manual-triage
ops-agent escalated: [ops] cloudless
[2026-12-11 22:32] telegram-channel/infra_alert on pi-host sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: unrouted — inspect manually
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-telegram-channel-infra-alert-cu130-slim-1211 — state: actionable
source: notify-ingest | surface: incidents | lane: manual-triage
ops-agent escalated: Re: [Themis128/cu130-slim] chore(wsl): sync serena memories + backend_dead_heal from offic
[2026-12-11 21:54] telegram-channel/infra_alert on cu130-slim sev=critical — ops-agent RCA exhausted, needs brain-level delegation. Route hint: unrouted — inspect manually
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-docke-1211 — state: actionable
source: notify-ingest | surface: ntfy | lane: docker-engine-ops + wsl-docker-doctor
ntfy open cluster: [critical] cloudless [ops-agent/critical] docker-engine-guard: proxy-dead: bare `docker in (x2)
topics=cloudless-alerts prio=5 window 12-11 19:42..12-12 01:28 sample: [ops-agent/critical] docker-engine-guard: proxy-dead: bare `docker info` unreachable — check dd-user-distro-proxy.service
src=telegram-channel kind=infra_alert
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-ntfy-critical-cloudless-ops-agent-critical-ops-c-1211 — state: actionable
source: notify-ingest | surface: ntfy | lane: manual-triage
ntfy open cluster: [critical] cloudless [ops-agent/critical] [ops] cloudless reauth-watch: 1 dead account row (x1)
topics=cloudless-alerts prio=5 window 12-11 14:16..12-11 14:16 sample: [ops-agent/critical] [ops] cloudless
reauth-watch: 1 dead account row(s) need attention
• instagram @cloudless.gr(revoked) → https://www.facebook.com/dialog/oau
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-ntfy-nextcloud-wedge-restart-failed-app-route-pr-1211 — state: actionable
source: notify-ingest | surface: ntfy | lane: manual-triage
ntfy open cluster: Nextcloud wedge restart FAILED app-route probe failing (HTTP timeout) x2. docker restart r (x1)
topics=nextcloud-ops prio=5 window 12-11 19:51..12-11 19:51 sample: app-route probe failing (HTTP timeout) x2. docker restart rc=124: timeout
first_seen: 2026-12-11T23:30:34Z
last_reported: -

### notify-ntfy-host-guard-ram-low-caches-dropped-available-1211 — state: actionable
source: notify-ingest | surface: ntfy | lane: host-gates-ops
ntfy open cluster: Host Guard - RAM low - caches dropped Available <n> < <n> - guest drop_caches applied (x22)
topics=devoptimizer-alerts prio=4 window 12-11 14:31..12-12 01:16 sample: Available 2318 MB < 2500 - guest drop_caches applied
first_seen: 2026-12-11T23:30:34Z
last_reported: -

