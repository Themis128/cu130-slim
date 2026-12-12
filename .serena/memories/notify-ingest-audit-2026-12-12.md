# notify-ingest audit — 2026-12-12

Meta-brain delegated read-only audit findings (00:35Z):

- The ingest lane itself is healthy: fresh `last-ingest.json`, ops_incidents surface healthy (17 escalated / 0 open at audit time), staged dedup behaving.
- gmail-devinwatch is a REAL dead lane: `watches.log` ends with Ctrl-C around Nov 25 and the Windows-side DevinGmailWatch/thread-watch runner is absent. Restart belongs to the gmail-telegram-watch skill lane on Windows; ledger item `gmail-devinwatch-dead-lane` carries it forward.
- report-delivery watcher was healthy at 493m but has a deterministic overnight false-positive window because the 600m liveness limit is shorter than the 20:45→10:45 EET gap.
- 148 ntfy open clusters are real but mostly dedup-contained noise around host memory pressure and restart/deploy waves; no blanket purge without live verification. Host RAM pressure remains actionable under `notify-ntfy-host-guard-ram-low-caches-dropped-available-1212`.
