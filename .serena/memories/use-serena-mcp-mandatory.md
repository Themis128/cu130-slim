# Serena MCP — MANDATORY for all code work in this repo

Owner directive 2026-12-04: ALWAYS use the Serena MCP server for code
navigation and editing in cu130-slim — do not fall back to grep/read-first
exploration unless Serena genuinely lacks the capability.

## Topology (critical)

- Serena runs on the **Windows 11 host**, indexing `C:\Users\tbaltzakis\cu130-slim`
  — a STALE duplicate checkout (behind master).
- The checkout the Docker stack + watchdogs actually use is the **WSL**
  `~/cu130-slim` (= `/home/tbaltzakis/cu130-slim`). When Serena's view
  disagrees with WSL files, trust WSL for production state; use Serena for
  symbol-level navigation and port edits back.
- Session: call `initial_instructions` → use returned `session` id on every
  tool call. `activate_project` to switch projects (cloudless.gr is at
  `D:\cloudless.gr`).

## Tool cheat-sheet

- `find_symbol` (name_path, include_body) — locate symbols
- `get_symbols_overview` — file symbol map without reading bodies
- `find_referencing_symbols` — impact analysis before edits
- `search_for_pattern` — regex across project when symbol lookup fails
- `replace_symbol_body` / `replace_content` / `replace_in_files` — edits
  (replace_in_files has dry_run mode — use it for risky multi-file edits)

Prefer Serena over raw file reads: it returns symbol-scoped content and
reference graphs, which is cheaper and more accurate for this large repo.