# Infrastructure Automation MCP Layer

Added 2026-12-07. The agent-facing operations surface for the physical estate —
audited, inventory-driven tools instead of improvised SSH/shell lanes.

## Servers

| Server | Binary (OFFICE WSL2) | Tools | Reaches |
|---|---|---|---|
| `infrastructure` | `~/.local/share/infrastructure-mcp/infrastructure-mcp` (v0.8.1, [radumalica/infrastructure-mcp](https://github.com/radumalica/infrastructure-mcp)) | 37 | office-wsl, omv, omv-ubuntu over SSH |
| `kubernetes` | `~/.local/share/k8s-mcp/kubernetes-mcp-server` (v0.1.3, [containers/kubernetes-mcp-server](https://github.com/containers/kubernetes-mcp-server)) | 21 | omv k3s via `~/.kube/config` |

## Registration surfaces

- `.devin/mcp_config.json` — Devin sessions on the repo (#3183)
- `.mcp.json` (repo root) — the universal discovery file; Claude Code and
  other MCP-aware agents auto-load it when opening the repo (#3184)

**Host-bound by design**: the binaries and inventory live in the OFFICE WSL2
filesystem. Agents running inside that WSL2 environment get the full surface;
cloud sessions see the registration but have no useful targets there —
`office-wsl` means literally localhost on OFFICE.

## Inventory (`~/.local/share/infrastructure-mcp/inventory.yaml`)

- `office-wsl` — localhost SSH (openssh-server in Ubuntu-24.04, key `~/.ssh/id_rsa`)
- `omv` / `omv-ubuntu` — 100.74.191.58 over tailscale, key `~/.ssh/omv_id_rsa`
  (known_hosts needs UNHASHED entries — the Go knownhosts lib chokes on
  Ubuntu's default hashed format; fixed with ssh-keyscan append)

## Safety posture

- Raw escape hatches (`run_command`, `docker_exec`) are DISABLED — agents act
  through audited named tools only: docker_ps/stats/logs/restart, disk/cpu/
  memory usage, inventory health.
- Mutating ops require explicit `confirm: true` — verified in battle testing.
- Unknown targets/containers get clean structured refusals, not crashes.

Battle-tested 2026-12-07: 15/15 lanes pass. omv calls cross tailscale+SSH in
~1.3s; local calls are ms-fast. Test harness: `/tmp/battletest-mcp.py` pattern
(python stdio client; note `docker_logs` param is `tail`, not `lines`).

## First production use

The same night it was installed, the infra MCP root-caused the Docker Desktop
crash loop: `cpu_usage(office-wsl)` = 89% saturation + `docker_stats` exposed
comfyui spinning at 310% CPU idle and browser sidecars at 150% — the probe-timeout
death chain behind 5 engine deaths. See the CPU-cap regime section in
`docs/application-architecture.md`.

## Serena HTTP lane revival runbook (2026-12-07)

Serena on the Windows host runs in two shapes: IDE-spawned stdio servers
(per-client, managed by the IDE) and the shared HTTP lane agents use. The
HTTP lane died silently and its original launcher was never persisted — the
facade bridge (:9123) is lost reconstruction work. What now exists:

- `C:\Users\tbaltzakis\devin-scripts\serena-serve.ps1` — idempotent launcher:
  exits if :9121 already listens, otherwise starts
  `serena start-mcp-server --transport streamable-http --host 127.0.0.1 --port 9121 --agent-interface repl`
  hidden via mcp-hide.pyw
- Scheduled task `SerenaHttpWatchdog` — every 5 min, conhost --headless,
  S4U (runs logged-out). Self-healing: any death is corrected within 5 min.

Verified serving 2026-12-07: MCP initialize handshake 200 over SSE.
