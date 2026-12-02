#!/usr/bin/env python3
"""Classify funnel/Mautic state as active incident vs unfinished proof.

This is the missing "is it actually broken?" layer above the detailed doctors:
it uses durable artifacts (containers, projection freshness, Mautic API shape,
decision/brain evidence) instead of treating absent log lines as an outage.
It is read-only and never prints secrets.

Exit codes: 0=ok, 1=proof-pending/degraded, 2=active-incident, 3=probe-error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

CORE = ("social-api", "social-worker-default", "celery-beat", "social-postgres", "mautic", "mautic-cron")


def run(cmd: list[str], *, timeout: int = 15, input_text: str | None = None, attempts: int = 2) -> subprocess.CompletedProcess[str]:
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(max(1, attempts)):
        try:
            cp = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            cp = subprocess.CompletedProcess(cmd, 999, "", str(exc))
        last = cp
        if cp.returncode not in (0, 999):
            return cp
        if cp.returncode == 0 and (cp.stdout.strip() or cp.stderr.strip() or attempt == attempts - 1):
            return cp
        if attempt < attempts - 1:
            time.sleep(0.6)
    return last or subprocess.CompletedProcess(cmd, 999, "", "no attempt ran")


def psql(sql: str) -> str:
    cp = run(["docker", "exec", "social-postgres", "psql", "-U", "social_user", "-d", "social_automation", "-At", "-c", sql], timeout=12)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout).strip()[:240])
    return cp.stdout.strip()


def docker_exec(container: str, *args: str, timeout: int = 15, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return run(["docker", "exec", "-i", container, *args], timeout=timeout, input_text=input_text)


def add(rows: list[dict[str, Any]], name: str, status: str, summary: str, **evidence: Any) -> None:
    row: dict[str, Any] = {"name": name, "status": status, "summary": summary}
    if evidence:
        row["evidence"] = evidence
    rows.append(row)


def container_map() -> dict[str, str]:
    """Inspect required containers directly.

    ``docker ps`` occasionally returns an empty inventory during Docker
    Desktop/WSL vsock flaps even while ``docker exec``/``inspect`` against the
    same containers succeeds. Treat direct inspect as the source of truth so a
    transport flap cannot fabricate a mass-missing-container incident.
    """
    out: dict[str, str] = {}
    for name in CORE:
        cp = run(
            [
                "docker",
                "inspect",
                name,
                "--format",
                "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
            ],
            timeout=8,
            attempts=2,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            state, health = (cp.stdout.strip().split("|") + ["none"])[:2]
            suffix = f" ({health})" if health not in ("", "none") else ""
            out[name] = f"Up{suffix}" if state == "running" else state
    return out


def check_containers(rows: list[dict[str, Any]]) -> bool:
    cmap = container_map()
    missing = [c for c in CORE if c not in cmap]
    down = [c for c in CORE if c in cmap and not cmap[c].lower().startswith("up")]
    unhealthy = [c for c in ("social-api", "mautic", "mautic-cron") if "(unhealthy)" in cmap.get(c, "").lower()]
    if missing or down:
        add(rows, "containers", "fail", f"missing={missing or '-'} down={down or '-'}", statuses={c: cmap.get(c) for c in CORE})
        return False
    if unhealthy:
        add(rows, "containers", "fail", f"unhealthy={unhealthy}", statuses={c: cmap.get(c) for c in CORE})
        return False
    add(rows, "containers", "ok", "core funnel/Mautic containers are up and healthy", statuses={c: cmap.get(c) for c in CORE})
    return True


def projection_facts() -> dict[str, Any]:
    sql = (
        "SELECT "
        "'persons=' || (SELECT count(*) FROM funnel_persons) || "
        "'|age_min=' || coalesce((SELECT round(extract(epoch from (now()-max(updated_at)))/60,1)::text FROM funnel_persons),'-') || "
        "'|snapshot_date=' || coalesce((SELECT max(snapshot_date)::text FROM funnel_stage_snapshots),'-') || "
        "'|snapshot_rows_today=' || (SELECT count(*) FROM funnel_stage_snapshots WHERE snapshot_date=current_date) || "
        "'|decisions=' || (SELECT count(*) FROM funnel_decisions) || "
        "'|decisions_today=' || (SELECT count(*) FROM funnel_decisions WHERE sweep_day=current_date) || "
        "'|latest_decision_day=' || coalesce((SELECT max(sweep_day)::text FROM funnel_decisions),'-')"
    )
    raw = psql(sql)
    facts: dict[str, Any] = {}
    for part in raw.split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            facts[k] = v
    for key in ("persons", "snapshot_rows_today", "decisions", "decisions_today"):
        facts[key] = int(facts.get(key) or 0)
    facts["age_min"] = float(facts.get("age_min") or 999999.0)
    return facts


def check_projection(rows: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
    try:
        facts = projection_facts()
    except Exception as exc:  # noqa: BLE001
        add(rows, "projection_artifacts", "fail", f"cannot query funnel projection artifacts: {exc}")
        return False, {}
    if facts["persons"] == 0:
        status = "fail"
    elif facts["age_min"] > 130:
        status = "fail"
    elif facts["age_min"] > 70 or not facts["snapshot_rows_today"]:
        status = "warn"
    else:
        status = "ok"
    add(
        rows,
        "projection_artifacts",
        status,
        f"persons={facts['persons']}; age_min={facts['age_min']}; snapshot_date={facts.get('snapshot_date')}; decisions={facts['decisions']}",
        **facts,
    )
    return status != "fail", facts


def probe_mautic(rows: list[dict[str, Any]]) -> bool:
    code = r'''import asyncio, json
import httpx
from app.services.mautic_client import _cfg, _headers
async def main():
    base,user,pw,host=_cfg()
    out={"configured":bool(base and user and pw), "public_host":host}
    if out["configured"]:
        async with httpx.AsyncClient(timeout=10, auth=(user,pw), headers=_headers(), follow_redirects=False) as c:
            r=await c.get(base+"/api/contacts", params={"limit":1,"minimal":"true"})
            out.update({"http_status":r.status_code,"installer_redirect":"installer" in (r.headers.get("location") or ""),"total":None})
            if r.headers.get("content-type","").startswith("application/json"):
                try: out["total"]=r.json().get("total")
                except Exception: pass
    print("PROBE "+json.dumps(out))
asyncio.run(main())
'''
    cp = docker_exec("social-api", "python", "-c", code, timeout=18)
    line = next((ln for ln in cp.stdout.splitlines() if ln.startswith("PROBE ")), None)
    if not line:
        add(rows, "mautic_api", "fail", "could not execute Mautic API probe", detail=(cp.stderr or cp.stdout)[-240:])
        return False
    probe = json.loads(line[len("PROBE "):])
    if probe.get("http_status") == 200:
        add(rows, "mautic_api", "ok", f"Mautic contacts API returns 200; total={probe.get('total')}", **probe)
        return True
    add(rows, "mautic_api", "fail", f"Mautic API is not healthy: status={probe.get('http_status')} installer_redirect={probe.get('installer_redirect')}", **probe)
    return False


def worker_evidence() -> dict[str, int]:
    cp = run(["docker", "logs", "--since", "26h", "social-worker-default"], timeout=20)
    text = cp.stdout + cp.stderr
    return {
        "sync_successes": len(re.findall(r"funnel_sync\.run_funnel_sync.*succeeded", text)),
        "score_successes": len(re.findall(r"funnel_score\.run_funnel_score.*succeeded", text)),
        "brain_successes": len(re.findall(r"funnel_brain\.run_funnel_brain.*succeeded", text)),
    }


def athens_sweep_facts() -> dict[str, Any]:
    now = datetime.now(ZoneInfo("Europe/Athens"))
    today_run = now.replace(hour=6, minute=45, second=0, microsecond=0)
    last_run = today_run if now >= today_run else today_run - timedelta(days=1)
    next_run = today_run if now < today_run else today_run + timedelta(days=1)
    return {
        "athens_now": now.isoformat(timespec="minutes"),
        "last_expected_sweep": last_run.isoformat(timespec="minutes"),
        "next_expected_sweep": next_run.isoformat(timespec="minutes"),
        "minutes_since_last_expected": round((now - last_run).total_seconds() / 60, 1),
    }


def check_brain_proof(rows: list[dict[str, Any]], facts: dict[str, Any]) -> None:
    ev = worker_evidence()
    timing = athens_sweep_facts()
    decisions_today = int(facts.get("decisions_today") or 0)
    if decisions_today or ev["brain_successes"]:
        add(rows, "brain_daily_proof", "ok", f"daily brain proof exists (decisions_today={decisions_today}, brain_successes={ev['brain_successes']})", **ev, **timing)
        return
    since = float(timing["minutes_since_last_expected"])
    status = "fail" if since > 26 * 60 else "warn"
    add(
        rows,
        "brain_daily_proof",
        status,
        "no decision rows or completed brain sweep evidence yet; this is unfinished proof unless it persists past the next 06:45 Athens sweep",
        **ev,
        **timing,
    )


def build_report() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    containers_ok = check_containers(rows)
    projection_ok, facts = check_projection(rows)
    mautic_ok = probe_mautic(rows) if containers_ok else False
    if facts:
        check_brain_proof(rows, facts)

    hard_fail = any(r["status"] == "fail" for r in rows)
    warn = any(r["status"] == "warn" for r in rows)
    if hard_fail:
        verdict = "active-incident"
        interpretation = "At least one hard health artifact is failing; treat as an operational incident, not merely missing proof."
        code = 2
    elif warn:
        verdict = "proof-pending"
        interpretation = "Core artifacts are healthy, but at least one proof point is still time-dependent or missing. Do not classify as an active incident yet."
        code = 1
    elif containers_ok and projection_ok and mautic_ok:
        verdict = "ok"
        interpretation = "Core funnel/Mautic artifacts and proof points are green."
        code = 0
    else:
        verdict = "probe-error"
        interpretation = "The proof tool could not collect enough evidence."
        code = 3
    return {"verdict": verdict, "exit_code": code, "interpretation": interpretation, "checks": rows}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    try:
        report = build_report()
    except Exception as exc:  # noqa: BLE001
        report = {"verdict": "probe-error", "exit_code": 3, "interpretation": str(exc), "checks": []}
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"funnel proof verdict: {report['verdict']}")
        print(report["interpretation"])
        for row in report["checks"]:
            print(f"[{row['status']:<4}] {row['name']}: {row['summary']}")
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
