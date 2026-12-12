#!/usr/bin/env python3
"""reland_diff.py — catch fix commits dropped when a PR relands on a new branch.

Pattern observed 2026-12-07 (#3220 -> #3223): a lane closes a PR unmerged and
re-opens the same work on a fresh branch; commits pushed to the CLOSED tip
(review fixes, CI heals, regression tests) do not carry forward — the reland
re-introduces the exact findings that were already resolved.

For every OPEN non-draft PR, look for a recently-closed UNMERGED PR that is
plausibly its reland (same-author lane + normalized-title overlap + changed-
file overlap). For matched pairs compute, per file the closed PR touched:

    added   = lines(closed_tip) - lines(closed_base)   # what the closed PR added
    dropped = added - lines(new_head)                  # fix lines the reland lacks

Non-trivial drops are reported and, unless --dry-run/--no-comment, posted as
a deduped advisory comment (<!-- reland-diff -->) on the open PR so the owning
lane (or the next agent) can carry the fixes forward. Advisory only — never
auto-applies: a reland may legitimately rewrite.

Usage:
  python3 reland_diff.py [--repo OWNER/REPO] [--days N] [--dry-run]
                         [--no-comment] [--verbose]
Exit 0 always (advisory).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

MARKER = "<!-- reland-diff -->"


def run(cmd: list[str]) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def gh(path: str) -> object | None:
    rc, out = run(["gh", "api", path])
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def list_prs(repo: str, state: str, extra: list[str]) -> list[dict]:
    _, out = run(
        ["gh", "pr", "list", "--repo", repo, "--state", state, "--limit", "80",
         "--json", "number,title,headRefName,author,headRefOid,closedAt"]
        + extra
    )
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return []


def pr_files(repo: str, num: int) -> list[str]:
    files, page = [], 1
    while True:
        data = gh(f"repos/{repo}/pulls/{num}/files?per_page=100&page={page}") or []
        files += [f["filename"] for f in data]
        if len(data) < 100:
            return files
        page += 1


def file_text(repo: str, path: str, ref: str) -> str:
    rc, out = run([
        "gh", "api", f"repos/{repo}/contents/{path}?ref={ref}",
        "-H", "Accept: application/vnd.github.raw",
    ])
    return out if rc == 0 else ""


def norm_title(t: str) -> set[str]:
    t = re.sub(r"^[a-z]+(\([^)]*\))?!?:\s*", "", t.lower())
    return {w for w in re.split(r"[^a-z0-9]+", t) if len(w) > 2}


def norm_branch(b: str) -> str:
    """claude/brand-guard-contextual and claude/brand-guard-v2 -> same lane."""
    b = re.sub(r"[-_](v\d+|reland|rebuilt.*|\d+)$", "", b.lower())
    return b


def tail_commits(repo: str, num: int, n: int = 4) -> list[str]:
    data = gh(f"repos/{repo}/pulls/{num}/commits?per_page=50") or []
    return [c["commit"]["message"].splitlines()[0][:80] for c in data[-n:]]


def already_commented(repo: str, num: int) -> bool:
    data = gh(f"repos/{repo}/issues/{num}/comments?per_page=30") or []
    return any(MARKER in (c.get("body") or "") for c in data)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.environ.get("GH_REPO", "Themis128/cu130-slim"))
    ap.add_argument("--days", type=int, default=7, help="closed-PR lookback window")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-comment", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%d")
    open_prs = [p for p in list_prs(args.repo, "open", [])
                if p["headRefName"] and not p["headRefName"].startswith("dependabot/")]
    closed = [p for p in list_prs(args.repo, "closed", ["--search", f"closed:>={since} -is:merged"])
              ]
    if not open_prs or not closed:
        print(f"reland-diff: {len(open_prs)} open / {len(closed)} closed-unmerged<{args.days}d — nothing to compare")
        return 0

    flagged = 0
    for op in open_prs:
        ot = norm_title(op["title"])
        for cp in closed:
            if cp["number"] == op["number"]:
                continue
            same_lane = (op["author"]["login"] == cp["author"]["login"]
                         or norm_branch(op["headRefName"]) == norm_branch(cp["headRefName"]))
            ct = norm_title(cp["title"])
            title_overlap = len(ot & ct) / max(1, len(ot | ct))
            if not (same_lane and title_overlap >= 0.4):
                continue
            c_files, o_files = set(pr_files(args.repo, cp["number"])), set(pr_files(args.repo, op["number"]))
            shared = c_files & o_files
            if not shared or len(shared) < max(1, len(c_files) // 2):
                continue

            print(f"reland-diff: #{op['number']} looks like reland of closed #{cp['number']} "
                  f"({len(shared)} shared files)")
            base = gh(f"repos/{args.repo}/pulls/{cp['number']}") or {}
            base_sha = (base.get("base") or {}).get("sha", "master")
            dropped_report = []
            def _blob(t: str) -> str:
                return re.sub(r"[^a-z0-9]", "", t.lower())

            for f in sorted(shared):
                closed_text = file_text(args.repo, f, cp["headRefOid"])
                if not closed_text.strip():
                    continue
                master_text = file_text(args.repo, f, base_sha)
                new_text = file_text(args.repo, f, op["headRefOid"])
                new_blob, master_blob = _blob(new_text), _blob(master_text)
                # line-set diff finds exact-line drops; the blob check
                # suppresses pure reformats (e.g. one-term-per-line rewraps
                # whose token sequence survives verbatim elsewhere)
                candidates = (set(closed_text.splitlines())
                              - set(master_text.splitlines())
                              - set(new_text.splitlines()))
                dropped = sorted(
                    ln for ln in candidates
                    if _blob(ln) and _blob(ln) not in new_blob
                    and _blob(ln) not in master_blob
                )
                if len(dropped) >= 3:
                    dropped_report.append((f, dropped))

            if not dropped_report:
                print(f"  -> nothing dropped (closed-tip additions all present)")
                continue
            flagged += 1
            commits = tail_commits(args.repo, cp["number"])
            print(f"  -> DROPPED fix lines in {len(dropped_report)} file(s); closed tail commits:")
            for m in commits:
                print(f"       {m}")
            for f, lines in dropped_report:
                print(f"       {f}: {len(lines)} lines absent in reland")
                if args.verbose:
                    for ln in lines[:8]:
                        print(f"         | {ln[:100]}")

            if not args.dry_run and not args.no_comment and not already_commented(args.repo, op["number"]):
                body = [MARKER,
                        f"**Reland drift check**: this PR looks like a reland of closed-unmerged "
                        f"#{cp['number']}, but lines added on that branch's tip are missing here.",
                        "", f"Closed branch tail commits (likely dropped):"]
                body += [f"- `{m}`" for m in commits]
                body += ["", "Files with lines present on the closed tip but absent here:"]
                body += [f"- `{f}` ({len(lines)} lines)" for f, lines in dropped_report]
                body += ["", "Verify which hunks were intentional fixes vs legit rewrites, and "
                              "carry forward the ones that matter.",
                         "\nGenerated with [Devin](https://devin.ai)"]
                rc, out = run(["gh", "pr", "comment", str(op["number"]), "--repo", args.repo,
                               "--body", "\n".join(body)])
                print(f"  -> comment posted" if rc == 0 else f"  -> comment failed: {out[-150:]}")

    print(f"\nreland-diff: {flagged} reland(s) with dropped content" if flagged
          else "reland-diff: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
