#!/usr/bin/env python3
"""pr_overlap.py — find open PRs that touch the same files.

Parallel agents (heal bot, devin sessions, Themis128) routinely open
overlapping PRs — seen 2026-12-10: #3354/#3355 (duplicate pickle fix),
#3361/#3362 (same wip-rescue content). The second merger hits conflicts
or lands a duplicate __reduce__/dead code.

For every pair of open PRs sharing >= --min-shared paths, prints the
cluster with PR numbers, titles, authors, ages and the shared files.
Run BEFORE opening a PR and during sweeps to spot collisions early.

Read-only report — exit 0 always.

Usage:
    pr_overlap.py                      # all open PRs in Themis128/cu130-slim
    pr_overlap.py --repo OWNER/REPO
    pr_overlap.py --min-shared 3       # only clusters sharing >=3 files
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone

REPO = "Themis128/cu130-slim"


def gh_json(args: list[str]) -> object:
    out = subprocess.run(["gh"] + args, capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"gh failed: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout)


def open_prs(repo: str) -> list[dict]:
    return gh_json([
        "pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
        "--json", "number,title,author,createdAt,headRefName,files",
    ])


def age_hours(iso: str) -> float:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--min-shared", type=int, default=1,
                    help="minimum shared file count to report a pair (default 1)")
    args = ap.parse_args()

    prs = open_prs(args.repo)
    if len(prs) < 2:
        print("0-1 open PRs — no overlap possible")
        return 0

    by_file: dict[str, list[int]] = defaultdict(list)
    meta = {}
    for pr in prs:
        n = pr["number"]
        meta[n] = pr
        for f in pr.get("files") or []:
            by_file[f["path"]].append(n)

    pairs: dict[tuple[int, int], list[str]] = defaultdict(list)
    for path, numbers in by_file.items():
        uniq = sorted(set(numbers))
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                pairs[(uniq[i], uniq[j])].append(path)

    hits = {p: files for p, files in pairs.items() if len(files) >= args.min_shared}
    if not hits:
        print(f"{len(prs)} open PRs — no file overlap")
        return 0

    print(f"{len(prs)} open PRs — {len(hits)} overlapping pair(s):\n")
    for (a, b), files in sorted(hits.items(), key=lambda kv: -len(kv[1])):
        pa, pb = meta[a], meta[b]
        older, newer = (pa, pb) if age_hours(pa["createdAt"]) >= age_hours(pb["createdAt"]) else (pb, pa)
        print(f"PR #{a} ({pa['author']['login']}, {pa['title'][:60]})")
        print(f"PR #{b} ({pb['author']['login']}, {pb['title'][:60]})")
        print(f"  shared {len(files)} file(s); older=#{older['number']} newer=#{newer['number']}")
        for f in files[:10]:
            print(f"    {f}")
        if len(files) > 10:
            print(f"    … +{len(files) - 10} more")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
