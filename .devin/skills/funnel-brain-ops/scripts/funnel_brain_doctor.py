#!/usr/bin/env python3
"""Read-only doctor for the SocialAuto funnel brain.

Runs from the repo host. It probes the production Docker deployment, Postgres
projection tables, funnel API route registration, Celery registration/beat
evidence, and (optionally) executes only funnel_brain.collect()+decide() for
the primary team. It never queues the daily brain, writes decisions, sends
mail, or resolves approvals.

Usage:
  python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py
  python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py --json
  python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py --no-preview
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_lib"))
from docker_container import resolve_container, resolve_in_names  # noqa: E402

FUNNEL_TASKS = {
    "app.worker.tasks.funnel_sync.run_funnel_sync",
    "app.worker.tasks.funnel_score.run_funnel_score",
    "app.worker.tasks.funnel_brain.run_funnel_brain",
    "app.worker.tasks.funnel_brain_proof.run_funnel_brain_proof_watch",
    "app.worker.tasks.funnel_audit.run_funnel_audit",
}
REQUIRED_CONTAINERS = ("social-api", "social-worker-default", "celery-beat", "social-postgres")


def run(
    cmd: list[str],
    *,
    timeout: int = 20,
    input_text: str | None = None,
    attempts: int = 1,
) -> subprocess.CompletedProcess[str]:
    """Run a command with small retry budget for Docker Desktop/WSL vsock flaps."""
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(max(1, attempts)):
        try:
            cp = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — doctor reports, never raises
            cp = subprocess.CompletedProcess(cmd, 999, "", str(exc))
        last = cp
        # Retry only transport-style failure/empty-success anomalies. Non-zero
        # output-bearing command failures are real evidence and returned at once.
        if cp.returncode == 0 and (cp.stdout.strip() or cp.stderr.strip() or attempt == attempts - 1):
            return cp
        if cp.returncode not in (0, 999):
            return cp
        if attempt < attempts - 1:
            time.sleep(0.7)
    return last or subprocess.CompletedProcess(cmd, 999, "", "no attempt ran")


def docker_py(container: str, code: str, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    name = resolve_container(container) or container
    return run(["docker", "exec", "-i", name, "python", "-"], input_text=code, timeout=timeout, attempts=2)


def psql(sql: str, *, timeout: int = 12) -> str:
    cp = run(
        ["docker", "exec", "social-postgres", "psql", "-U", "social_user", "-d", "social_automation", "-At", "-c", sql],
        timeout=timeout,
        attempts=2,
    )
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout).strip()[:300])
    return cp.stdout.strip()


def http_status(url: str, *, timeout: int = 8) -> tuple[int | None, str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "funnel-brain-doctor/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed ops URLs only
            return resp.status, resp.read(120).decode(errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(120).decode(errors="replace")
        except Exception:
            body = ""
        return exc.code, body
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)[:160]


def parse_ts(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def age_minutes(ts: datetime | None) -> float | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return round((datetime.now(UTC) - ts).total_seconds() / 60, 1)


class Doctor:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def add(self, name: str, status: str, summary: str, **evidence: Any) -> None:
        row = {"name": name, "status": status, "summary": summary}
        if evidence:
            row["evidence"] = evidence
        self.checks.append(row)

    def worst(self) -> str:
        statuses = {c["status"] for c in self.checks}
        if "fail" in statuses:
            return "fail"
        if "warn" in statuses:
            return "warn"
        return "ok"


def check_containers(d: Doctor) -> None:
    cp = run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}|{{.CreatedAt}}"], timeout=12, attempts=2)
    rows = {}
    for line in cp.stdout.splitlines():
        name, status, created = (line.split("|") + ["", ""])[:3]
        rows[name] = {"status": status, "created": created}
    live_names = list(rows)
    resolved = {}
    for req in REQUIRED_CONTAINERS:
        n = resolve_in_names(live_names, req)
        resolved[req] = rows[n] if n else None
    missing = [req for req in REQUIRED_CONTAINERS if resolved[req] is None]
    not_up = [req for req in REQUIRED_CONTAINERS
              if resolved[req] and not resolved[req]["status"].lower().startswith("up")]
    if missing or not_up:
        d.add("containers", "fail", f"missing={missing or '-'} not_up={not_up or '-'}", containers=rows)
    else:
        d.add("containers", "ok", "core SocialAuto containers are up", containers={k: resolved[k] for k in REQUIRED_CONTAINERS})


def check_api_routes(d: Doctor) -> None:
    base = "https://social.cloudless.gr"
    probes = {
        "health": (f"{base}/api/v1/health", {200}),
        "state_requires_auth": (f"{base}/api/v1/funnel/state", {401, 403}),
        "decisions_require_auth": (f"{base}/api/v1/funnel/decisions", {401, 403}),
        # GET is intentionally wrong for POST /conversion; 405 proves the route exists.
        "conversion_route_exists": (f"{base}/api/v1/funnel/conversion", {405}),
    }
    out = {}
    bad = []
    for name, (url, expected) in probes.items():
        status, body = http_status(url)
        out[name] = {"status": status, "expected": sorted(expected), "body": body[:80]}
        if status not in expected:
            bad.append(f"{name}={status}")
    if bad:
        d.add("api_routes", "fail", "funnel API probes failed: " + ", ".join(bad), probes=out)
    else:
        d.add("api_routes", "ok", "funnel routes are registered publicly and auth-gated as expected", probes=out)


def check_projection(d: Doctor) -> None:
    try:
        counts = psql(
            "SELECT 'persons=' || count(*) FROM funnel_persons "
            "UNION ALL SELECT 'snapshots=' || count(*) FROM funnel_stage_snapshots "
            "UNION ALL SELECT 'decisions=' || count(*) FROM funnel_decisions"
        )
        max_updated = psql("SELECT max(updated_at) FROM funnel_persons")
        snapshot_day = psql("SELECT max(snapshot_date) FROM funnel_stage_snapshots")
        by_stage = psql("SELECT stage || '=' || count(*) FROM funnel_persons GROUP BY stage ORDER BY 1")
    except Exception as exc:  # noqa: BLE001
        d.add("projection_tables", "fail", f"cannot query funnel projection tables: {exc}")
        return

    persons = 0
    decisions = 0
    for item in counts.splitlines():
        if item.startswith("persons="):
            persons = int(item.split("=", 1)[1])
        if item.startswith("decisions="):
            decisions = int(item.split("=", 1)[1])
    ts = parse_ts(max_updated)
    age = age_minutes(ts)
    snap_status = "ok" if snapshot_day == date.today().isoformat() else "warn"
    if persons == 0:
        snap_status = "fail"
    elif age is None or age > 130:
        snap_status = "fail"
    elif age > 70:
        snap_status = "warn"
    d.add(
        "projection_tables",
        snap_status,
        f"persons={persons}; snapshot_date={snapshot_day or '-'}; projection_age_min={age}; decisions={decisions}",
        counts=counts.splitlines(),
        by_stage=by_stage.splitlines(),
        snapshot_date=snapshot_day,
        max_updated=max_updated,
    )


def check_decisions(d: Doctor) -> None:
    try:
        raw = psql(
            "SELECT coalesce(max(sweep_day)::text,'-') || '|' || count(*)::text || '|' || "
            "count(*) FILTER (WHERE status='proposed')::text || '|' || "
            "count(*) FILTER (WHERE sweep_day=current_date)::text FROM funnel_decisions"
        )
    except Exception as exc:  # noqa: BLE001
        d.add("decision_log", "fail", f"cannot query funnel_decisions: {exc}")
        return
    latest, total, proposed, today = (raw.split("|") + ["0", "0", "0"])[:4]
    # Deploys after the 06:45 Athens beat legitimately leave decisions=0 on day one.
    # Treat that as a warning with an explicit next-run verification requirement.
    if int(today) > 0:
        status, msg = "ok", f"today_rows={today}, proposed={proposed}"
    elif int(total) == 0:
        status, msg = "warn", "no decisions yet — verify after the next 06:45 Athens sweep before trusting the approval lane"
    else:
        status, msg = "warn", f"latest sweep is {latest}; no rows today"
    d.add("decision_log", status, msg, latest_sweep=latest, total=int(total), proposed=int(proposed), today=int(today))


def check_celery(d: Doctor) -> None:
    worker = (resolve_container("social-worker-default", "social-worker-publishing",
                                "social-api") or "social-worker-default")
    cp = run(
        ["docker", "exec", worker, "celery", "-A", "app.worker.celery_app", "inspect", "registered"],
        timeout=25,
    )
    text = cp.stdout + cp.stderr
    found = sorted(task for task in FUNNEL_TASKS if task in text)
    missing = sorted(FUNNEL_TASKS - set(found))
    if cp.returncode != 0 or missing:
        d.add("celery_registration", "fail", f"missing funnel task registrations: {missing or ['inspect failed']}")
    else:
        d.add("celery_registration", "ok", "all funnel tasks registered on social-worker-default", tasks=found)

    code = """from app.worker.celery_app import celery_app
for k,v in celery_app.conf.beat_schedule.items():
    if 'funnel' in k or k == 'nurture-sweep':
        print(k + '|' + str(v.get('task')) + '|' + str(v.get('schedule')))
"""
    cp2 = docker_py("celery-beat", code, timeout=20)
    entries = [line for line in cp2.stdout.splitlines() if "|" in line]
    if entries:
        d.add("beat_schedule", "ok", f"{len(entries)} funnel-related beat entries present", entries=entries)
    else:
        d.add("beat_schedule", "fail", "no funnel beat entries readable from celery-beat", stderr=cp2.stderr[-300:])


def check_recent_execution(d: Doctor) -> None:
    cp = run(["docker", "logs", "--since", "26h", "social-worker-default"], timeout=25)
    text = cp.stdout + cp.stderr
    sync_successes = len(re.findall(r"funnel_sync\.run_funnel_sync.*succeeded", text))
    score_successes = len(re.findall(r"funnel_score\.run_funnel_score.*succeeded", text))
    brain_successes = len(re.findall(r"funnel_brain\.run_funnel_brain.*succeeded", text))
    mautic_rcs = re.findall(r"'mautic_rc':\s*(\d+)", text)
    funnel_state_rcs = re.findall(r"'funnel_state_rc':\s*(\d+)", text)
    status = "ok"
    notes = []
    if sync_successes == 0:
        status = "fail"
        notes.append("no successful funnel-sync in the last 26h")
    if funnel_state_rcs and funnel_state_rcs[-1] != "0":
        status = "fail"
        notes.append(f"latest funnel_state_rc={funnel_state_rcs[-1]}")
    if mautic_rcs and mautic_rcs[-1] != "0":
        status = "warn" if status == "ok" else status
        notes.append(f"latest mautic_rc={mautic_rcs[-1]} (CRM→Mautic leg failing; see mautic-doctor-ops)")
    if brain_successes == 0:
        notes.append("no completed brain sweep in current worker logs — expected if production deployed after 06:45 Athens")
    d.add(
        "recent_execution",
        status,
        "; ".join(notes) or "recent funnel-sync/score/brain execution looks healthy",
        funnel_sync_successes=sync_successes,
        funnel_score_successes=score_successes,
        funnel_brain_successes=brain_successes,
        latest_mautic_rc=(mautic_rcs[-1] if mautic_rcs else None),
        latest_funnel_state_rc=(funnel_state_rcs[-1] if funnel_state_rcs else None),
    )


def check_approval_surface(d: Doctor) -> None:
    code = """import os
from app.core.config import get_settings
s=get_settings()
print('action_secret_set=' + str(bool((getattr(s,'FUNNEL_DECISION_ACTION_SECRET','') or '').strip())))
print('jwt_fallback_set=' + str(bool((getattr(s,'JWT_SECRET_KEY','') or '').strip())))
print('webhook_base_set=' + str(bool((getattr(s,'TELEGRAM_WEBHOOK_BASE','') or '').strip())))
print('dispatch_enabled=' + str(bool(getattr(s,'FUNNEL_BRAIN_DISPATCH_ENABLED', True))))
print('brain_time=' + str(getattr(s,'FUNNEL_BRAIN_HOUR','?')) + ':' + str(getattr(s,'FUNNEL_BRAIN_MINUTE','?')))
"""
    cp = docker_py("social-api", code, timeout=15)
    vals = dict(line.split("=", 1) for line in cp.stdout.splitlines() if "=" in line)
    if cp.returncode != 0:
        d.add("approval_surface", "fail", "cannot inspect approval config inside social-api", stderr=cp.stderr[-250:])
        return
    if vals.get("action_secret_set") == "True" or vals.get("jwt_fallback_set") == "True":
        d.add("approval_surface", "ok", "signed approval tokens have a server-side secret; config values not printed", **vals)
    else:
        d.add("approval_surface", "fail", "neither FUNNEL_DECISION_ACTION_SECRET nor JWT_SECRET_KEY is set", **vals)


def preview_brain(d: Doctor) -> None:
    try:
        team_id = psql("SELECT team_id FROM funnel_persons GROUP BY team_id ORDER BY count(*) DESC LIMIT 1")
    except Exception as exc:  # noqa: BLE001
        d.add("brain_preview", "warn", f"cannot choose primary team for preview: {exc}")
        return
    if not team_id:
        d.add("brain_preview", "warn", "no funnel persons yet, so there is nothing to preview")
        return
    code = f'''import asyncio, json, logging
logging.disable(logging.CRITICAL)
from sqlalchemy import select
from app.db.session import async_session_maker
from app.models.user import Team
from app.services.funnel_brain import collect, decide
async def main():
    async with async_session_maker() as db:
        team = await db.get(Team, "{team_id}")
        snap = await collect(db, team.id)
        ds = decide(snap)
        payload = {{
            "team_id": str(team.id),
            "stage_counts": {{str(k): int(v) for k, v in snap.stage_counts.items()}},
            "queues": {{str(k): int(v.persons) for k, v in snap.queues.items()}},
            "decisions": [{{
                "kind": x.kind, "cohort": x.cohort, "priority": x.priority,
                "est_sends": x.est_sends, "requires_approval": x.requires_approval,
                "reason": x.reason[:180],
            }} for x in ds],
        }}
        print("PREVIEW " + json.dumps(payload, default=str))
asyncio.run(main())
'''
    cp = docker_py("social-api", code, timeout=45)
    line = next((ln for ln in cp.stdout.splitlines() if ln.startswith("PREVIEW ")), None)
    if not line:
        d.add("brain_preview", "warn", "collect()+decide() preview did not complete", stderr=(cp.stderr or cp.stdout)[-500:])
        return
    payload = json.loads(line[len("PREVIEW "):])
    decisions = payload.get("decisions") or []
    approval = sum(1 for x in decisions if x.get("requires_approval"))
    d.add(
        "brain_preview",
        "ok",
        f"read-only preview produced {len(decisions)} decision(s), {approval} approval-gated",
        **payload,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ap.add_argument("--no-preview", action="store_true", help="skip the read-only collect()+decide() preview")
    args = ap.parse_args()

    d = Doctor()
    check_containers(d)
    check_api_routes(d)
    check_projection(d)
    check_decisions(d)
    check_celery(d)
    check_recent_execution(d)
    check_approval_surface(d)
    if not args.no_preview:
        preview_brain(d)

    verdict = d.worst()
    if args.json:
        print(json.dumps({"verdict": verdict, "checks": d.checks}, indent=2, default=str))
    else:
        print(f"funnel-brain doctor verdict: {verdict.upper()}")
        for c in d.checks:
            print(f"[{c['status']:4}] {c['name']}: {c['summary']}")
            ev = c.get("evidence") or {}
            if c["name"] in {"beat_schedule", "recent_execution"} and ev:
                print("       " + json.dumps(ev, default=str)[:900])
        print("\nSafety: this doctor is read-only. Do not queue run_funnel_brain manually unless you accept real dispatches — reversible kinds can send nurture mail when FUNNEL_BRAIN_DISPATCH_ENABLED=true.")
    return 1 if verdict == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
