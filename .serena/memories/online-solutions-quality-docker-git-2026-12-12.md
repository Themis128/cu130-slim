# Online solutions — quality-gate DMR fallback, compose DNS, squash-synced master (2026-12-12)

Researched after owner instruction "check online for solutions". Serena-first loop: prior memories `mem:docker-wsl-outage-online-research-2026-12-12`, `mem:dmr-watch-stale-probe-container-2026-12-12`, and `mem:all-queries-via-serena` were read before probing/writing.

## DMR hangs / publish quality gate

Key upstream fact: Docker's Model Runner design blog says the API server intentionally holds in-flight requests until RAM/VRAM resources are available instead of returning 503. Docker model-runner issue #1014 (open) confirms multi-model memory pressure can fail or leave requests waiting because automatic unloading is imperfect. Docker docs say models idle-unload after ~5 minutes, and Docker Desktop 4.44 added insufficient-resource warnings plus request inspection.

Implication for SocialAuto: a wedged/resource-starved DMR call is not a fast-failing dependency. Client-side timeout must be part of the fallback contract. `call_inference` already has a provider fallback chain, but schema calls into DMR can wait up to 180s before the fallback is even attempted, and the publish quality pipeline performs several schema calls (NLP rewrite, SEO meta, improve rounds), so the outer publish gate can expire first.

Best-fit online pattern: ordered fallback chain with explicit timeout eligibility; request hedging is optional but not necessary here. Hedging is appropriate only for idempotent read-like completions and duplicates cost; publish-gate copy improvement is idempotent, but a conservative fallback-after-timeout is cheaper and sufficient.

Action: thread a bounded per-call timeout through the publish quality pipeline into `call_inference`/`call_dmr_chat`, then let the existing fallback chain reach Cloudflare quickly when DMR is wedged. Do not bypass the publish gate.

2026-12-12: publish-gate inference budget fix landed via PR #3711 — quality pipeline now bounded by `time_budget_s` + `PUBLISH_GATE_INFERENCE_TIMEOUT_S=25s`; a hung DMR inference now fails open as `gate_infra_timeout` inside the publish-gate budget instead of producing infinite 900s publish defers.

## dev-* compose DNS/container churn

Docker Compose networking docs confirm service-name DNS depends on containers being attached to the same compose network. Online WSL2/Docker Desktop reports show the default implicit network can sometimes fail DNS resolution; a proven workaround is an explicit bridge network. Another reported fix is pruning stale networks. In our incident `dev-social-postgres`/`dev-redis` were stuck Created while `dev-social-api` exited with `socket.gaierror`; therefore first verify network attachment/topology before treating it as app code. Mesh still owns restarts/recreates; meta-brain should only journal the diagnosis/recommendation.

## Git master divergence after squash-merged serena memory PRs

Online git guidance matches the local evidence: rebase normally skips patch-identical commits, but squash merges combine several commits into one new commit, so patch-id matching often fails and reapplying the original branch creates conflicts. Once the content is already upstream, the correct move is not semantic conflict resolution; move the branch to the upstream tip and carry only truly new commits forward.

Verified non-interactive method: `git rebase --onto origin/master master` while on master uses an empty replay range and moves the checked-out branch to `origin/master`. Safety requirements used here: clean tree, backup branch first, verify `git diff origin/master master` shows no unique memory content, never `git reset --hard`, never push master. This resolved the redundant serena-memory commit chain after PRs #3702/#3703.

## WSL/fsbridge

Detailed upstream research already landed in `mem:docker-wsl-outage-online-research-2026-12-12` and `mem:wsl-vmbus-deadlock-online-research-2026-12-12`: WSL 3.0.5 has only a partial VMBus fix, WSL 3.1.0 prerelease is the next upstream candidate, hvsocket logs should be captured before shutdown, and controlled `wsl --shutdown` remains the only full recovery once wedged. Host power/VMM changes are owner/mesh decisions, not autonomous meta-brain actions.

## GitHub PR state / coverage gates (PR #3672 research)

GitHub's documented `mergeStateStatus` meanings are precise: `DIRTY` means the merge commit cannot be created because of conflicts, `BEHIND` means strict up-to-date protection requires a branch update, `BLOCKED` means required checks/reviews/conversations are unresolved, and `UNKNOWN` only means GitHub has not finished computing mergeability. Do not treat transient `UNKNOWN`/`BLOCKED` while checks are queued as a conflict.

For busy branches, GitHub's canonical answer to the "update branch, rerun CI, another PR lands first" treadmill is a merge queue. That feature is not applicable to this repository's current ownership shape because merge queues are for public repositories owned by organizations (or private organization repositories on Enterprise Cloud); cu130-slim is a public user-owned repository. Practical lane here remains the existing pr-watch/pr-sweep conveyor plus semantic conflict resolution in a worktree.

Coverage best practice agrees with the repo's current direction: total coverage alone is weak, so gate PR-added files and measure changed-line/diff coverage. The backend workflow already enforces the 80% new-file floor and publishes a diff-cover report; the correct repair for a coverage ratchet failure is targeted boundary tests in the changed modules, never weakening gates or adding unrelated coverage padding.
