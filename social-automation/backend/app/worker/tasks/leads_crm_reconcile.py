"""Celery task — reconcile leads.meta_data.espocrm_lead_id against EspoCRM truth.

Runs every 6h. The funnel 'In CRM' metric counts a lead as synced only when
``meta_data.espocrm_lead_id`` is set (datalake_export ``espocrm_synced``), and
that write-back only happens when the fire-and-forget cloudless leads webhook
roundtrip succeeds — worker restarts, timeouts and non-2xx responses silently
drop it, so genuinely synced leads drift to "not in CRM" forever (observed:
22 espo_crm-sourced leads — in the CRM by construction — reporting 0 in CRM).

Per run (capped):

- select leads missing the write-back, least-recently-checked first
- look the email up in EspoCRM (read-only) — found → write the id back
- not found → re-fire the cloudless leads webhook with ``operation=resync``
  (the webhook performs the upsert AND the write-back on success) — except
  ``source=espo_crm`` rows, which came FROM the CRM and are never resurrected
- leads younger than 1h are deferred — their in-flight webhook may still land

Synthetic messenger/IG placeholder emails are skipped — they can never match
a CRM contact. A single lead failure never aborts the sweep.
"""

import json
import logging
from datetime import UTC, datetime, timedelta

from celery import shared_task
from sqlalchemy import select

from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

celery_app.set_default()
celery_app.set_current()

logger = logging.getLogger(__name__)

_RUN_CAP = 100
_RESYNC_MIN_AGE = timedelta(hours=1)


def reconcile_decision(*, source: str, espo_id: str | None, too_fresh: bool) -> str:
    """Pure routing for one lead — module-level so tests cover the matrix.

    writeback — the email exists in EspoCRM; record the id locally.
    skip      — the lead originated in the CRM; never resurrect it there.
    defer     — too new; the in-flight webhook may still write back.
    resync    — genuinely missing; re-fire the webhook upsert path.
    """
    if espo_id:
        return "writeback"
    if source == "espo_crm":
        return "skip"
    if too_fresh:
        return "defer"
    return "resync"


@shared_task(name="app.worker.tasks.leads_crm_reconcile.reconcile_leads_crm", bind=True, max_retries=0)
def reconcile_leads_crm(self):
    return run_async(_run())


async def _lookup_espo_id(email: str) -> str | None:
    """Read-only EspoCRM Lead id lookup by exact email — never writes."""
    from app.services.espocrm_client import espo_get

    found = await espo_get(
        "/Lead",
        params={
            "searchParams": json.dumps(
                {
                    "maxSize": 1,
                    "select": ["id"],
                    "where": [{"type": "equals", "attribute": "emailAddress", "value": email}],
                }
            )
        },
    )
    rows = found.get("list") or []
    return str(rows[0]["id"]) if rows and rows[0].get("id") else None


async def _run() -> dict:
    from app.models.lead import Lead
    from app.services import espocrm_client
    from app.services.leads import (
        _is_synthetic_email,
        _is_test_notify_lead,
        _lead_payload,
        _post_cloudless_leads_webhook,
        is_reserved_email_domain,
    )

    stats = {"candidates": 0, "writeback": 0, "resync": 0, "skip": 0, "defer": 0, "skipped_synthetic": 0, "skipped_test": 0, "errors": 0}
    if not espocrm_client.configured():
        logger.info("[leads-crm-reconcile] EspoCRM not configured — nothing to do")
        return stats

    async with task_session() as db:
        checked = Lead.meta_data["crm_reconcile_checked_at"].astext
        leads = (
            (
                await db.execute(
                    select(Lead)
                    .where(Lead.meta_data["espocrm_lead_id"].astext.is_(None))
                    # Permanent no-ops (empty / synthetic placeholder emails) can
                    # never gain a CRM id — exclude them in SQL so the 100-row
                    # cap is not burned re-selecting the same cohort every run.
                    .where(Lead.email.isnot(None), Lead.email != "")
                    .where(~Lead.email.ilike("%@messenger.local"))
                    .where(~Lead.email.ilike("%@instagram.local"))
                    # Rotate the window: never-checked first, then oldest check.
                    .order_by(checked.is_(None).desc(), checked.asc(), Lead.created_at.asc())
                    .limit(_RUN_CAP)
                )
            )
            .scalars()
            .all()
        )
        stats["candidates"] = len(leads)
        now = datetime.now(UTC)
        cutoff = now - _RESYNC_MIN_AGE

        for lead in leads:
            try:
                # Stamp every processed row so the next run's window advances
                # past chronic no-ops (failing resyncs, deferred rows).
                md = dict(lead.meta_data or {})
                md["crm_reconcile_checked_at"] = now.isoformat()
                lead.meta_data = md
                email = (lead.email or "").strip().lower()
                if not email or _is_synthetic_email(email):
                    stats["skipped_synthetic"] += 1
                    continue
                if is_reserved_email_domain(email) or _is_test_notify_lead(lead):
                    # RFC-2606 documentation domains + CI/synthetic marker leads —
                    # never upserted into the real CRM (live rehearsal 2026-12-06:
                    # the oldest candidates were example.com seed rows).
                    stats["skipped_test"] += 1
                    continue
                espo_id = await _lookup_espo_id(email)
                created = lead.created_at
                if created is not None and created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                source = lead.source.value if hasattr(lead.source, "value") else str(lead.source)
                action = reconcile_decision(source=source, espo_id=espo_id, too_fresh=bool(created and created > cutoff))

                if action == "writeback":
                    md = dict(lead.meta_data or {})
                    md["espocrm_lead_id"] = espo_id
                    lead.meta_data = md
                    lead.updated_at = datetime.now(UTC)
                    stats["writeback"] += 1
                elif action == "resync":
                    payload = {"event": "lead.upserted", "operation": "resync", "lead": _lead_payload(lead)}
                    await _post_cloudless_leads_webhook(payload)
                    stats["resync"] += 1
                else:
                    stats[action] += 1
            except Exception:  # noqa: BLE001 — one bad lead must not stop the sweep
                stats["errors"] += 1
                logger.warning("[leads-crm-reconcile] lead %s failed", getattr(lead, "id", "?"), exc_info=True)
        await db.commit()

    logger.info("[leads-crm-reconcile] %s", stats)
    return stats
