#!/usr/bin/env python3
"""coverage_misses — extract the missed-lines list from a PR's failed
coverage-gate CI job.

The backend `test` job prints a pytest-cov table (`Name Stmts Miss Cover
Missing`) and then `check_coverage_gates.py` fails on the 99.0% line /
95.3% branch floors. The `Missing` column contains comma-separated
ranges AND branch arcs, so naive whitespace splitting truncates it —
this script parses the fixed-width table properly and expands numeric
ranges into `path:line` pairs you can feed straight to a test writer.

Usage:
    coverage_misses.py 3270              # failing `test` check on PR head
    coverage_misses.py --job 12345678    # a specific job id
    coverage_misses.py --run 999 --job-name test

Paths are relative to social-automation/backend (pytest-cov rootdir).
Requires: gh CLI authenticated.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

# Table row: "app/services/foo.py   120   3   98%   45,67-70,88->exit"
# With --cov-branch there are extra Branch/BrPart columns before Cover%.
# Missing is the LAST column and may contain commas, so anchor on the
# leading path + numeric columns + percent and take the remainder.
ROW_RE = re.compile(r"^\s*(\S+\.py)\s+[\d\s]*?(\d+)%\s*(.*?)\s*$")
GATE_RE = re.compile(r"(line coverage[\d.]+%.*|Required test coverage.*|FAIL.*coverage.*)", re.I)
RANGE_RE = re.compile(r"(\d+)(?:-(\d+))?")
SKIP_NAMES = {"Name", "TOTAL", "---"}


def _gh(*args: str) -> str:
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300])
    return r.stdout


def _job_id_for_pr(pr: int, want: str = "test") -> int | None:
    checks = json.loads(_gh("pr", "view", str(pr), "--json", "statusCheckRollup"))
    for c in checks["statusCheckRollup"]:
        name = c.get("name") or c.get("context") or ""
        concl = c.get("conclusion") or ""
        if concl not in ("FAILURE", "TIMED_OUT", "STARTUP_FAILURE"):
            continue
        if want and want.lower() not in name.lower():
            continue
        url = c.get("detailsUrl") or c.get("targetUrl") or ""
        m = re.search(r"/job/(\d+)", url)
        if m:
            return int(m.group(1))
    return None


def _job_id_for_run(run_id: int, want: str) -> int | None:
    jobs = json.loads(_gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/jobs"))
    for j in jobs.get("jobs", []):
        if j.get("conclusion") in ("failure", "timed_out") and want.lower() in j["name"].lower():
            return j["id"]
    return None


def _expand(spec: str) -> list[int]:
    """Expand '45,67-70' -> [45,67,68,69,70]; skip branch arcs '88->exit'."""
    lines: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part or "->" in part:
            continue
        m = RANGE_RE.fullmatch(part)
        if not m:
            continue
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        if hi - lo < 500:  # sanity cap on bogus ranges
            lines.extend(range(lo, hi + 1))
    return lines


#  prefixes every line with "job	step	timestamp	"
# (step names may contain spaces) and raw job logs prefix
# "2026-12-11T23:25:50.49Z ". Strip both so the row/gate regexes see the
# bare content — broke silently 2026-12-12: prefixed rows never matched
# ROW_RE -> "no coverage table rows parsed" on a real gate failure.
PREFIX_RE = re.compile(r"^\S+	[^	]+	\S+Z\s+|^\d{4}-\d{2}-\d{2}T\S+Z\s+")


def parse_log(log: str) -> tuple[list[tuple[str, str, list[int]]], str | None]:
    """Return ([(path, raw_missing_spec, expanded_lines)], gate_line)."""
    rows = []
    gate = None
    for line in log.splitlines():
        line = PREFIX_RE.sub("", line)
        g = GATE_RE.search(line)
        if g and gate is None:
            gate = g.group(1).strip()[:200]
        m = ROW_RE.match(line)
        if not m:
            continue
        path, _cover, missing = m.groups()
        if path in SKIP_NAMES or path.startswith("Name"):
            continue
        if not missing or missing == "-":
            continue
        rows.append((path, missing, _expand(missing)))
    return rows, gate


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pr", nargs="?", type=int)
    ap.add_argument("--job", type=int, help="job id directly")
    ap.add_argument("--run", type=int, help="workflow run id (needs --job-name match)")
    ap.add_argument("--job-name", default="test", help="substring to match job name (default: test)")
    args = ap.parse_args()

    if args.job:
        job_id = args.job
    elif args.run:
        job_id = _job_id_for_run(args.run, args.job_name)
    elif args.pr:
        job_id = _job_id_for_pr(args.pr, args.job_name)
    else:
        ap.error("pass a PR number, --job, or --run")
    if not job_id:
        print("no failing matching job found", file=sys.stderr)
        return 1

    log = _gh("run", "view", "--job", str(job_id), "--log")
    rows, gate = parse_log(log)
    if gate:
        print(f"gate: {gate}\n")
    if not rows:
        print("no coverage table rows parsed — job may have died before the cov report",
              file=sys.stderr)
        return 1

    total = 0
    for path, spec, lines in rows:
        total += len(lines)
        expanded = ",".join(str(n) for n in lines[:60])
        if len(lines) > 60:
            expanded += f",...(+{len(lines)-60})"
        print(f"{path}: {expanded}   # raw: {spec[:120]}")
    print(f"\n{len(rows)} file(s), {total} missed line(s) — paths relative to social-automation/backend")
    return 0


if __name__ == "__main__":
    sys.exit(main())
