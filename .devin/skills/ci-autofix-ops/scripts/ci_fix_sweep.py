#!/usr/bin/env python3
"""Catch-up sweep for the gemini-ci-fix lane.

The lane is event-driven (workflow_run failure). Failures that happened while
the free tier was quota-dead — or before the lane existed — never get a fix
attempt. This sweep finds open PRs with failing checks and dispatches the
auto-fix workflow on demand (workflow_dispatch trigger).

Usage:
  python3 ci_fix_sweep.py            # scan + dispatch fixes
  python3 ci_fix_sweep.py --dry-run  # report only
Exit 0 always; dispatch failures are reported, not fatal.
"""
import json
import subprocess
import sys

REPO = "Themis128/cu130-slim"
FIX_WORKFLOW = "gemini-ci-fix.yml"
# workflows the lane covers — mirrors the workflow_run trigger list
COVERED = {
    "Social Automation Backend CI", "Full Stack Integration Tests", "Docker CI",
    "Docker Compose Validation", "Ruff Lint", "Env Manager CI", "Mail Worker CI",
    "Social Automation Frontend CI", "Security Scanning", "Trivy Security Scan",
}
MAX_ATTEMPTS = 3


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout


def main() -> int:
    dry = "--dry-run" in sys.argv
    prs = json.loads(gh("pr", "list", "--repo", REPO, "--state", "open",
                        "--json", "number,headRefName,isDraft"))
    dispatched, skipped = [], []
    for pr in prs:
        branch = pr["headRefName"]
        if pr["isDraft"] or branch.startswith(("dependabot/", "gemini-ci-fix-")):
            continue
        # latest run per covered workflow on this branch — any failures?
        runs = json.loads(gh(
            "run", "list", "--repo", REPO, "--branch", branch,
            "--json", "databaseId,conclusion,name,headSha", "--limit", "30"))
        failed = [r for r in runs if r["conclusion"] == "failure" and r["name"] in COVERED]
        if not failed:
            continue
        # attempt cap: count gemini-ci-fix commits on the branch
        try:
            log = subprocess.run(
                ["gh", "api", f"repos/{REPO}/commits?sha={branch}&per_page=100",
                 "--jq", "[.[] | select(.commit.message | startswith(\"gemini-ci-fix:\"))] | length"],
                capture_output=True, text=True).stdout.strip()
            attempts = int(log or 0)
        except Exception:  # noqa: BLE001
            attempts = 0
        if attempts >= MAX_ATTEMPTS:
            skipped.append(f"#{pr['number']} {branch}: {attempts} attempts — capped")
            continue
        target = failed[0]
        if dry:
            dispatched.append(f"#{pr['number']} {branch}: would dispatch for run {target['databaseId']} ({target['name']})")
            continue
        rc = subprocess.run(
            ["gh", "workflow", "run", FIX_WORKFLOW, "--repo", REPO,
             "-f", f"head_branch={branch}", "-f", f"failed_run_id={target['databaseId']}"],
            capture_output=True, text=True)
        if rc.returncode == 0:
            dispatched.append(f"#{pr['number']} {branch}: dispatched for run {target['databaseId']} ({target['name']})")
        else:
            skipped.append(f"#{pr['number']} {branch}: dispatch failed — {rc.stderr.strip()[:120]}")
    for line in dispatched:
        print(f"DISPATCHED {line}")
    for line in skipped:
        print(f"SKIPPED   {line}")
    if not dispatched and not skipped:
        print("no failing covered PRs found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
