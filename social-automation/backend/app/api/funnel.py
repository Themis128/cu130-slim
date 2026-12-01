"""Funnel API — conversion ingest (lead→CTA→checkout join) + state report.

POST /funnel/conversion is the machine-to-machine ingest the checkout/CRM
side (Polar webhook relay on cloudless.gr, EspoCRM automation, ad-platform
offline-conversion uploads) posts into. It links the event to the SocialAuto
lead by email so funnel_score/dbt close the loop.

GET /funnel/state reports the live funnel: lead tiers, conversion counts,
per-campaign revenue — the data-driven read the monetization layer answers.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user, require_admin
from app.core.config import get_settings
from app.db.session import get_db
from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus
from app.models.lead import Lead
from app.models.user import TeamMember, User
from app.services.funnel_brain import (
    decision_payload,
    resolve_decision,
    verify_decision_action_token,
)

router = APIRouter()


class ConversionIn(BaseModel):
    email: str | None = None
    lead_id: uuid.UUID | None = None
    post_id: uuid.UUID | None = None
    platform: str | None = None
    utm_campaign: str | None = None
    utm_source: str | None = None
    utm_medium: str | None = None
    utm_content: str | None = None
    event: str = "conversion"
    value: float | None = None
    currency: str | None = None
    provider: str | None = None  # polar|stripe|dodo|espo|manual
    provider_ref: str | None = None  # checkout/order id
    meta_data: dict | None = None


def _check_ingest_token(token: str | None) -> None:
    expected = (getattr(get_settings(), "FUNNEL_INGEST_TOKEN", "") or "").strip()
    if expected and token != expected:
        raise HTTPException(status_code=401, detail="bad ingest token")


@router.post("/conversion", status_code=201)
async def ingest_conversion(
    body: ConversionIn,
    db: AsyncSession = Depends(get_db),
    x_funnel_token: str | None = Header(default=None),
):
    """Record a funnel conversion — joins a checkout/CRM event back to the
    lead (+ post/campaign) so the monetization loop measures real revenue."""
    _check_ingest_token(x_funnel_token)
    email = (body.email or "").strip().lower() or None
    lead_id = body.lead_id
    if not lead_id and email:
        lead_id = await db.scalar(select(Lead.id).where(func.lower(Lead.email) == email).limit(1))
    conv_id = uuid.uuid4()
    await db.execute(
        text("""
        INSERT INTO funnel_conversions
            (id, lead_id, email, post_id, platform, utm_campaign, utm_source,
             utm_medium, utm_content, event, value, currency, provider,
             provider_ref, meta_data)
        VALUES (:id, :lead_id, :email, :post_id, :platform, :utm_campaign,
                :utm_source, :utm_medium, :utm_content, :event, :value,
                :currency, :provider, :provider_ref, :meta_data)"""),
        {
            "id": str(conv_id),
            "lead_id": str(lead_id) if lead_id else None,
            "email": email,
            "post_id": str(body.post_id) if body.post_id else None,
            "platform": body.platform,
            "utm_campaign": body.utm_campaign,
            "utm_source": body.utm_source,
            "utm_medium": body.utm_medium,
            "utm_content": body.utm_content,
            "event": body.event,
            "value": body.value,
            "currency": body.currency,
            "provider": body.provider,
            "provider_ref": body.provider_ref,
            "meta_data": __import__("json").dumps(body.meta_data) if body.meta_data else None,
        },
    )
    await db.commit()
    return {"id": str(conv_id), "lead_id": str(lead_id) if lead_id else None, "linked": lead_id is not None}


@router.get("/state")
async def funnel_state(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Live funnel state — tier distribution, conversions, revenue by campaign."""
    tiers = (
        await db.execute(
            text("""
        SELECT CASE
            WHEN interest = 'audit' OR thread_id IS NOT NULL
                 OR updated_at > now() - interval '7 days' THEN 'hot'
            WHEN interest IS NOT NULL AND email IS NOT NULL THEN 'warm'
            ELSE 'cold' END AS tier, count(*)
        FROM leads GROUP BY 1""")
        )
    ).fetchall()
    convs = (
        await db.execute(
            text("""
        SELECT coalesce(utm_campaign,'(none)') AS campaign, count(*),
               coalesce(sum(value),0)
        FROM funnel_conversions GROUP BY 1 ORDER BY 2 DESC""")
        )
    ).fetchall()
    totals = (
        await db.execute(
            text("""
        SELECT count(*), coalesce(sum(value),0) FROM funnel_conversions""")
        )
    ).one()
    return {
        "leads": {r.tier: r.count for r in tiers},
        "conversions": [{"campaign": r.campaign, "count": r.count, "value": float(r[2])} for r in convs],
        "total_conversions": totals[0],
        "total_value": float(totals[1]),
        "at": datetime.now(UTC).isoformat(),
    }


# ── Phase 4: decision approval lane ───────────────────────────────────


class DecisionActionIn(BaseModel):
    note: str | None = None


async def _user_team_id(db: AsyncSession, user: User) -> uuid.UUID:
    team_id = await db.scalar(select(TeamMember.team_id).where(TeamMember.user_id == user.id).limit(1))
    if not team_id:
        raise HTTPException(status_code=403, detail="no team membership")
    return team_id


async def _resolve(decision_id: uuid.UUID, action: str, *, actor: str, db: AsyncSession, note: str | None = None) -> dict:
    try:
        row = await resolve_decision(db, decision_id, action, actor=actor, note=note)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await db.commit()
    return decision_payload(row)


@router.get("/decisions")
async def list_decisions(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """List funnel brain decisions for the admin's team (newest first)."""
    team_id = await _user_team_id(db, user)
    stmt = select(FunnelDecision).where(FunnelDecision.team_id == team_id).order_by(FunnelDecision.created_at.desc()).limit(limit)
    if status:
        try:
            stmt = stmt.where(FunnelDecision.status == FunnelDecisionStatus(status))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"unknown status: {status}") from exc
    rows = (await db.execute(stmt)).scalars().all()
    return {"decisions": [decision_payload(r) for r in rows]}


@router.post("/decisions/{decision_id}/approve")
async def approve_decision(
    decision_id: uuid.UUID,
    body: DecisionActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """Approve a proposed decision — runs its dispatcher when one exists."""
    team_id = await _user_team_id(db, user)
    row = await db.get(FunnelDecision, decision_id)
    if row is None or row.team_id != team_id:
        raise HTTPException(status_code=404, detail="decision not found")
    return await _resolve(decision_id, "approve", actor=f"user:{user.id}", db=db, note=body.note if body else None)


@router.post("/decisions/{decision_id}/reject")
async def reject_decision(
    decision_id: uuid.UUID,
    body: DecisionActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """Reject a proposed decision — closes it with no side effects."""
    team_id = await _user_team_id(db, user)
    row = await db.get(FunnelDecision, decision_id)
    if row is None or row.team_id != team_id:
        raise HTTPException(status_code=404, detail="decision not found")
    return await _resolve(decision_id, "reject", actor=f"user:{user.id}", db=db, note=body.note if body else None)


@router.post("/decision-actions/{token}")
async def decision_action_token(token: str, db: AsyncSession = Depends(get_db)):
    """Capability endpoint for ntfy action buttons — the signed token is the auth.

    Tokens are HMAC-signed, expiring, and single-effect: once the decision
    leaves ``proposed`` any replay fails with 409.
    """
    payload = verify_decision_action_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="invalid or expired action token")
    try:
        decision_id = uuid.UUID(str(payload.get("did")))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="invalid action token") from exc
    actor = f"ntfy:{str(payload.get('nonce') or '')[:12]}"
    return await _resolve(decision_id, str(payload["act"]), actor=actor, db=db)
