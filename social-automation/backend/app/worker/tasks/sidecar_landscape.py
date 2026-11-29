"""Daily sidecar/browser-automation landscape audit → Nextcloud Notes + Slack.

Runs ``scripts/sidecar_landscape_audit.py`` which refreshes the rolling
"Sidecar Landscape Audit" note in the Nextcloud Notes app and reports
deltas (archived/stale tracked repos, new entrants above the stars
threshold). Deltas escalate to the alert lane; a clean sweep goes to the
digest lane.
"""

from __future__ import annotations

import json
import logging
import subprocess

from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


def _run_audit() -> tuple[int, dict]:
    proc = subprocess.run(
        ["python", "scripts/sidecar_landscape_audit.py"],
        capture_output=True,
        text=True,
        timeout=300,
        cwd="/app",
    )
    result: dict = {}
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT_JSON "):
            try:
                result = json.loads(line[len("RESULT_JSON ") :])
            except json.JSONDecodeError:
                logger.warning("sidecar audit: bad RESULT_JSON line")
    if not result:
        result = {"status": f"exit-{proc.returncode}", "deltas": [], "note": None}
    tail = "\n".join(proc.stdout.splitlines()[-30:]) + "\n" + proc.stderr[-800:]
    return proc.returncode, {**result, "_tail": tail}


async def _post(text: str, *, alert: bool) -> None:
    try:
        from app.services.slack_notifications import post_alert_to_slack, post_digest_text_to_slack

        if alert:
            await post_alert_to_slack(text)
        else:
            await post_digest_text_to_slack(text)
    except Exception:  # noqa: BLE001
        logger.exception("sidecar landscape slack post failed")


@celery_app.task(name="app.worker.tasks.sidecar_landscape.run_sidecar_landscape_audit")
def run_sidecar_landscape_audit() -> dict:
    rc, res = _run_audit()
    deltas = res.get("deltas") or []
    note = res.get("note")
    actionable = bool(deltas) or res.get("status") != "ok"

    if actionable:
        body = "\n".join(f"• {d}" for d in deltas) or res.get("_tail", "")[-600:]
        run_async_post = f":satellite_antenna: *Sidecar landscape audit* — {len(deltas)} delta(s)\n{body}\nNote: {note or 'write failed'}"
    else:
        run_async_post = (
            f":satellite_antenna: *Sidecar landscape audit* — clean sweep "
            f"({res.get('tracked', '?')} tracked, {res.get('new_candidates', 0)} new). "
            f"Note updated: {note}"
        )

    from app.worker._async import run_async

    run_async(_post(run_async_post, alert=actionable))
    return {"status": res.get("status"), "rc": rc, "deltas": len(deltas)}
