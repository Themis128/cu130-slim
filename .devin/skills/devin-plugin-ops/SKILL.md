---
name: devin-plugin-ops
description: Manage Devin Desktop/account plugins programmatically via the bundled devin CLI — NO browser, NO devin.ai OAuth wall. List, audit against the free-only policy, and remove paid/unwanted plugins account-wide. Use when plugins need install/removal, when paid connectors reappear, or when auditing the plugin estate. Proven 2026-12-11 — removed perplexity/corridor/contentsquare/windsor-ai account-wide in seconds after the browser lane was written off as a human gate.
---

# devin-plugin-ops

## The key fact that changes everything

Plugin management does NOT require the devin.ai web UI. The bundled CLI
(`%APPDATA%\npm\node_modules\devin\bin\devin.js`, run with node.exe) manages
plugins locally and the changes are ACCOUNT-WIDE ("affecting your cloud
sessions and other devices"). The devin.ai browser lane (Google OAuth wall)
is a dead end — never use it, never write this off as a human gate again.

## Commands (Windows side)

```
node "%APPDATA%\npm\node_modules\devin\bin\devin.js" plugins list
node ... plugins remove <name> --yes     # account-wide, --yes skips confirm
node ... plugins remove <name> --local   # this machine only
node ... plugins install <source>
node ... plugins update [name]
node ... plugins prune                   # GC content no live scope requires
```

`--force` removes even governance-required plugins (they reinstall next
session in the requiring scope — don't fight governance).

From WSL: the CLI lives on Windows — invoke the Windows node.exe against
the Windows paths, routed through the mcp-hide wrappers (popup-free-host
rule).

## Free-only policy enforcement

PAID-only connectors (never re-add): perplexity, corridor, contentsquare,
windsor-ai. They are ALSO permission-denied in `%APPDATA%/devin/config.json`
(`mcp__<name>__*`) as defense in depth — removal stops the connect-and-fail
noise; the deny rules stop any accidental use if one reappears.

`scripts/devin_plugins.py --audit` diffs the installed list against the
denied list and exits nonzero (+ auto-remove with `--fix`) if a denied
plugin is present. Windows-side script (the CLI is Windows); schedule via
schtasks or the winrun lane, not WSL cron.

## Gotchas

- `plugins remove` without `--yes` prompts interactively and aborts in
  pipes — always pass `--yes` in automation.
- Plugin MCP servers vanish from NEW sessions after removal; already-open
  sessions keep their handles until restart — don't misread that as failure.
- `slack-remote`/`figma-remote` are NOT in the denied set: slack-remote is
  free (xoxp token valid), figma is free-tier usable.
