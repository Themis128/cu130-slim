"""LinkedIn lead-gen → CRM. Pulls form responses → Lead rows (dedup by URN)."""

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


def extract_company_size(answers: dict) -> object:
    """Coerce the LinkedIn lead-gen company-size answer into a LeadCompanySize.

    Form questions are custom-labelled — match any question mentioning both
    'compan' and 'size' (plus the bare 'employees' fallback), then run the
    shared coercion so free-text answers land in the canonical buckets.
    Pure helper, module-level for test coverage.
    """
    from app.services.leads import coerce_company_size

    for question, answer in (answers or {}).items():
        ql = (question or "").lower()
        if ("compan" in ql and "size" in ql) or ql.strip() in ("companysize", "employees", "company size"):
            return coerce_company_size(answer)
    return None


@shared_task(name="app.worker.tasks.linkedin_leads_sync.sync_linkedin_leads", bind=True, max_retries=0)
def sync_linkedin_leads(self):
    from app.worker._async import run_async

    return run_async(_run())


async def _run():
    from sqlalchemy import select

    from app.models.lead import Lead, LeadSource
    from app.models.social_account import SocialAccount
    from app.services import linkedin_ads
    from app.worker._async import task_session

    new = 0
    async with task_session() as db:
        acc = (await db.execute(select(SocialAccount).where(SocialAccount.platform == "linkedin"))).scalars().first()
        accs = await linkedin_ads.ad_accounts(db)
        for a in accs:
            acct_urn = a.get("urn") or f"urn:li:sponsoredAccount:{a.get('id')}"
            responses = await linkedin_ads.lead_form_responses(db, acct_urn)
            for f in responses:
                resp_id = f.get("id") or ""
                if not resp_id:
                    continue
                if (await db.execute(select(Lead).where(Lead.meta_data["linkedin_response_id"].astext == resp_id))).scalars().first():
                    continue
                answers = {a.get("question", ""): a.get("answer", "") for a in f.get("formResponse", []) or f.get("answers", [])}
                fname = (answers.get("firstName") or "").strip()
                lname = (answers.get("lastName") or "").strip()
                db.add(
                    Lead(
                        team_id=acc.team_id if acc else None,
                        source=LeadSource.linkedin_ads,
                        social_account_id=acc.id if acc else None,
                        name=(f"{fname} {lname}".strip() or "LinkedIn Lead")[:200],
                        email=(answers.get("emailAddress") or answers.get("email") or "")[:320],
                        company_size=extract_company_size(answers),
                        interest=None,
                        notes=f"LinkedIn lead-gen response {resp_id}",
                        meta_data={"linkedin_response_id": resp_id},
                    )
                )
                new += 1
        await db.commit()
    logger.info("[li-leads] %d new leads", new)
    return {"new_leads": new}
