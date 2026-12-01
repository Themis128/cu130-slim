#!/usr/bin/env python3
"""gh_wedge.py — detect and heal wedged GitHub Actions runs.

A "wedged" run is one whose job/step stays ``in_progress`` far beyond its
normal duration — typically because the runner vanished mid-step (logs
return BlobNotFound) or the step deadlocked. Standard ``cancel`` then
silently no-ops, and ``gh run rerun`` refuses with the misleading
"its workflow file may be broken" (cli/cli#9221 — the real 403 reason is
"workflow is already running").

Usage:
    gh_wedge.py detect <run_id>          # classify one run
    gh_wedge.py heal <run_id> [--pr N]   # run the cancel→force-cancel ladder
    gh_wedge.py watch <pr> [--minutes M] # poll a PR's checks for wedges/fails
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request

REPO = "Themis128/cu130-slim"
WEDGE_MINUTES = 30  # step in_progress longer than this ⇒ suspect


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], capture_output=True, text=True).stdout


def api(path: str, method: str = "GET"):
    out = subprocess.run(
        ["gh", "api", path, "-X", method], capture_output=True, text=True
    )
    try:
        return json.loads(out.stdout) if out.stdout.strip() else {}
    except json.JSONDecodeError:
        return {"_raw": out.stdout, "_err": out.stderr}


def run_info(run_id: str) -> dict:
    return api(f"repos/{REPO}/actions/runs/{run_id}")


def job_steps(run_id: str) -> list[dict]:
    jobs = api(f"repos/{REPO}/actions/runs/{run_id}/jobs?per_page=50")
    steps = []
    for job in jobs.get("jobs", []):
        for s in job.get("steps", []):
            steps.append({**s, "job": job.get("name")})
    return steps


def step_age_min(step: dict) -> float | None:
    started = step.get("started_at")
    if not started:
        return None
    from datetime import datetime, timezone

    t = datetime.fromisoformat(started.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - t).total_seconds() / 60


def logs_blob_gone(run_id: str) -> bool:
    """Runner-vanished signature: job logs endpoint returns BlobNotFound."""
    proc = subprocess.run(
        ["gh", "api", f"repos/{REPO}/actions/runs/{run_id}/logs"],
        capture_output=True,
        text=True,
    )
    return "BlobNotFound" in proc.stdout + proc.stderr


def classify(run_id: str) -> str:
    run = run_info(run_id)
    status, concl = run.get("status"), run.get("conclusion")
    if status == "completed":
        return f"completed/{concl}"
    if status != "in_progress":
        return status or "unknown"
    live = [s for s in job_steps(run_id) if s.get("status") == "in_progress"]
    if not live:
        return "in_progress/no-active-step (queued or between steps)"
    oldest = max((step_age_min(s) or 0 for s in live))
    gone = logs_blob_gone(run_id)
    if oldest > WEDGE_MINUTES or gone:
        return f"WEDGED step_age={oldest:.0f}m logs_blob_gone={gone}"
    return f"running step_age={oldest:.0f}m"


def heal(run_id: str, pr: str | None = None) -> int:
    print(f"run {run_id}: {classify(run_id)}")
    print("> POST cancel …")
    api(f"repos/{REPO}/actions/runs/{run_id}/cancel", "POST")
    for i in range(12):  # ~3 min grace
        time.sleep(15)
        st = run_info(run_id)
        if st.get("status") == "completed":
            print(f"cancelled → {st.get('conclusion')}")
            return 0
    print("> cancel ignored — POST force-cancel …")
    api(f"repos/{REPO}/actions/runs/{run_id}/force-cancel", "POST")
    for i in range(8):  # ~2 min
        time.sleep(15)
        st = run_info(run_id)
        if st.get("status") == "completed":
            print(f"force-cancelled → {st.get('conclusion')}")
            return 0
    print(
        "still in_progress — runner is dead; GitHub will fail it on its own\n"
        "or it needs a Support ticket. Meanwhile retrigger CI on a new head:\n"
        "  git commit --allow-empty -m 'ci: retrigger' && git push\n"
        + (f"  (PR #{pr} checks bind to head SHA — the wedged run stops mattering)" if pr else "")
    )
    return 1


def watch(pr: str, minutes: int) -> int:
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        checks = json.loads(gh("pr", "checks", pr, "--json", "name,state,link") or "[]")
        pending = [c for c in checks if c.get("state") in ("PENDING", "QUEUED", "IN_PROGRESS", "WAITING")]
        failing = [c for c in checks if c.get("state") == "FAILURE"]
        for c in failing:
            print(f"FAIL {c['name']} {c.get('link','')}")
        # extract run ids from pending check links and classify oldest
        wedged = []
        for c in pending:
            link = c.get("link") or ""
            if "/runs/" in link:
                rid = link.split("/runs/")[1].split("/")[0]
                cls = classify(rid)
                if cls.startswith("WEDGED"):
                    wedged.append((c["name"], rid, cls))
        for name, rid, cls in wedged:
            print(f"WEDGED {name} run={rid} {cls}")
        view = json.loads(gh("pr", "view", pr, "--json", "state,mergedAt") or "{}")
        if view.get("state") == "MERGED" or view.get("mergedAt"):
            print(f"PR #{pr} MERGED")
            return 0
        if failing:
            print(f"{len(failing)} failing check(s) — see FAIL lines above")
            return 1
        time.sleep(60)
    print("watch window expired — still pending")
    return 2


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    cmd, target = sys.argv[1], sys.argv[2]
    if cmd == "detect":
        print(classify(target))
        return 0
    if cmd == "heal":
        pr = sys.argv[sys.argv.index("--pr") + 1] if "--pr" in sys.argv else None
        return heal(target, pr)
    if cmd == "watch":
        minutes = int(sys.argv[sys.argv.index("--minutes") + 1]) if "--minutes" in sys.argv else 60
        return watch(target, minutes)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
