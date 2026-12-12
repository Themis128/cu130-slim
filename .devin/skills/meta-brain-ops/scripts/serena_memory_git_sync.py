#!/usr/bin/env python3
"""Guarded Serena-memory git sync for the canonical WSL checkout.

The operational Serena memory store is the live shared checkout. That store
must stay immediately readable by agents, while git history lands only through
short-lived PR branches because master is protected. This script serializes
memory-only commits, three-way-merges the local memory state into a fresh
upstream worktree PR without clobbering upstream memory changes, and can
perform a strictly guarded post-merge reconciliation.

It deliberately does not delete memories, does not push master, and does not
run a destructive reset. Reconciliation uses the empty-range rebase documented
in mem:online-solutions-quality-docker-git-2026-12-12 only when every outgoing
local commit is memory-only and the memory trees are already content-identical.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

MEM_ROOT = ".serena/memories"
BRANCH_PREFIX = "serena/memory-git-sync"
STATE_DIR = Path.home() / ".local" / "state" / "serena-memory-git-sync"
LOCK_PATH = STATE_DIR / "sync.lock"
LOG_PATH = Path.home() / "logs" / "serena-memory-git-sync.log"
PR_TITLE_PREFIX = "chore(serena): memory git sync"


class SyncError(RuntimeError):
    pass


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log(message: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}"
    print(line)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def run(argv: list[str], cwd: Path, timeout: int = 60, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def git(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], repo, timeout=timeout)


def git_index_write(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    """Run an index-writing git command with bounded index.lock contention retry.

    Other estate lanes may hold `.git/index.lock` briefly. Never delete that
    lock; wait for the owner process to finish and retry only while git itself
    reports index-lock contention.
    """
    proc = git(repo, *args, timeout=timeout)
    for _ in range(8):
        if proc.returncode == 0 or "index.lock" not in proc.stderr.lower():
            return proc
        time.sleep(0.75)
        proc = git(repo, *args, timeout=timeout)
    return proc


def git_out(repo: Path, *args: str, timeout: int = 60) -> str:
    proc = git(repo, *args, timeout=timeout)
    if proc.returncode != 0:
        raise SyncError(f"git {' '.join(args)} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def is_memory_path(path: str) -> bool:
    return path == MEM_ROOT or path.startswith(MEM_ROOT + "/")


def pathspec_diff(repo: Path, scope: str | None = None) -> list[str]:
    args = ["diff", "--name-only", "HEAD"]
    if scope:
        args.extend(["--", scope])
    tracked = git_out(repo, *args).splitlines()
    args = ["ls-files", "--others", "--exclude-standard"]
    if scope:
        args.extend(["--", scope])
    untracked = git_out(repo, *args).splitlines()
    return sorted({p.strip() for p in tracked + untracked if p.strip()})


def memory_deletions(repo: Path) -> list[str]:
    out = git_out(repo, "diff", "--name-only", "--diff-filter=D", "HEAD", "--", MEM_ROOT)
    return [p for p in out.splitlines() if p]


def fetch(repo: Path, dry_run: bool = False) -> None:
    if dry_run:
        log("dry-run: would fetch origin --prune")
        return
    proc = git(repo, "fetch", "origin", "--prune", timeout=120)
    if proc.returncode != 0:
        raise SyncError(f"git fetch failed: {proc.stderr.strip()[:300]}")


def commit_memory_buffer(repo: Path, dry_run: bool = False) -> bool:
    dirty_all = pathspec_diff(repo)
    memory_dirty = [p for p in dirty_all if is_memory_path(p)]
    if not memory_dirty:
        return False
    nonmemory = [p for p in dirty_all if not is_memory_path(p)]
    if nonmemory:
        log(
            "non-memory dirty paths present; leaving them untouched: "
            + ", ".join(nonmemory[:8])
        )
    deletions = memory_deletions(repo)
    if deletions:
        raise SyncError(
            "memory deletions require deliberate review; refusing automatic sync: "
            + ", ".join(deletions[:8])
        )
    scan_memory_secrets(repo)
    if dry_run:
        log(f"dry-run: would commit {len(memory_dirty)} memory path(s) as a local buffer")
        return True
    add = git_index_write(repo, "add", "--", MEM_ROOT)
    if add.returncode != 0:
        raise SyncError(f"git add memories failed: {add.stderr.strip()[:300]}")
    cached = git(repo, "diff", "--cached", "--quiet", "--", MEM_ROOT)
    if cached.returncode == 0:
        return False
    stamp = utc_stamp()
    msg = f"chore(serena): memory writeback {stamp}"
    proc = git_index_write(
        repo,
        "commit",
        "-m",
        msg,
        "-m",
        "Generated with [Devin](https://devin.ai)\n\nCo-Authored-By: Devin <158243242+devin-ai-integration[bot]@users.noreply.github.com>",
        "--only",
        "--",
        MEM_ROOT,
        timeout=90,
    )
    if proc.returncode != 0:
        raise SyncError(f"memory buffer commit failed: {proc.stderr.strip()[:300]}")
    log(f"committed local memory buffer {stamp}")
    return True


def memory_tree_differs(repo: Path, left: str = "origin/master", right: str = "HEAD") -> bool:
    proc = git(repo, "diff", "--quiet", left, right, "--", MEM_ROOT)
    if proc.returncode == 0:
        return False
    if proc.returncode == 1:
        return True
    raise SyncError(f"memory diff failed: {proc.stderr.strip()[:300]}")


def open_sync_prs(repo: Path) -> list[dict]:
    proc = run(
        ["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,headRefName,title"],
        repo,
        timeout=60,
    )
    if proc.returncode != 0:
        raise SyncError(f"gh pr list failed: {proc.stderr.strip()[:300]}")
    try:
        rows = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise SyncError(f"gh pr list returned invalid JSON: {exc}") from exc
    rows = [r for r in rows if str(r.get("headRefName", "")).startswith(BRANCH_PREFIX)]
    return sorted(rows, key=lambda r: int(r.get("number", 0)))


def tree_blobs(repo: Path, rev: str) -> dict[str, str]:
    """Return `{path: blob_oid}` for tracked files below MEM_ROOT at rev."""
    proc = git(repo, "ls-tree", "-r", "-z", rev, "--", MEM_ROOT)
    if proc.returncode != 0:
        raise SyncError(f"git ls-tree {rev} failed: {proc.stderr.strip()[:300]}")
    entries: dict[str, str] = {}
    for record in proc.stdout.split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            entries[path] = parts[2]
    return entries


def blob_text(repo: Path, oid: str) -> str:
    proc = git(repo, "cat-file", "blob", oid)
    if proc.returncode != 0:
        raise SyncError(f"git cat-file {oid[:12]} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout


def memory_destination(tree_root: Path, path: str) -> Path:
    if not is_memory_path(path):
        raise SyncError(f"refusing non-memory tree path: {path}")
    rel = Path(path).relative_to(MEM_ROOT)
    if rel.is_absolute() or ".." in rel.parts:
        raise SyncError(f"unsafe memory tree path: {path}")
    return tree_root / MEM_ROOT / rel


def write_memory_blob(repo: Path, tree_root: Path, path: str, oid: str) -> None:
    dest = memory_destination(tree_root, path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(blob_text(repo, oid), encoding="utf-8")


def _is_line_subsequence(needle: list[str], haystack: list[str]) -> bool:
    pos = 0
    for line in haystack:
        if pos < len(needle) and line == needle[pos]:
            pos += 1
    return pos == len(needle)


def _is_high_overlap_superset(smaller: list[str], larger: list[str]) -> bool:
    meaningful = sum(1 for line in smaller if line.strip())
    line_ratio = len(smaller) / max(1, len(larger))
    meaningful_chars = len("".join(smaller).strip())
    return (
        meaningful >= 3
        and meaningful_chars >= 200
        and line_ratio >= 0.75
        and _is_line_subsequence(smaller, larger)
    )


def _resolve_diff3_hunk(local: list[str], base: list[str], upstream: list[str]) -> list[str] | None:
    if local == upstream:
        return local
    if local == base:
        return upstream
    if upstream == base:
        return local
    if base:
        return None
    if not local:
        return upstream
    if not upstream:
        return local
    if _is_high_overlap_superset(upstream, local):
        return local
    if _is_high_overlap_superset(local, upstream):
        return upstream
    return None


def resolve_additive_conflicts(merged: str) -> str | None:
    """Resolve only provably non-clobbering diff3 conflict hunks.

    Squash-merged memory propagation can make the same section appear as an
    independent addition on both sides. When the base hunk is empty and one
    side preserves the other as a high-overlap exact line subsequence, the
    superset side loses neither side's bytes. Anything else remains a
    manual-review conflict.
    """
    lines = merged.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith("<<<<<<< local"):
            out.append(lines[i])
            i += 1
            continue
        i += 1
        local: list[str] = []
        while i < len(lines) and lines[i] != "||||||| base\n":
            local.append(lines[i])
            i += 1
        if i >= len(lines):
            return None
        i += 1
        base: list[str] = []
        while i < len(lines) and lines[i] != "=======\n":
            base.append(lines[i])
            i += 1
        if i >= len(lines):
            return None
        i += 1
        upstream: list[str] = []
        while i < len(lines) and not lines[i].startswith(">>>>>>> upstream"):
            upstream.append(lines[i])
            i += 1
        if i >= len(lines):
            return None
        i += 1
        resolved = _resolve_diff3_hunk(local, base, upstream)
        if resolved is None:
            return None
        out.extend(resolved)
    return "".join(out)


def merge_file_text(base: str, local: str, upstream: str, path: str) -> str:
    """Three-way-merge one memory file, returning only a conflict-free result."""
    with tempfile.TemporaryDirectory(prefix="memory-merge-") as tmp:
        tmpdir = Path(tmp)
        base_path = tmpdir / "base.md"
        local_path = tmpdir / "local.md"
        upstream_path = tmpdir / "upstream.md"
        base_path.write_text(base, encoding="utf-8")
        local_path.write_text(local, encoding="utf-8")
        upstream_path.write_text(upstream, encoding="utf-8")
        proc = run(
            [
                "git",
                "merge-file",
                "-p",
                "--diff3",
                "-L",
                "local",
                "-L",
                "base",
                "-L",
                "upstream",
                str(local_path),
                str(base_path),
                str(upstream_path),
            ],
            tmpdir,
            timeout=30,
        )
    if proc.returncode == 0:
        return proc.stdout
    resolved = resolve_additive_conflicts(proc.stdout)
    if resolved is None:
        raise SyncError(f"three-way memory merge conflict in {path}; manual review required")
    return resolved


def merge_memory_trees(repo: Path, worktree: Path) -> dict[str, int]:
    """Merge local memory state into an upstream worktree without clobbering upstream.

    `HEAD` is the local side after any memory buffer commit. `origin/master` is
    already checked out in the worktree, so unchanged upstream files need no
    write. Local-only or locally changed files are copied only when upstream is
    unchanged from the merge base. If both sides changed the same file, use
    git's three-way file merge and hard-stop on conflicts. Deletion directions
    are never replayed by this automation.
    """
    merge_base_proc = git(repo, "merge-base", "origin/master", "HEAD")
    base_rev = merge_base_proc.stdout.strip() if merge_base_proc.returncode == 0 else ""
    base = tree_blobs(repo, base_rev) if base_rev else {}
    local = tree_blobs(repo, "HEAD")
    upstream = tree_blobs(repo, "origin/master")
    stats = {"taken_local": 0, "merged": 0, "kept_upstream": 0, "unchanged": 0}
    conflicts: list[str] = []
    for path in sorted(set(base) | set(local) | set(upstream)):
        base_oid = base.get(path)
        local_oid = local.get(path)
        upstream_oid = upstream.get(path)
        if local_oid == upstream_oid:
            stats["unchanged"] += 1
            continue
        if local_oid is None:
            if base_oid is not None:
                conflicts.append(f"{path}: local deletion")
            else:
                stats["kept_upstream"] += 1
            continue
        if upstream_oid is None:
            if base_oid is None:
                write_memory_blob(repo, worktree, path, local_oid)
                stats["taken_local"] += 1
            elif local_oid == base_oid:
                stats["kept_upstream"] += 1
            else:
                conflicts.append(f"{path}: upstream deletion vs local modification")
            continue
        if local_oid == base_oid:
            stats["kept_upstream"] += 1
            continue
        if upstream_oid == base_oid:
            write_memory_blob(repo, worktree, path, local_oid)
            stats["taken_local"] += 1
            continue
        local_text = blob_text(repo, local_oid)
        upstream_text = blob_text(repo, upstream_oid)
        dest = memory_destination(worktree, path)
        base_text = blob_text(repo, base_oid) if base_oid else ""
        if (
            len(local_text) > len(upstream_text)
            and local_text.startswith(upstream_text)
            and upstream_text.startswith(base_text)
        ):
            # Append-only memory lanes often propagate upstream first, then append
            # locally before reconciliation. Requiring both exact-prefix edges
            # proves no upstream or base byte was edited/deleted, so taking
            # local is a safe fast path.
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(local_text, encoding="utf-8")
            stats["taken_local"] += 1
            continue
        if len(upstream_text) > len(local_text) and upstream_text.startswith(local_text):
            stats["kept_upstream"] += 1
            continue
        merged = merge_file_text(
            base_text,
            local_text,
            upstream_text,
            path,
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(merged, encoding="utf-8")
        stats["merged"] += 1
    if conflicts:
        raise SyncError("memory tree merge requires manual review: " + "; ".join(conflicts[:8]))
    return stats


def scan_memory_secrets(tree_root: Path) -> None:
    """Fail closed when memory content violates the encrypted-at-rest rule.

    The repo scanner prints snippets for operator use. This automation never
    logs those snippets; it forwards only pattern names and file:line pairs.
    """
    scanner = tree_root / "scripts" / "memory-secret-scan.py"
    if not scanner.is_file():
        raise SyncError(f"memory secret scanner missing: {scanner}")
    proc = subprocess.run(
        [sys.executable, str(scanner), str(tree_root / MEM_ROOT)],
        cwd=str(tree_root),
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if proc.returncode == 0:
        return
    findings: list[str] = []
    for line in proc.stdout.splitlines():
        match = re.match(r"^PLAINTEXT-SECRET\s+(\S+)\s+(\S+:\d+)\s", line)
        if match:
            findings.append(f"{match.group(1)} at {match.group(2)}")
    detail = "; ".join(findings[:10]) or "scanner exit nonzero; details withheld"
    raise SyncError(f"plaintext memory secret gate blocked sync: {detail}")


def push_with_verify(worktree: Path, branch: str) -> str:
    head = git_out(worktree, "rev-parse", "HEAD")
    ref = f"refs/heads/{branch}"
    last = ""
    for attempt in range(1, 4):
        proc = git(worktree, "push", "origin", f"HEAD:{ref}", timeout=120)
        last = proc.stderr.strip() or proc.stdout.strip()
        if proc.returncode == 0:
            remote = git(worktree, "ls-remote", "origin", ref, timeout=60)
            if remote.returncode == 0 and remote.stdout.split() and remote.stdout.split()[0] == head:
                return head
            last = f"push reported success but ls-remote did not show {head[:12]}"
        if attempt < 3:
            time.sleep(5 * attempt)
    raise SyncError(f"push/verify failed for {branch}: {last[:300]}")


def pr_body(branch: str, files_changed: int) -> str:
    return f"""## Summary
- syncs the canonical operational Serena memory store through a memory-only PR lane
- uses a fresh worktree based on the current sync branch state; no runtime code changes
- never deletes memory files; deletions remain a deliberate manual review gate

#### Test plan
- [x] guarded by the sync script's memory-only dirty-path and deletion checks
- [x] push verified with `git ls-remote`
- [ ] CI validate/secret-scan

Automation branch: `{branch}`; memory files changed in the propagation worktree: {files_changed}.

Generated with [Devin](https://devin.ai)
"""


def cleanup_worktree(repo: Path, worktree: Path) -> None:
    proc = git(repo, "worktree", "remove", "--force", str(worktree), timeout=60)
    if proc.returncode != 0:
        log(f"warn: temp worktree cleanup failed for {worktree}: {proc.stderr.strip()[:200]}")
    parent = worktree.parent
    try:
        if parent != STATE_DIR and parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def propagate(repo: Path, dry_run: bool = False, assume_diff: bool = False) -> dict:
    if not assume_diff and not memory_tree_differs(repo):
        return {"propagated": False, "reason": "memory tree already matches origin/master"}
    if dry_run:
        return {"propagated": True, "dry_run": True, "branch": f"{BRANCH_PREFIX}-dry-run", "base": "origin/master"}
    prs = open_sync_prs(repo)
    existing = prs[0] if prs else None
    branch = str(existing["headRefName"]) if existing else f"{BRANCH_PREFIX}-{utc_stamp().lower()}"
    base = f"origin/{branch}" if existing else "origin/master"
    if existing:
        check = git(repo, "rev-parse", "--verify", base)
        if check.returncode != 0:
            raise SyncError(f"open sync PR branch {branch} is not present as {base}")
    wt_parent = STATE_DIR / "worktrees"
    wt_parent.mkdir(parents=True, exist_ok=True)
    worktree = Path(tempfile.mkdtemp(prefix="wt-", dir=str(wt_parent)))
    worktree.rmdir()
    try:
        add = git(repo, "worktree", "add", "--detach", str(worktree), base, timeout=90)
        if add.returncode != 0:
            raise SyncError(f"temp worktree add failed: {add.stderr.strip()[:300]}")
        merge_stats = merge_memory_trees(repo, worktree)
        scan_memory_secrets(worktree)
        status = pathspec_diff(worktree, MEM_ROOT)
        if not status:
            return {"propagated": False, "reason": "worktree memory content unchanged", "merge_stats": merge_stats}
        add = git(worktree, "add", "--", MEM_ROOT)
        if add.returncode != 0:
            raise SyncError(f"worktree git add failed: {add.stderr.strip()[:300]}")
        cached_names = git_out(worktree, "diff", "--cached", "--name-only", "--", MEM_ROOT).splitlines()
        stamp = utc_stamp()
        commit = git(
            worktree,
            "commit",
            "-m",
            f"chore(serena): memory git sync {stamp}",
            "-m",
            "Generated with [Devin](https://devin.ai)\n\nCo-Authored-By: Devin <158243242+devin-ai-integration[bot]@users.noreply.github.com>",
            timeout=90,
        )
        if commit.returncode != 0:
            raise SyncError(f"worktree memory commit failed: {commit.stderr.strip()[:300]}")
        head = push_with_verify(worktree, branch)
        pr_number = int(existing["number"]) if existing else 0
        if not pr_number:
            create = run(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    "master",
                    "--head",
                    branch,
                    "--title",
                    f"{PR_TITLE_PREFIX} {stamp}",
                    "--body",
                    pr_body(branch, len(cached_names)),
                ],
                worktree,
                timeout=90,
            )
            if create.returncode != 0:
                raise SyncError(f"gh pr create failed: {create.stderr.strip()[:300]}")
            view = run(
                ["gh", "pr", "list", "--state", "open", "--head", branch, "--json", "number", "--limit", "1"],
                worktree,
                timeout=60,
            )
            try:
                pr_number = int(json.loads(view.stdout)[0]["number"])
            except Exception as exc:
                raise SyncError(f"could not resolve created PR number for {branch}: {view.stdout[:200]}") from exc
        merge = run(
            ["gh", "pr", "merge", str(pr_number), "--squash", "--auto", "--match-head-commit", head],
            worktree,
            timeout=60,
        )
        armed = merge.returncode == 0
        return {
            "propagated": True,
            "branch": branch,
            "pr": pr_number,
            "reused_pr": bool(existing),
            "head": head,
            "files_changed": len(cached_names),
            "merge_stats": merge_stats,
            "auto_merge_armed": armed,
            "auto_merge_detail": (merge.stderr or merge.stdout).strip()[:200],
        }
    finally:
        if worktree.exists():
            cleanup_worktree(repo, worktree)


def outgoing_commits(repo: Path) -> list[str]:
    out = git_out(repo, "log", "--format=%H", "origin/master..HEAD")
    return [line.strip() for line in out.splitlines() if line.strip()]


def commit_paths(repo: Path, commit: str) -> list[str]:
    parents = git_out(repo, "show", "-s", "--format=%P", commit).split()
    if len(parents) != 1:
        return ["<merge-or-root>"]
    out = git_out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit)
    return [p for p in out.splitlines() if p]


def divergence_counts(repo: Path) -> tuple[int, int]:
    out = git_out(repo, "rev-list", "--left-right", "--count", "HEAD...origin/master")
    left, right = out.split()[:2]
    return int(left), int(right)


def reconcile_guard(repo: Path) -> tuple[bool, str]:
    dirty = pathspec_diff(repo)
    if dirty:
        return False, "checkout dirty"
    commits = outgoing_commits(repo)
    if not commits:
        ahead, behind = divergence_counts(repo)
        if behind:
            return True, "fast-forward only"
        return False, "no divergence"
    for commit in commits:
        paths = commit_paths(repo, commit)
        if any(not is_memory_path(p) for p in paths):
            return False, f"outgoing commit {commit[:12]} touches non-memory paths"
    if memory_tree_differs(repo):
        return False, "memory content differs from origin/master"
    return True, "redundant memory-only outgoing commits"


def reconcile(repo: Path, dry_run: bool = False) -> dict:
    fetch(repo, dry_run=dry_run)
    safe, reason = reconcile_guard(repo)
    if not safe:
        return {"reconciled": False, "reason": reason}
    ahead, behind = divergence_counts(repo)
    if ahead == 0 and behind > 0:
        if dry_run:
            return {"reconciled": True, "dry_run": True, "method": "ff-only", "ahead": ahead, "behind": behind}
        proc = git(repo, "merge", "--ff-only", "origin/master", timeout=90)
        if proc.returncode != 0:
            raise SyncError(f"ff-only merge failed: {proc.stderr.strip()[:300]}")
        return {"reconciled": True, "method": "ff-only", "ahead": ahead, "behind": behind}
    backup = f"backup/serena-memory-pre-reconcile-{utc_stamp().lower()}"
    if dry_run:
        return {"reconciled": True, "dry_run": True, "method": "empty-range-rebase", "backup": backup}
    branch = git(repo, "branch", backup, "HEAD")
    if branch.returncode != 0:
        raise SyncError(f"backup branch creation failed: {branch.stderr.strip()[:300]}")
    post_safe, post_reason = reconcile_guard(repo)
    if not post_safe:
        return {"reconciled": False, "reason": f"clean window lost before rebase: {post_reason}", "backup": backup}
    proc = git(repo, "rebase", "--onto", "origin/master", "master", timeout=120)
    if proc.returncode != 0:
        raise SyncError(
            f"guarded rebase failed; backup branch {backup} preserved: {proc.stderr.strip()[:300]}"
        )
    return {"reconciled": True, "method": "empty-range-rebase", "backup": backup, "ahead_before": ahead, "behind_before": behind}


def status(repo: Path) -> dict:
    fetch_failed = False
    try:
        fetch(repo)
    except SyncError:
        fetch_failed = True
    dirty_all = pathspec_diff(repo)
    memory_dirty = [p for p in dirty_all if is_memory_path(p)]
    ahead, behind = divergence_counts(repo)
    safe, reason = reconcile_guard(repo)
    pr_error = ""
    try:
        sync_prs = open_sync_prs(repo)
    except SyncError as exc:
        sync_prs = []
        pr_error = str(exc)[:300]
    return {
        "repo": str(repo),
        "branch": git_out(repo, "branch", "--show-current"),
        "dirty_count": len(dirty_all),
        "memory_dirty_count": len(memory_dirty),
        "nonmemory_dirty": [p for p in dirty_all if not is_memory_path(p)][:10],
        "ahead": ahead,
        "behind": behind,
        "memory_tree_differs": memory_tree_differs(repo),
        "open_sync_prs": sync_prs,
        "open_sync_prs_error": pr_error,
        "reconcile_safe": safe,
        "reconcile_reason": reason,
        "fetch_error": fetch_failed,
    }


def locked(argv: argparse.Namespace) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another serena-memory-git-sync holds the lock; exiting")
            return 0
        return main_locked(argv)


def main_locked(argv: argparse.Namespace) -> int:
    repo = Path(argv.repo).expanduser().resolve()
    if not (repo / ".git").exists():
        raise SyncError(f"not a git checkout: {repo}")
    branch = git_out(repo, "branch", "--show-current")
    if branch != "master":
        raise SyncError(f"canonical checkout must be on master, found {branch or 'detached'}")
    if argv.status:
        print(json.dumps(status(repo), indent=2, sort_keys=True))
        return 0
    result: dict = {"synced": False}
    if not argv.reconcile_only:
        fetch(repo, dry_run=argv.dry_run)
        committed = commit_memory_buffer(repo, dry_run=argv.dry_run)
        propagated = propagate(repo, dry_run=argv.dry_run, assume_diff=bool(committed and argv.dry_run))
        result.update({"synced": bool(committed or propagated.get("propagated")), "buffer_commit": committed, "propagate": propagated})
    if argv.reconcile or argv.reconcile_only:
        result["reconcile"] = reconcile(repo, dry_run=argv.dry_run)
    log(json.dumps(result, sort_keys=True))
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(Path.home() / "cu130-slim"), help="canonical WSL checkout")
    parser.add_argument("--dry-run", action="store_true", help="report actions without writing git state")
    parser.add_argument("--status", action="store_true", help="print JSON status and exit")
    parser.add_argument("--reconcile", action="store_true", help="after sync, attempt the guarded post-merge reconciliation")
    parser.add_argument("--reconcile-only", action="store_true", help="skip propagation; only attempt guarded reconciliation")
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    try:
        return locked(args)
    except (SyncError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        log(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
