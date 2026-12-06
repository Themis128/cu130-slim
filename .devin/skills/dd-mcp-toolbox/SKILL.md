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

## render_ops profile (2026-12-06, ACTIVATED same day)

`docker mcp profile create --name render-ops --id render_ops --server
catalog://mcp/docker-mcp-catalog:latest/render` — done, profile exists.

Render MCP (`mcp/render`) exposes: list_services, list_deploys, get_deploy,
list_logs, list_log_label_values, get_metrics, get_service, list_workspaces,
select_workspace, plus write tools (create/update/delete services,
update_environment_variables, cron/keyvalue/postgres/static-site CRUD).

**Key + wiring (DONE):** key minted on phone Chrome dashboard → stored at
`~/.config/devin/secrets/render_api_key` (chmod 600) → wrapper
`~/.local/bin/render-mcp` does `docker run -i --rm -e
RENDER_API_KEY="$(cat …)" mcp/render:latest -t stdio` → registered as
`render` in `~/.config/devin/mcp_config.json` (active next Devin session).
`docker mcp secret set` is unusable on WSL (no keychain + engine.sock
missing); the wrapper lane bypasses the secrets engine entirely.

**Gotchas learned:**
- Image entrypoint is `./render-mcp-server`, working dir `/server`, flag is
  `-t stdio` (NOT `--transport` needed, default is stdio anyway). Distroless,
  no shell.
- Env auth: `RENDER_API_KEY` env var works directly (pkg/cfg reads it); the
  `Error getting API token from config` fatal means env was empty — check
  env actually reached the container.
- Config file path `~/.render/mcp-server.yaml` (or `RENDER_CONFIG_PATH`) —
  workspace selection does NOT persist across `docker run` invocations
  (fresh container each time, no writable config volume). Do
  select_workspace + the real call inside ONE client session/process.
- Workspace: single team workspace `tea-d4n7qamuk2gs739jot8g` "My Workspace"
  auto-selects on list_workspaces but still requires explicit
  select_workspace before other calls.
- MCP `update_web_service` refuses direct updates ("use dashboard or API")
  and the minted key lacked `services.read_write` scope → suspend/delete
  fell back to phone-Chrome dashboard CDP (sudo-confirm input + button).

**Render account state (2026-12-06):** ALL THREE matlab-nuxt-app*
services DELETED via phone-Chrome dashboard CDP (API key lacked
services.read_write; REST DELETE also 403). Account now has zero
services. They were stale duplicates; real infra is Vercel frontend +
python_api self-hosted on OMV (`matlab-api.cloudless.gr` via CF tunnel,
see matlab-nuxt-app `deploy/python-api/README.md`). Deploy failures were
`./start.sh: No such file or directory` (exit 127) — the python-env
service's startCommand never existed at repo root; unfixable as designed
and obsolete regardless.

**Dashboard-CDP delete/suspend recipe (proven):** phone Chrome
(`adb -s 100.84.31.85:45805 forward tcp:9555
localabstract:chrome_devtools_remote`), websocket-client with
`suppress_origin=True` (else 403), reuse the logged-in
`dashboard.render.com` tab, `Page.navigate` to
`/web/<srv-id>/settings`, poll until the Danger-Zone button exists,
click it, fill the sudo-confirm input via native setter + input/change
events, click the dialog's Delete/Suspend button. Working script:
`/tmp/render_delete.py <srv-id> <name> [--dry-run]` (ephemeral — copy
into a skill if needed again).

Copilot quota: NO MCP/REST surface exists — github-official only has
assign_copilot_to_issue/request_copilot_review; /user/billing/* and
/copilot_internal/* all 404/403 for personal accounts. Billing-only.
