"""Funnel-sync beat — EspoCRM→Mautic contact sync + MinIO funnel-zone export.

Runs `scripts/mautic_sync.py --apply` then `scripts/lake_export.py --apply`
as subprocesses (they're entry-point scripts, not importable services).
"""

import json
import subprocess

from app.worker.celery_app import celery_app

_BACKEND = "/app"


def _run(script: str, timeout: int = 600) -> tuple[int, str]:
    r = subprocess.run(["python", f"scripts/{script}", "--apply"], cwd=_BACKEND, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr)[-500:]


def _dbt_run() -> tuple[int, str]:
    """Refresh the funnel dbt models (lead tiers, conversions, engagement)
    into the DuckDB mart — Postgres-attached, writes to /tmp/dbt."""
    import os
    import re

    env = dict(os.environ)
    m = re.search(r"://[^:]+:([^@]+)@", env.get("DATABASE_URL", ""))
    env["PGPASSWORD"] = m.group(1) if m else ""
    env["DBT_LOG_PATH"] = "/tmp/dbt/logs"
    env["DBT_TARGET_PATH"] = "/tmp/dbt/target"
    r = subprocess.run(["dbt", "run", "--profiles-dir", "."], cwd="/app/dbt", capture_output=True, text=True, timeout=600, env=env)
    return r.returncode, (r.stdout + r.stderr)[-500:]


def _funnel_state_refresh() -> tuple[int, str]:
    """Rebuild the funnel_persons projection + today's stage snapshot.

    Failure-isolated: a projection error must not fail the CRM/Mautic/lake
    sync — the projection is rebuildable on the next sweep anyway.
    """
    try:
        from app.services import funnel_state
        from app.worker._async import get_session_factory, run_async

        result = run_async(funnel_state.rebuild(session_factory=get_session_factory()), timeout=300)
        return 0, json.dumps(result, default=str)[-500:]
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)[-500:]


@celery_app.task(name="app.worker.tasks.funnel_sync.run_funnel_sync")
def run_funnel_sync() -> dict:
    """Hourly: CRM→Mautic sync, funnel-zone MinIO export, dbt metrics refresh,
    funnel_persons projection rebuild."""
    rc1, out1 = _run("mautic_sync.py")
    rc2, out2 = _run("lake_export.py", timeout=1200)  # export runs ~13min; 600s timed out
    rc3, out3 = _dbt_run()
    rc4, out4 = _funnel_state_refresh()
    return {
        "mautic_rc": rc1,
        "lake_rc": rc2,
        "dbt_rc": rc3,
        "funnel_state_rc": rc4,
        "mautic": out1,
        "lake": out2,
        "dbt": out3,
        "funnel_state": out4,
    }
