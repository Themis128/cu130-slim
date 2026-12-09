#!/usr/bin/env bash
# Serena MCP launcher — self-locating so one .devin/mcp_config.json entry works
# on every surface (office host WSL checkout, Devin VM checkout, worktrees).
# Canonical install per serena docs: `uv tool install -p 3.13 serena-agent`
# (git-main uvx lane is explicitly discouraged upstream); falls back to the
# PyPI uvx lane when the installed binary is missing.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$here"
while [ "$root" != "/" ]; do
  if [ -d "$root/social-automation" ]; then break; fi
  root="$(dirname "$root")"
done
[ -d "$root/social-automation" ] || root="${PWD}"

# node is required by the typescript language server; nvm installs are not on
# non-interactive PATH — probe the common locations before giving up.
if ! command -v node >/dev/null 2>&1; then
  for nodedir in "$HOME"/.nvm/versions/node/*/bin /usr/local/bin /opt/node/bin; do
    if [ -x "$nodedir/node" ]; then export PATH="$nodedir:$PATH"; break; fi
  done
fi

if command -v serena >/dev/null 2>&1; then
  exec serena start-mcp-server --context ide-assistant --project "$root" --transport stdio
fi
exec uvx --from serena-agent serena start-mcp-server \
  --context ide-assistant --project "$root" --transport stdio
