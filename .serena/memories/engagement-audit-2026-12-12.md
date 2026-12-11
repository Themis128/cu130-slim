# Engagement audit findings — 2026-12-12 (interactive Devin session, owner-requested)

Full-truth audit of engagement_actions + follower_snapshots, ground-truthed against live APIs.

## Resolved
- **Repost dead-pipe FIXED via PR #3594** (feat/serena-repost-review, auto-merge armed, branch updated 2026-12-12 ~00:50 UTC): serena gate review extended to reposts — previously every repost expired at the 48h gate TTL unacted (twitter 103 expired/0 acted, instagram 28/0, linkedin 34/0) because serena review only drained gated COMMENTS and the human never clicks the gate. Watch first acted reposts land within a day of deploy; dispatch guard already accepts approved_via='serena_review'.
- **Docker Desktop was wedged** (user-session GUI dead, only services stub PID; engine pipe missing). Relaunched `C:\Users\tbaltzakis\AppData\Local\Programs\DockerDesktop\Docker Desktop.exe` — engine back, all social containers restarting. If engagement lanes went quiet for hours before 2026-12-12 00:20 UTC, this is why.

## Verified NON-issues (do not re-investigate)
- **follower_snapshots are NOT corrupted/interleaved** — rows key on social_account_id; per-account series are clean (instagram cloudless.gr 15→16→17 steady growth; linkedin 876→882 in 7d). Platform-grouped queries MIX multiple accounts (IG personal vs cloudless.gr, threads t_baltzakis vs cloudless.gr, FB profile vs page) — that is a reporting artifact, not data corruption.
- **Twitter followers = 0 is REAL** — verified via live API /2/users/me: @TBaltzakis followers_count=0, following 22, 46 tweets. Not a scrape failure. X growth is a real gap for the funnel, not a data bug.
- **FB engagement silence is owner directive** — scheduled FB engagement reverted deliberately (PR #3347 closed unmerged); FB stays manual-only. X engagement disabled because free tier is write-only — both confirmed in force, do not re-add.

## Open diagnosis (not fixed, priority order)
1. **LinkedIn like failures self-healing** — `ui_like: no-like-button` (49 all-time) + `rate_limited` (34): daily acted/failed flipped from ~1:15 (Dec 5-9) to 11:4 (Dec 11). Residual no-like-button (~3/day) likely dead/deleted post permalinks or reshared-card layouts — candidates for definitive-skip classification instead of retry churn, low priority.
2. **Zero comments outside LinkedIn, ever** — scoring rarely reaches the comment tier on IG/tiktok/bluesky: posts are short or textless, and textless posts are hard-capped at like/repost in queue_engagement (by design — comments can't be grounded). If the owner wants IG comments, the path is ICP-scored warmup comments on text-rich IG captions, not engine changes.
3. **Threads is a dead lane end-to-end** — no ingest task exists (ING_LI/FB/IG/TT/X/bsky only), the actor supports ONLY comment/reply (no like/repost API endpoint), zero candidates and zero acts ever recorded. Phone-ADB threads lane (threads-engage-pass) acts are never written back to engagement_actions. Recommendation: deprioritize — threads cloudless.gr has 1-2 followers; building an ingest lane is low-ROI vs LinkedIn engine.
4. **Phone-lane acts invisible in analytics** — IG/tiktok phone-ADB + PWA acts that succeed are recorded by the engine lanes, but pure-phone lanes (threads, fb manual) never write engagement_actions. Any cross-surface engagement ROI reporting is blind to them.

## Multi-lane collision lesson (proven live this session)
Shared-checkout serena edits were wiped mid-session by a parallel lane's restore step before the worktree copy — BUT the orphaned-work recovery lane had already harvested the identical edits into PR #3594 (diff byte-for-byte the implementation, including the comment text). The recovery system works; the collision window is real. Tighten the edit→copy→restore chain into as few commands as possible.