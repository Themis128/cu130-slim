# WSL VMBus deadlock / fsbridge poison — online research (2026-12-12)

Researched the recurring estate failure class: WSAETIMEDOUT/WSAENOBUFS on new
wsl.exe sessions while existing sessions survive, docker-desktop fsbridge
poisoning (empty hashed bind mounts), mass-restart waves. Host: OFFICE,
S0 Modern Standby capable, always-on automation, WSL 3.0.5.0 / kernel
6.18.58.1-1, Windows 10.0.26340.

## Verdict: known Microsoft bug class, partially fixed upstream

- Root cause (microsoft/WSL#41777, author streamed /dev/kmsg + sysrq while
  wedged): guest VMBus offer/rescind DEADLOCK — hv_pri_chan workqueues stuck
  behind each other, device offers queue (~1950), new hvsocket channels never
  open. Trigger: Modern Standby resume device re-offer/rescind churn.
  #41286 documents the identical host profile as ours (always-on automation,
  S0, headless wsl.exe scheduled tasks, long-lived MCP bridge processes).
- WSL 3.0.5 kernel (our current) shipped the first offer/rescind race fix
  (#42099) — but issues #42029/#42006 are STILL OPEN, the fix is partial.
  Our continued flaps on 3.0.5.0 are consistent with upstream reality, not
  a local misconfiguration.
- **WSL 3.1.0 pre-release shipped 2026-12-11 (yesterday)** — per Phoronix
  "very heavy on bug fixes, dozens". `wsl --update --pre-release` is the
  upstream-blessed next step. NOTE: the new build only takes effect on the
  next WSL VM launch, so updating pairs naturally with the already-recommended
  `wsl --shutdown` maintenance window — one disruption, both fixes.

## Actionable solutions found online (in priority order)

1. `wsl.exe --update --pre-release` (3.1.0) during the next sanctioned
   shutdown window. Verify with `wsl --version` post-boot.
2. Power mitigation (free, low-risk, documented in Fix-ModernStandby and
   Microsoft Learn ACS docs): disable "Networking connectivity in standby"
   (powercfg / registry 238C9FA8\f15576e8 AC+DC = 0). Fewer device
   re-offer/rescind cycles at resume = less deadlock exposure. Optional
   companions: HiberbootEnabled=0, wake timers off. This is a HOST power
   decision — surface to owner before applying.
3. Diagnostics next wedge: `collect-wsl-logs.ps1 -LogProfile hvsocket`
   captures exactly what microsoft/WSL#42029 asks for — capture THEN shutdown,
   and upvote/report with logs. Script ships with WSL GitHub repo.
4. CORRECTION to estate practice: microsoft/WSL#41286 proves
   `wsl --terminate` can itself INDUCE the new-session death. The 2026-11-22
   manual-rebind lane (terminate docker-desktop first) carries that risk —
   prefer pure rebind without terminate when docker-desktop sessions still
   answer; terminate only when already dead.
5. wslkit (wslkit.github.io) is a third-party guard tool that auto-runs
   `wsl --shutdown` on resume when wedges are detected — our own
   wsl-resume-heal.ps1 already covers this pattern; no adoption needed.

## What does NOT exist online

No userspace or registry cure for the deadlock itself — every source agrees
only kernel-side fixes (3.0.5 partial, 3.1.0 candidate) address root cause.
`wsl --shutdown` remains the only recovery once wedged; the estate's manual
rebind lane (mem: home-ops AGENTS 2026-11-22) is still the best
no-shutdown mitigation for the fsbridge symptom specifically.

Lanes: wsl-fsbridge-ops, wsl-docker-doctor, windows-host-ops, host-resource-ops.
