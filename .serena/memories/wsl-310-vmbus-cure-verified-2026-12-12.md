# WSL 3.1.0 VMBus cure VERIFIED against kernel commit evidence (2026-12-12)

Closes the inferred-not-proven gap from `wsl-dd-rootcauses-both-deployed-2026-12-12`.

## Proof chain (all verified live on GitHub)

1. microsoft/WSL#42029 thread: maintainer chemwolf6922 (2026-10-23):
   "I identified and reproed a kernel vmbus deadlock that could cause this
   problem" — internal escalation, assignee chessturo.
2. microsoft/WSL2-Linux-Kernel commit e87370d (2026-11-18):
   `Merge fix/hv-rescind-race/6.18 into v6.18.64` — a NINE-commit bundle
   squarely on the deadlock mechanism:
   - `vmbus: allow rescind messages to be handled concurrently` (the core
     serialization deadlock)
   - `vmbus: fix the rescind ownership protocol for sub channels`
   - `vmbus: don't free a channel that the rescind handler owns`
   - `hv_netvsc: do not wait forever for the host on a rescinded channel`
     (= the stuck vmbus_open / ~1950 queued offers of #41777)
   - `hv_netvsc: abort primary channel NVSP waits on rescind` + 4 more.
3. That kernel (6.18.64.2) is what WSL 3.1.0 ships (PR #42491) and what
   OFFICE now runs (`uname -r` verified).

Conclusion: 3.0.5 carried only the init-lock race fix (#42099); the RESCIND
race proper — the actual wedge mechanism behind WSAETIMEDOUT/fsbridge — is
fixed in the kernel we now run. Confidence the recurrence class is cured:
high. Empirical watch (mass-restart wave counts) still stands as final proof.

## Bonus findings in the same kernel

- `fix/virtiofs-clamp-max-pages-dma` + `fix/virtiofs-dax-hang` merged into
  6.18.64 — upstream virtiofs is being actively fixed. The estate keeps
  virtiofs DISABLED (.wslconfig 2026-11-26: breaks docker-desktop bootstrap);
  do not re-enable without a maintenance window + rollback plan, but the
  upstream trajectory means re-evaluation may be worthwhile in 2027-Q1 —
  the 9p plane is the load behind fsbridge pressure.
- `hv_unfair_spinlocks` cmdline param added in 6.18.64.2 (ARM64-oriented
  latency tuning, default off) — not relevant to x64 OFFICE.

## Status of the full chain

Both root causes closed + verified: kernel rescind race (3.1.0, commit-proven)
+ DD memory-compaction sabotage (4.101+, live on 4.102.0). Remaining open item
is ONLY the empirical watch; no further action available or needed.
