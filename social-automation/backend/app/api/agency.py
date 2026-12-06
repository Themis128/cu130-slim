"""Autonomous-agency API — audits, proposals, 14-day projects.

Operator-only surface (``require_admin``): list/run site audits, review and
approve proposals (the human gate before any client email), and kick off
the 14-day project loop. Slack approve/reject buttons proxy here via the
cloudless.gr ``/api/slack/interactions`` bridge.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_admin
from app.db.session import get_db
from app.models.agency import (
    AgencyAudit,
    AgencyAuditStatus,
    AgencyProject,
    AgencyProjectStatus,
    AgencyProposal,
    AgencyProposalStatus,
)
from app.models.user import TeamMember, User
from app.services.agency_catalog import DELIVERY_DAYS, SERVICES, price_range
from app.services.agency_pipeline import (
    ACTION_LINK_TTL_DAYS,
    BRAND_LOGO_URL,
    BRAND_NAME,
    BRAND_TAGLINE,
    project_milestones,
    proposal_action_link_alive,
    proposal_action_token,
    refresh_approvals_index,
    send_proposal,
    sync_proposal_intravox,
)
from app.services.site_audit import run_site_audit
from app.services.url_safety import UnsafeUrlError

router = APIRouter()


async def _team_id(db: AsyncSession, user: User) -> uuid.UUID:
    result = await db.execute(select(TeamMember.team_id).where(TeamMember.user_id == user.id).limit(1))
    team_id = result.scalars().first()
    if not team_id:
        raise HTTPException(status_code=404, detail="Team not found")
    return team_id


async def _team_audit(db: AsyncSession, team_id: uuid.UUID, audit_id: uuid.UUID) -> AgencyAudit:
    row = (await db.execute(select(AgencyAudit).where(AgencyAudit.id == audit_id, AgencyAudit.team_id == team_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Audit not found")
    return row


async def _team_proposal(db: AsyncSession, team_id: uuid.UUID, proposal_id: uuid.UUID, *, for_update: bool = False) -> AgencyProposal:
    q = select(AgencyProposal).where(AgencyProposal.id == proposal_id, AgencyProposal.team_id == team_id)
    row = (await db.execute(q.with_for_update() if for_update else q)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return row


async def _team_project(db: AsyncSession, team_id: uuid.UUID, project_id: uuid.UUID) -> AgencyProject:
    row = (await db.execute(select(AgencyProject).where(AgencyProject.id == project_id, AgencyProject.team_id == team_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return row


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AuditOut(BaseModel):
    id: uuid.UUID
    url: str
    status: AgencyAuditStatus
    score: int | None
    findings: list
    recommended_services: list
    action_plan: str | None
    error: str | None
    lead_id: uuid.UUID | None
    espo_lead_id: str | None
    created_at: datetime
    completed_at: datetime | None

    model_config = ConfigDict(from_attributes=True)


class AuditRunRequest(BaseModel):
    url: str
    lead_id: uuid.UUID | None = None
    espo_lead_id: str | None = Field(None, max_length=40)


class ProposalOut(BaseModel):
    id: uuid.UUID
    audit_id: uuid.UUID | None
    lead_id: uuid.UUID | None
    espo_lead_id: str | None
    recipient_email: str | None
    recipient_name: str | None
    services: list
    price_low_eur: int | None
    price_high_eur: int | None
    subject: str
    status: AgencyProposalStatus
    sent_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ProposalDetailOut(ProposalOut):
    body_md: str


class ProjectOut(BaseModel):
    id: uuid.UUID
    proposal_id: uuid.UUID | None
    name: str
    client_email: str | None
    kickoff_at: datetime
    due_at: datetime
    status: AgencyProjectStatus
    milestones: list
    last_client_update_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ProjectDetailOut(ProjectOut):
    handoff_md: str | None
    meta_data: dict


class ProjectCreateRequest(BaseModel):
    proposal_id: uuid.UUID | None = None
    name: str = Field(..., min_length=1, max_length=300)
    client_email: str | None = None
    kickoff_at: datetime | None = None


# ---------------------------------------------------------------------------
# Audits (the Architect)
# ---------------------------------------------------------------------------


@router.get("/audits", response_model=list[AuditOut])
async def list_audits(
    status: AgencyAuditStatus | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    team_id = await _team_id(db, current_user)
    q = select(AgencyAudit).where(AgencyAudit.team_id == team_id)
    if status:
        q = q.where(AgencyAudit.status == status)
    rows = (await db.execute(q.order_by(desc(AgencyAudit.created_at)).limit(limit))).scalars().all()
    return rows


@router.get("/audits/{audit_id}", response_model=AuditOut)
async def get_audit(
    audit_id: uuid.UUID,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _team_audit(db, await _team_id(db, current_user), audit_id)


@router.post("/audits", response_model=AuditOut, status_code=201)
async def run_audit_now(
    body: AuditRunRequest,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Manual Architect run — audit a URL synchronously and store the result."""
    team_id = await _team_id(db, current_user)
    audit = AgencyAudit(
        team_id=team_id,
        lead_id=body.lead_id,
        espo_lead_id=body.espo_lead_id,
        url=body.url,
        status=AgencyAuditStatus.running,
    )
    db.add(audit)
    await db.flush()
    try:
        result = await run_site_audit(body.url)
    except UnsafeUrlError as exc:
        audit.status = AgencyAuditStatus.failed
        audit.error = f"unsafe_url: {exc}"
        await db.commit()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        audit.status = AgencyAuditStatus.failed
        audit.error = str(exc)[:1000]
        await db.commit()
        raise HTTPException(status_code=502, detail=f"audit failed: {exc}") from exc

    audit.status = AgencyAuditStatus.completed
    audit.score = result["score"]
    audit.findings = result["findings"]
    audit.recommended_services = result["recommended_services"]
    audit.action_plan = result["action_plan"]
    audit.completed_at = datetime.now(UTC)
    audit.meta_data = {
        "ttfb_ms": result["ttfb_ms"],
        "http_status": result["http_status"],
        "tech": result["tech"],
        "analytics": result["analytics"],
        "manual": True,
    }
    await db.commit()
    await db.refresh(audit)
    return audit


# ---------------------------------------------------------------------------
# Proposals (human-gated send)
# ---------------------------------------------------------------------------


@router.get("/proposals", response_model=list[ProposalOut])
async def list_proposals(
    status: AgencyProposalStatus | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    team_id = await _team_id(db, current_user)
    q = select(AgencyProposal).where(AgencyProposal.team_id == team_id)
    if status:
        q = q.where(AgencyProposal.status == status)
    rows = (await db.execute(q.order_by(desc(AgencyProposal.created_at)).limit(limit))).scalars().all()
    return rows


@router.get("/proposals/{proposal_id}", response_model=ProposalDetailOut)
async def get_proposal(
    proposal_id: uuid.UUID,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _team_proposal(db, await _team_id(db, current_user), proposal_id)


@router.post("/proposals/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: uuid.UUID,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Approve = send. This is the only path that emails a proposal."""
    team_id = await _team_id(db, current_user)
    proposal = await _team_proposal(db, team_id, proposal_id, for_update=True)
    result = await send_proposal(db, proposal, approver=str(current_user.email))
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "cannot send"))
    return result


@router.post("/proposals/{proposal_id}/reject", response_model=ProposalOut)
async def reject_proposal(
    proposal_id: uuid.UUID,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    team_id = await _team_id(db, current_user)
    proposal = await _team_proposal(db, team_id, proposal_id, for_update=True)
    if proposal.status != AgencyProposalStatus.draft:
        raise HTTPException(status_code=409, detail=f"proposal is {proposal.status}, not draft")
    proposal.status = AgencyProposalStatus.rejected
    md = dict(proposal.meta_data or {})
    md["rejected_by"] = str(current_user.email)
    proposal.meta_data = md
    try:
        await sync_proposal_intravox(proposal, note="Rejected from admin")
    except Exception:  # noqa: BLE001 — IntraVox is advisory
        pass
    await db.commit()
    try:
        await refresh_approvals_index(db)
    except Exception:  # noqa: BLE001
        pass
    return proposal


# ---------------------------------------------------------------------------
# Token-gated approval links — the IntraVox / email surface. The GET renders a
# confirm page only; the POST executes, so link previews can't send mail.
# ---------------------------------------------------------------------------


def _verify_action_token(proposal_id: uuid.UUID, token: str) -> None:
    import hmac

    if not hmac.compare_digest(proposal_action_token(proposal_id), str(token or "")):
        raise HTTPException(status_code=403, detail="invalid action token")


def _esc(text: str) -> str:
    import html as _html

    return _html.escape(text or "", quote=True)


def _action_shell(title: str, inner: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:40px auto;padding:0 16px;color:#0f172a;line-height:1.6;background:#f4f6f8}"
        ".card{border:1px solid #e2e8f0;border-radius:12px;padding:24px;background:#fff;box-shadow:0 1px 3px rgba(11,18,32,.08)}"
        ".brand{display:flex;align-items:center;gap:10px;padding-bottom:14px;margin-bottom:20px;border-bottom:2px solid #22d3e6}"
        ".brand img{height:30px;display:block}"
        ".brand b{color:#0b1220;font-size:17px;letter-spacing:.2px}"
        ".brand span{color:#64748b;font-size:12px}"
        "pre{white-space:pre-wrap;background:#f8fafc;border-radius:8px;padding:12px;font-size:13px}"
        "button{padding:10px 22px;border:0;border-radius:8px;font-size:15px;cursor:pointer;margin-right:8px}"
        ".ok{background:#059669;color:#fff}.no{background:#dc2626;color:#fff}"
        ".muted{color:#64748b;font-size:13px}</style></head><body>"
        "<div class='card'>"
        f"<div class='brand'><img src='{BRAND_LOGO_URL}' alt='Cloudless'>"
        f"<div><b>{_esc(BRAND_NAME)}</b><br><span>{_esc(BRAND_TAGLINE)}</span></div></div>"
        f"{inner}"
        f"<p class='muted' style='margin-top:24px;padding-top:14px;border-top:1px solid #e2e8f0'>{_esc(BRAND_NAME)} — {_esc(BRAND_TAGLINE)}</p>"
        "</div></body></html>"
    )


@router.get("/proposals/{proposal_id}/action", include_in_schema=False)
async def proposal_action_page(
    proposal_id: uuid.UUID,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """Confirm page for token-gated approve/reject (linked from IntraVox)."""
    _verify_action_token(proposal_id, token)
    proposal = await db.get(AgencyProposal, proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    status = proposal.status.value if hasattr(proposal.status, "value") else str(proposal.status)
    if status not in ("draft", "approved"):
        return HTMLResponse(
            _action_shell(
                "Proposal",
                f"<h2>Proposal already { _esc(status) }</h2><p class='muted'>No action needed — it was already decided.</p>",
            )
        )
    if not proposal_action_link_alive(proposal):
        return HTMLResponse(
            _action_shell(
                "Proposal",
                "<h2>Link expired</h2><p class='muted'>This approval link is older than "
                f"{ACTION_LINK_TTL_DAYS} days. Decide from the admin console or request a fresh IntraVox page.</p>",
            )
        )
    price = f"€{proposal.price_low_eur}–€{proposal.price_high_eur}" if proposal.price_low_eur and proposal.price_high_eur else "custom scope"
    preview = (proposal.body_md or "")[:1800]
    inner = (
        f"<h2>Proposal: {_esc(proposal.recipient_name or proposal.recipient_email or 'lead')}</h2>"
        f"<p class='muted'>{_esc(proposal.recipient_email or '')} · {_esc(price)} · status: {_esc(status)}</p>"
        f"<p><b>Subject:</b> {_esc(proposal.subject)}</p>"
        f"<pre>{_esc(preview)}{'…' if len(proposal.body_md or '') > 1800 else ''}</pre>"
        "<form method='post' action=''>"
        f"<input type='hidden' name='token' value='{_esc(token)}'>"
        "<button class='ok' name='decision' value='approve'>Approve &amp; send</button>"
        "<button class='no' name='decision' value='reject'>Reject</button>"
        "</form>"
        "<p class='muted'>Approve emails the proposal to the lead. Reject archives the draft.</p>"
    )
    return HTMLResponse(_action_shell("Review proposal", inner))


@router.post("/proposals/{proposal_id}/action", include_in_schema=False)
async def proposal_action_decide(
    proposal_id: uuid.UUID,
    decision: str = Form(""),
    token: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """Execute the token-gated decision. Approve = send (same as admin path)."""
    _verify_action_token(proposal_id, token)
    # Lock the row so a racing decide (admin route or a second link click)
    # serializes instead of double-sending / conflicting decisions.
    proposal = (await db.execute(select(AgencyProposal).where(AgencyProposal.id == proposal_id).with_for_update())).scalar_one_or_none()
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    pstatus = proposal.status.value if hasattr(proposal.status, "value") else str(proposal.status)
    if pstatus in ("draft", "approved") and not proposal_action_link_alive(proposal):
        raise HTTPException(status_code=410, detail="action link expired")
    if decision == "approve":
        result = await send_proposal(db, proposal, approver="intravox-link")
        if not result.get("ok"):
            return HTMLResponse(
                _action_shell(
                    "Proposal",
                    f"<h2>Could not send</h2><p>{_esc(str(result.get('error', 'unknown error')))}</p>",
                )
            )
        inner = f"<h2>Sent ✅</h2><p>The proposal to <b>{_esc(proposal.recipient_email or '')}</b> " "was emailed. The 14-day clock starts on payment.</p>"
    elif decision == "reject":
        status = proposal.status.value if hasattr(proposal.status, "value") else str(proposal.status)
        if status != "draft":
            return HTMLResponse(
                _action_shell(
                    "Proposal",
                    f"<h2>Cannot reject</h2><p>Proposal is { _esc(status) }, not draft.</p>",
                )
            )
        proposal.status = AgencyProposalStatus.rejected
        md = dict(proposal.meta_data or {})
        md["rejected_by"] = "intravox-link"
        proposal.meta_data = md
        try:
            await sync_proposal_intravox(proposal, note="Rejected via approval link")
        except Exception:  # noqa: BLE001 — IntraVox is advisory
            pass
        await db.commit()
        try:
            await refresh_approvals_index(db)
        except Exception:  # noqa: BLE001
            pass
        inner = "<h2>Rejected</h2><p>The draft was archived. Nothing was sent.</p>"
    else:
        raise HTTPException(status_code=400, detail="decision must be approve or reject")
    return HTMLResponse(_action_shell("Proposal decision", inner))


# ---------------------------------------------------------------------------
# Projects (the PM agent's objects)
# ---------------------------------------------------------------------------


@router.get("/projects", response_model=list[ProjectOut])
async def list_projects(
    status: AgencyProjectStatus | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    team_id = await _team_id(db, current_user)
    q = select(AgencyProject).where(AgencyProject.team_id == team_id)
    if status:
        q = q.where(AgencyProject.status == status)
    rows = (await db.execute(q.order_by(desc(AgencyProject.created_at)).limit(limit))).scalars().all()
    return rows


@router.get("/projects/{project_id}", response_model=ProjectDetailOut)
async def get_project(
    project_id: uuid.UUID,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _team_project(db, await _team_id(db, current_user), project_id)


@router.post("/projects", response_model=ProjectOut, status_code=201)
async def create_project(
    body: ProjectCreateRequest,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Kick off the 14-day pipeline for a won engagement."""
    team_id = await _team_id(db, current_user)
    kickoff = body.kickoff_at or datetime.now(UTC)
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=UTC)

    lead_id = None
    espo_lead_id = None
    client_email = body.client_email
    if body.proposal_id:
        proposal = await _team_proposal(db, team_id, body.proposal_id)
        lead_id = proposal.lead_id
        espo_lead_id = proposal.espo_lead_id
        client_email = client_email or proposal.recipient_email

    project = AgencyProject(
        team_id=team_id,
        proposal_id=body.proposal_id,
        lead_id=lead_id,
        espo_lead_id=espo_lead_id,
        name=body.name,
        client_email=client_email,
        kickoff_at=kickoff,
        due_at=kickoff + timedelta(days=DELIVERY_DAYS - 1),
        milestones=project_milestones(),
        meta_data={
            "services": [s for s in SERVICES],
            "source": "api",
        },
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


@router.get("/catalog")
async def service_catalog(
    current_user: User = Depends(require_admin),
):
    """The fixed-scope service catalog + pricing the agents quote."""
    return {
        "services": [
            {"slug": s.slug, "name": s.name, "price_low_eur": s.price_low_eur, "price_high_eur": s.price_high_eur, "summary": s.summary}
            for s in SERVICES.values()
        ],
        "delivery_days": DELIVERY_DAYS,
        "bundle_example_price_range": price_range(list(SERVICES)),
    }


# ── Operational control board — 6-20 client metrics ───────────────────────


@router.get("/metrics")
async def agency_metrics(
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The 6-20 client operational control board metrics.

    TCD — token cost per delivery (ai_usage_logs, this month)
    TSR — task success rate (post_targets published vs failed, 30d)
    HIPC — human interventions per client-week (human_gate events)
    PPL — parallel processing load (active Celery tasks)
    ALV — audit lead vector (avg lead→audit minutes)
    """
    team_id = await _team_id(db, user)
    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    thirty_d = now - timedelta(days=30)

    from sqlalchemy import func

    from app.models.ai_usage import AIUsageLog
    from app.models.content import PostTarget
    from app.models.lead import Lead

    # TCD — total token cost this month across agency ops
    tcd = (
        await db.execute(
            select(func.coalesce(func.sum(AIUsageLog.estimated_cost), 0.0)).where(
                AIUsageLog.team_id == team_id,
                AIUsageLog.created_at >= month_start,
            )
        )
    ).scalar_one()

    # TSR — publish target success rate over 30d
    pub = (await db.execute(select(func.count()).select_from(select(PostTarget.status).where(PostTarget.updated_at >= thirty_d).subquery()))).scalar_one() or 1
    failed = (
        await db.execute(select(func.count()).select_from(PostTarget).where(PostTarget.updated_at >= thirty_d, PostTarget.status == "failed"))
    ).scalar_one()
    tsr = round(100.0 * (pub - failed) / max(pub, 1), 1)

    # PPL — active Celery task threads (via inspect; fails open to 0)
    ppl = 0
    try:
        from app.worker.celery_app import celery_app

        active = celery_app.control.inspect().active() or {}
        ppl = sum(len(v) for v in active.values())
    except Exception:
        ppl = 0

    # ALV — avg minutes from lead creation to first audit this month
    alv = (
        await db.execute(
            select(func.avg(func.extract("epoch", AgencyAudit.created_at - Lead.created_at) / 60))
            .select_from(AgencyAudit)
            .join(Lead, Lead.id == AgencyAudit.lead_id)
            .where(AgencyAudit.team_id == team_id, AgencyAudit.created_at >= month_start)
        )
    ).scalar_one()

    return {
        "tcd_eur": round(float(tcd or 0), 2),
        "tsr_pct": tsr,
        "hipc_weekly": 0,  # populated once human-gate events are logged to DB
        "ppl_active": ppl,
        "alv_minutes": round(float(alv or 0), 1),
        "period": "month_to_date",
    }
