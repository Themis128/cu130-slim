#!/usr/bin/env python3
"""serena_worktree.py — automate the nested-worktree + dedicated-serena-server lifecycle.

Pattern (proven on cloudless.gr PR #2570, recipe in serena memory
`serena-tool-schema-gotchas`): a git worktree INSIDE the serena project's
root passes path confinement, and a per-worktree MCP server entry
(`--project <worktree>`) gives HARD confinement — the shared checkout is
physically unreachable through it.

Commands:
  list                          nested worktrees + serena-wt-* mcp entries + drift
  add  <repo> <name> [ref]      git worktree add → bootstrap .serena → mcp entry
  retire <repo> <name>          remove worktree + mcp entry (+ branch if merged)

repo = the project root serena is registered on (e.g. ~/cloudless.gr).
mcp config defaults to .devin/mcp_config.json in the cu130-slim checkout.

Usage:
  serena_worktree.py list
  serena_worktree.py add ~/cloudless.gr my-branch origin/main
  serena_worktree.py retire ~/cloudless.gr my-branch [--delete-branch]
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

MCP_CONFIG = Path(__file__).resolve().parents[4] / ".devin" / "mcp_config.json"
SERVER_PREFIX = "serena-wt-"
WT_DIR = ".worktrees"


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    if check and r.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def load_mcp(path: Path) -> dict:
    return json.loads(path.read_text())


def save_mcp(path: Path, cfg: dict) -> None:
    path.write_text(json.dumps(cfg, indent=2) + "\n")


def wt_path(repo: Path, name: str) -> Path:
    return repo / WT_DIR / name


def server_name(name: str) -> str:
    return SERVER_PREFIX + name.replace("/", "-").replace("_", "-")


def bootstrap_serena(repo: Path, wt: Path, name: str) -> None:
    """Copy the parent .serena/project.yml, retargeted to this worktree."""
    dst = wt / ".serena"
    dst.mkdir(exist_ok=True)
    src_yml = repo / ".serena" / "project.yml"
    if src_yml.exists():
        text = src_yml.read_text()
        text = re.sub(r'project_name: ".*"', f'project_name: "{repo.name}-wt-{name}"', text, count=1)
        # A worktree-rooted server can't see siblings — the dual-checkout prompt is moot.
        text = re.sub(r'initial_prompt: >-\n(?:  .*\n)+', 'initial_prompt: ""\n', text)
        (dst / "project.yml").write_text(text)
    else:
        (dst / "project.yml").write_text(
            f'project_name: "{repo.name}-wt-{name}"\n'
            "language_servers:\n- typescript\n"
            'encoding: "utf-8"\n'
            "ignore_all_files_in_gitignore: true\n"
            'initial_prompt: ""\n'
            "ignored_paths: []\n"
            "read_only: false\n"
        )


def cmd_add(repo: Path, name: str, ref: str, mcp: Path, dry: bool) -> None:
    wt = wt_path(repo, name)
    srv = server_name(name)
    print(f"[plan] worktree {wt} <- {ref}; .serena bootstrap; mcp entry '{srv}'")
    if dry:
        return
    git(repo, "worktree", "add", str(wt), ref)
    bootstrap_serena(repo, wt, name)
    cfg = load_mcp(mcp)
    # Clone the existing serena entry for this repo (args/env shape preserved)
    entry = None
    for k, v in cfg.get("mcpServers", {}).items():
        args = v.get("args", [])
        if str(repo) in args and "--project" in args:
            entry = json.loads(json.dumps(v))
            break
    if entry is None:
        sys.exit("no serena mcp entry for this repo to clone args/env from")
    entry["args"] = [str(wt) if a == str(repo) else a for a in entry["args"]]
    cfg.setdefault("mcpServers", {})[srv] = entry
    save_mcp(mcp, cfg)
    print(f"[done] {wt} ready; mcp entry '{srv}' added (live on client restart)")


def cmd_retire(repo: Path, name: str, mcp: Path, dry: bool, delete_branch: bool) -> None:
    wt = wt_path(repo, name)
    srv = server_name(name)
    print(f"[plan] remove {wt}; drop mcp '{srv}'" + ("; delete branch" if delete_branch else ""))
    if dry:
        return
    if wt.exists():
        git(repo, "worktree", "remove", str(wt))
    cfg = load_mcp(mcp)
    if cfg.get("mcpServers", {}).pop(srv, None):
        save_mcp(mcp, cfg)
        print(f"[done] mcp entry '{srv}' removed")
    if delete_branch:
        print(git(repo, "branch", "-d", name, check=False))


def cmd_list(repo: Path, mcp: Path) -> None:
    cfg = load_mcp(mcp)
    wt_servers = {k: v for k, v in cfg.get("mcpServers", {}).items() if k.startswith(SERVER_PREFIX)}
    trees = []
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            p = Path(line[9:])
            if p.parent == repo / WT_DIR or str(p).startswith(str(repo / WT_DIR)):
                trees.append(p)
    print(f"nested worktrees under {repo / WT_DIR}: {[str(t) for t in trees] or 'none'}")
    print(f"serena-wt-* mcp entries: {list(wt_servers) or 'none'}")
    for k, v in wt_servers.items():
        args = v.get("args", [])
        proj = args[args.index("--project") + 1] if "--project" in args else "?"
        alive = Path(proj).exists()
        print(f"  {k} -> {proj} {'OK' if alive else 'STALE (path gone)'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mcp-config", type=Path, default=MCP_CONFIG)
    ap.add_argument("--dry-run", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").add_argument("repo", type=Path)
    p_add = sub.add_parser("add")
    p_add.add_argument("repo", type=Path)
    p_add.add_argument("name")
    p_add.add_argument("ref", nargs="?", default="HEAD")
    p_ret = sub.add_parser("retire")
    p_ret.add_argument("repo", type=Path)
    p_ret.add_argument("name")
    p_ret.add_argument("--delete-branch", action="store_true")
    a = ap.parse_args()
    a.repo = a.repo.expanduser().resolve()
    if a.cmd == "list":
        cmd_list(a.repo, a.mcp_config)
    elif a.cmd == "add":
        cmd_add(a.repo, a.name, a.ref, a.mcp_config, a.dry_run)
    elif a.cmd == "retire":
        cmd_retire(a.repo, a.name, a.mcp_config, a.dry_run, a.delete_branch)


if __name__ == "__main__":
    main()
