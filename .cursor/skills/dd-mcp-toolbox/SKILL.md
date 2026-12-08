---
name: dd-mcp-toolbox
description: >-
  Drive the Docker Desktop MCP Toolkit from WSL — the persistent stdio
  gateway driver (78 tools: github-official, playwright, context7, resend),
  the direct single-server bypass for when the secrets engine wedges, and
  the PR-sweep runner. Use when the IDE's mcp-docker handle is dead, when
  batch toolbox calls are needed in one session, or when gateway secret
  resolution hangs. Complements docker-mcp-ops (which covers WSL↔Windows
  profile sharing) — this skill is the runtime driver layer.
---

# DD MCP toolbox — runtime drivers

`docker-mcp-ops` explains *why* the shared profile works; this skill is
*how to actually drive it* from scripts.

## The one rule that matters

**The gateway is per-connection.** `docker.exe mcp gateway run` serves
stdio; when your process exits or the pipe closes, the gateway dies and
all per-server state (including the playwright browser) resets. Batch
every tool call for a task inside ONE process.

## scripts/dd_mcp_daemon.py — gateway driver

```python
import sys; sys.path.insert(0, ".../dd-mcp-toolbox/scripts")
from dd_mcp_daemon import connect

g = connect(profile="github")          # boots gateway + initialize (~2.5 min!)
g.tool_text("github-official__list_pull_requests",
            {"owner": "Themis128", "repo": "cu130-slim", "state": "open"})
```

Gotchas (learned the hard way):

- **Boot is ~2.5 min** — the gateway enumerates the full 313-server catalog
  before answering `initialize`. Always `timeout>=300` on that call.
- Tool names are `server__tool` prefixed: `github-official__update_pull_request_branch`,
  `playwright__browser_run_code_unsafe`.
- `DOCKER_HOST=tcp://localhost:2375` (dockersock-bridge) — set automatically.
- If boot hangs past 5 min, suspect the **`/mnt/c` 9p fsbridge** — it kills
  the Windows-side `docker.exe` spawn mid-boot. `ls /mnt/c` to verify; it
  self-recovers, then retry (wsl-fsbridge-ops has the heal procedure).

## scripts/mcp_standby.py — engage any standby catalog server from WSL

77 fleet-relevant catalog servers are on standby (dynamic-tools feature
enabled → mcp-find/mcp-add/mcp-remove engage on demand). This driver calls
them WITHOUT the gateway or secrets engine:

```bash
python3 mcp_standby.py list                    # readiness matrix (env gaps)
python3 mcp_standby.py tools <server>          # its tool names
python3 mcp_standby.py call <server> <tool> '<json-args>'
```

Images → `direct_server_mcp.connect()` (env injected from `.env` via the
STANDBY map: slack/sentry/stripe/resend/mongodb/redis/notion/grafana/
google-maps/gmail-mcp/linkedin/aws-pricing/github*/dockerhub/playwright/
kubernetes/render + free ones). Remotes → built-in streamable-http client
(docker-docs, all 15 cloudflare-*, linear, context7, notion-remote,
sentry-remote, stripe-remote, prisma-postgres). Verified live 2026-12-08:
docker-docs + github-official engage clean. Secrets for the gateway lane
are auto-seeded by `~/scripts/mcp_seed_standby_secrets.sh` (called from
mcp-toolkit-heal every 5min, `docker pass ls`-gated — `mcp secret ls`
hangs on upstream resolver bug mcp-gateway#551).

## scripts/direct_server_mcp.py — secrets-engine bypass

When Docker Desktop's secrets resolver is wedged (gateway tools hang,
`docker mcp secret` fails), spawn the catalog image directly — secrets
come from env vars you pass, engine doesn't need the secrets store:

```python
from direct_server_mcp import connect_github, DirectMcp

g = connect_github(pat)                     # github-mcp-server, ~seconds
g.tool_text("list_pull_requests", {...})    # names UNPREFIXED

# or any image:
DirectMcp(image="mcp/context7:latest", env={})
```

Differences: unprefixed tool names, instant boot, `--rm` container tied to
the process. Get the PAT from `GITHUB_TOKEN` in `.env` — never print it.

## scripts/pr_sweep_toolbox.py — PR treadmill via toolbox

```bash
cd ~/cu130-slim
GITHUB_TOKEN=$(grep -oP '^GITHUB_TOKEN=\K.*' .env) \
  python3 .devin/skills/dd-mcp-toolbox/scripts/pr_sweep_toolbox.py [--direct]
```

Lists open PRs → `pull_request_read` `get_status` per PR →
`update_pull_request_branch` on every non-failing one. `--direct` takes
the bypass lane. `gh` CLI remains the preferred sweep when healthy; this
is for when the user asks for the toolbox explicitly or `gh` auth is off.

## playwright lane patterns

- `playwright__browser_run_code_unsafe` takes `{"code": "async (page) => {...}"}`
  — return `JSON.stringify(obj)` and parse it back.
- Use real locators (`page.getByRole`, `input[name=email]`), NOT aria-refs
  from `browser_snapshot` — refs flake on 5s timeouts.
- `browser_navigate` first for heavy pages; `run_code_unsafe`'s default
  nav timeout is tighter.
- Browser resets between sessions — never split a login flow across runs.

## Verified toolbox (2026-11-29, profile `github`)

github-official (44 tools) · playwright (23) · context7 (2) ·
resend send-email · 8 gateway meta-tools.

## render_ops profile (2026-12-06)

`docker mcp profile create --name render-ops --id render_ops --server
catalog://mcp/docker-mcp-catalog:latest/render` — done, profile exists.

Render MCP (`mcp/render`) exposes: list_services, list_deploys, get_deploy,
list_logs, list_log_label_values, get_metrics, get_service — enough to
diagnose matlab-nuxt-app deploy failures + memory restarts without the
dashboard.

**Only missing piece: `render.api_key` secret** (env `RENDER_API_KEY`,
keys look like `rnd_…`, minted ONLY at dashboard.render.com → Account
Settings → API Keys — Render has no API to create API keys). Two lanes
to activate:

1. Secrets engine up: `docker mcp secret set render.api_key` (stdin).
2. Engine wedged (current state — engine.sock missing): bypass lane
   `direct_server_mcp.py` / `DirectMcp(image="mcp/render:latest",
   env={"RENDER_API_KEY": "..."})` — never print the key.

Copilot quota: NO MCP/REST surface exists — github-official only has
assign_copilot_to_issue/request_copilot_review; /user/billing/* and
/copilot_internal/* all 404/403 for personal accounts. Billing-only.
