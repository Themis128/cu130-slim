#!/usr/bin/env python3
"""Classify open PR risk: actionable CI failure vs unfinished proof.

Uses the authenticated GitHub CLI and never mutates PRs. Scan/review jobs are
reported separately from merge-critical lanes so advisory scan noise does not
masquerade as an incident.

Exit codes: 0=no actionable risk, 1=CI/proof still pending or advisory-only,
2=actionable failure, 3=probe error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any

ADVISORY_RE = re.compile(r"trivy|container-scan|dependency-scan|sonar|codeql|devin review|codecov", re.I)
CORE_RE = re.compile(r"validate|secret-scan|ruff|^test$|integration-test|stack-ops-test|changes", re.I)
FAIL_CONCLUSIONS = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED"}
SUCCESS_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}


def gh_json(args: list[str]) -> Any:
    cp = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=25)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout).strip()[:300])
    return json.loads(cp.stdout or "[]")


def check_rows(pr: dict[str, Any]) -> dict[str, list[str]]:
    out = {"actionable_failures": [], "advisory_failures": [], "pending": [], "green_core": [], "unknown": []}
    for c in pr.get("statusCheckRollup") or []:
        name = str(c.get("name") or c.get("context") or "?")
        status = str(c.get("status") or "").upper()
        state = str(c.get("state") or "").upper()
        conclusion = str(c.get("conclusion") or state or "").upper()
        if conclusion in FAIL_CONCLUSIONS:
            bucket = "advisory_failures" if ADVISORY_RE.search(name) and not CORE_RE.search(name) else "actionable_failures"
            out[bucket].append(f"{name}:{conclusion}")
        elif conclusion in SUCCESS_CONCLUSIONS:
            if CORE_RE.search(name):
                out["green_core"].append(name)
        elif status and status != "COMPLETED":
            out["pending"].append(f"{name}:{status}")
        elif not conclusion:
            out["pending"].append(f"{name}:PENDING")
        else:
            out["unknown"].append(f"{name}:{status or conclusion or '?'}")
    return out


def collect() -> dict[str, Any]:
    prs = gh_json(["pr", "list", "--state", "open", "--json", "number,title,mergeStateStatus,autoMergeRequest,statusCheckRollup,headRefName", "--limit", "30"])
    rows: list[dict[str, Any]] = []
    for pr in prs:
        buckets = check_rows(pr)
        if buckets["actionable_failures"]:
            classification = "actionable-failure"
        elif buckets["pending"] or buckets["unknown"]:
            classification = "proof-pending"
        elif buckets["advisory_failures"]:
            classification = "advisory-failure-only"
        elif pr.get("mergeStateStatus") in {"CLEAN", "UNSTABLE"}:
            classification = "mergeable-or-scan-noise"
        else:
            classification = "blocked-by-branch-state"
        rows.append(
            {
                "number": pr.get("number"),
                "title": pr.get("title"),
                "branch": pr.get("headRefName"),
                "merge_state": pr.get("mergeStateStatus"),
                "auto_merge": bool(pr.get("autoMergeRequest")),
                "classification": classification,
                **buckets,
            }
        )
    if any(r["classification"] == "actionable-failure" for r in rows):
        verdict, code = "actionable-failure", 2
        interpretation = "At least one open PR has a merge-relevant failure. Read the failing job log before claiming CI is merely unfinished."
    elif rows and any(r["classification"] in {"proof-pending", "blocked-by-branch-state"} for r in rows):
        verdict, code = "proof-pending", 1
        interpretation = "No actionable PR failure is visible; remaining risk is queued/running CI or strict-branch freshness."
    elif rows:
        verdict, code = "no-actionable-risk", 0
        interpretation = "Open PRs have no merge-critical failures; only advisory scan noise or normal merge mechanics remain."
    else:
        verdict, code = "no-open-prs", 0
        interpretation = "There are no open PRs, so there is no unfinished PR proof risk."
    return {"verdict": verdict, "exit_code": code, "interpretation": interpretation, "open_pr_count": len(rows), "prs": rows}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    try:
        report = collect()
    except Exception as exc:  # noqa: BLE001
        report = {"verdict": "probe-error", "exit_code": 3, "interpretation": str(exc), "open_pr_count": None, "prs": []}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"PR proof verdict: {report['verdict']}")
        print(report["interpretation"])
        for pr in report["prs"]:
            print(
                f"#{pr['number']} {pr['classification']} merge={pr['merge_state']} auto={pr['auto_merge']} "
                f"actionable={pr['actionable_failures'] or '-'} advisory={pr['advisory_failures'] or '-'} pending={pr['pending'][:4] or '-'}"
            )
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
