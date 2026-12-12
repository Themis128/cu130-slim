# Online solutions — quality-gate DMR fallback, compose DNS, squash-synced master (2026-12-12)

Researched after owner instruction "check online for solutions". Serena-first loop: prior memories `mem:docker-wsl-outage-online-research-2026-12-12`, `mem:dmr-watch-stale-probe-container-2026-12-12`, and `mem:all-queries-via-serena` were read before probing/writing.

## DMR hangs / publish quality gate

Key upstream fact: Docker's Model Runner design blog says the API server intentionally holds in-flight requests until RAM/VRAM resources are available instead of returning 503. Docker model-runner issue #1014 (open) confirms multi-model memory pressure can fail or leave requests waiting because automatic unloading is imperfect. Docker docs say models idle-unload after ~5 minutes, and Docker Desktop 4.44 added insufficient-resource warnings plus request inspection.

Implication for SocialAuto: a wedged/resource-starved DMR call is not a fast-failing dependency. Client-side timeout must be part of the fallback contract. `call_inference` already has a provider fallback chain, but schema calls into DMR can wait up to 180s before the fallback is even attempted, and the publish quality pipeline performs several schema calls (NLP rewrite, SEO meta, improve rounds), so the outer publish gate can expire first.

Best-fit online pattern: ordered fallback chain with explicit timeout eligibility; request hedging is optional but not necessary here. Hedging is appropriate only for idempotent read-like completions and duplicates cost; publish-gate copy improvement is idempotent, but a conservative fallback-after-timeout is cheaper and sufficient.

Action: thread a bounded per-call timeout through the publish quality pipeline into `call_inference`/`call_dmr_chat`, then let the existing fallback chain reach Cloudflare quickly when DMR is wedged. Do not bypass the publish gate.

## dev-* compose DNS/container churn

Docker Compose networking docs confirm service-name DNS depends on containers being attached to the same compose network. Online WSL2/Docker Desktop reports show the default implicit network can sometimes fail DNS resolution; a proven workaround is an explicit bridge network. Another reported fix is pruning stale networks. In our incident `dev-social-postgres`/`dev-redis` were stuck Created while `dev-social-api` exited with `socket.gaierror`; therefore first verify network attachment/topology before treating it as app code. Mesh still owns restarts/recreates; meta-brain should only journal the diagnosis/recommendation.

## Git master divergence after squash-merged serena memory PRs

Online git guidance matches the local evidence: rebase normally skips patch-identical commits, but squash merges combine several commits into one new commit, so patch-id matching often fails and reapplying the original branch creates conflicts. Once the content is already upstream, the correct move is not semantic conflict resolution; move the branch to the upstream tip and carry only truly new commits forward.

Verified non-interactive method: `git rebase --onto origin/master master` while on master uses an empty replay range and moves the checked-out branch to `origin/master`. Safety requirements used here: clean tree, backup branch first, verify `git diff origin/master master` shows no unique memory content, never `git reset --hard`, never push master. This resolved the redundant serena-memory commit chain after PRs #3702/#3703.

## WSL/fsbridge

Detailed upstream research already landed in `mem:docker-wsl-outage-online-research-2026-12-12` and `mem:wsl-vmbus-deadlock-online-research-2026-12-12`: WSL 3.0.5 has only a partial VMBus fix, WSL 3.1.0 prerelease is the next upstream candidate, hvsocket logs should be captured before shutdown, and controlled `wsl --shutdown` remains the only full recovery once wedged. Host power/VMM changes are owner/mesh decisions, not autonomous meta-brain actions.
