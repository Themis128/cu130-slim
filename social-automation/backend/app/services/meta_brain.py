"""Meta-brain — the supervisor brain over the funnel/channel brains and lanes.

MAPE-K one level up from ``funnel_brain`` / ``central_brain``: where those
brains decide *within* their domain, the meta-brain watches the domains
themselves — is the funnel projection fresh, are the drain lanes moving,
are the watchers erroring, is the publish pipeline flowing — and acts when
a subsystem is starved or stalled rather than when a lead needs a nudge.

Design rules (hard constraints, same control philosophy as funnel_brain):

- Auto-actuation is limited to *idempotent requeues* of existing beat tasks
  and the canonical idempotent nurture sweep. Nothing irreversible, nothing
  the platform wouldn't do on its own schedule an hour later anyway.
- Everything human-shaped becomes an escalation: a ``meta_*`` decision row
  plus a Telegram #ops alert (which carries its own dedup window).
- Cooldowns are derived from the meta decision log itself — the brain reads
  its own ``meta_*`` rows before proposing, so it never spams the same
  escalation or requeue inside its cooldown window.
- Every sweep journals a compact summary to company_brain so later sweeps
  (and humans, and other agents) can recall what the meta-brain saw.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.models.content import Post
from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus, FunnelPerson
from app.models.ops_watcher import OpsWatcher, WatcherExecutor
from app.models.queue import PublishQueue
from app.models.social_account import SocialAccount
from app.models.user import AuditLog

logger = logging.getLogger(__name__)

# --- thresholds (minutes unless noted) ---
PROJECTION_WARN_MIN = 90.0
PROJECTION_STARVED_MIN = 150.0
REQUEUE_COOLDOWN_H = 3.0
ESCALATE_COOLDOWN_H = 12.0
LANE_MASS_THRESHOLD = 100
PUBLISH_STUCK_H = 6.0
WATCHER_FAIL_THRESHOLD = 3
NURTURE_BACKLOG_THRESHOLD = 30
MAX_AUTO_REQUEUES_PER_SWEEP = 2


def _now() -> datetime:
    return datetime.now(UTC)


def _hours_old(ts: datetime | None) -> float | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return max(0.0, (_now() - ts).total_seconds() / 3600)


@dataclass
class DomainState:
    """One supervised domain's health verdict."""

    domain: str
    status: str  # ok | degraded | starved | stalled | error
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class MetaSnapshot:
    """Raw sensed state across every supervised domain."""

    projection_age_min: float | None
    persons_total: int
    lead_new: int
    lead_new_no_email: int
    nurture_backlog: int
    invites_7d: int
    decisions_today: int
    watchers_failing: list[str]
    publish_pending: int
    publish_oldest_age_h: float | None
    accounts_unhealthy: int
    recent_meta: dict[str, datetime]  # kind -> latest created_at


@dataclass
class MetaDecision:
    kind: str
    instruction: str
    reason: str
    priority: int = 50
    auto: bool = False  # True = safe idempotent actuation; False = escalate


# ---------------------------------------------------------------------------
# SENSE — read-only queries across the domains
# ---------------------------------------------------------------------------


async def collect(db: Any, team_id: Any) -> MetaSnapshot:
    """SENSE — gather cross-domain health signals. Read-only."""
    persons = (
        await db.execute(
            select(
                func.count(FunnelPerson.id),
                func.max(FunnelPerson.updated_at),
                func.count(FunnelPerson.id).filter(FunnelPerson.stage == "lead_new"),
                func.count(FunnelPerson.id).filter(
                    FunnelPerson.stage == "lead_new",
                    (FunnelPerson.email.is_(None)) | (FunnelPerson.email == ""),
                ),
                func.count(FunnelPerson.id).filter(
                    FunnelPerson.stage == "lead_new",
                    FunnelPerson.email.is_not(None),
                    FunnelPerson.email != "",
                    FunnelPerson.nurture_done.is_(False),
                ),
                func.count(FunnelPerson.id).filter(FunnelPerson.meta_data["linkedin_invite_at"].isnot(None)),
            ).where(FunnelPerson.team_id == team_id, FunnelPerson.is_test.is_(False), FunnelPerson.is_owner.is_(False))
        )
    ).one()
    total, max_updated, lead_new, lead_new_no_email, nurture_backlog, _stamped = persons

    projection_age_min: float | None = None
    if max_updated is not None:
        if max_updated.tzinfo is None:
            max_updated = max_updated.replace(tzinfo=UTC)
        projection_age_min = max(0.0, (_now() - max_updated).total_seconds() / 60)

    # LinkedIn invite lane activity in the trailing 7d — same ISO-string trick
    # the funnel brain uses: stamps share one lexical format, so a string
    # compare against the window cutoff is exact.
    cutoff7 = (_now() - timedelta(days=7)).strftime("%Y-%m-%d")
    invite_rows = (
        await db.execute(
            select(func.count(FunnelPerson.id)).where(
                FunnelPerson.team_id == team_id,
                FunnelPerson.meta_data["linkedin_invite_at"].as_string() > cutoff7,
            )
        )
    ).scalar() or 0

    today = _now().date()
    decisions_today = (
        await db.execute(
            select(func.count(FunnelDecision.id)).where(
                FunnelDecision.team_id == team_id,
                FunnelDecision.sweep_day == today,
                ~FunnelDecision.kind.like("meta\\_%"),
            )
        )
    ).scalar() or 0

    watcher_rows = (
        (
            await db.execute(
                select(OpsWatcher.name).where(
                    OpsWatcher.enabled.is_(True),
                    OpsWatcher.executor == WatcherExecutor.CELERY,
                    OpsWatcher.consecutive_failures >= WATCHER_FAIL_THRESHOLD,
                )
            )
        )
        .scalars()
        .all()
    )

    pub = (
        await db.execute(
            select(func.count(PublishQueue.id), func.min(PublishQueue.scheduled_at))
            .join(PublishQueue.post)
            .where(
                Post.team_id == team_id,
                PublishQueue.status == "pending",
            )
        )
    ).one()
    publish_pending, publish_oldest = pub
    oldest_age_h = _hours_old(publish_oldest) if publish_pending else None

    accounts_unhealthy = (
        await db.execute(
            select(func.count(SocialAccount.id)).where(
                SocialAccount.team_id == team_id,
                SocialAccount.status.in_(("expired", "revoked", "error")),
            )
        )
    ).scalar() or 0

    # The brain reads its own decision log — kind → latest creation — so
    # cooldowns survive restarts and never depend on in-process state.
    meta_rows = (
        await db.execute(
            select(FunnelDecision.kind, func.max(FunnelDecision.created_at))
            .where(
                FunnelDecision.team_id == team_id,
                FunnelDecision.kind.like("meta\\_%"),
                FunnelDecision.created_at > _now() - timedelta(hours=max(REQUEUE_COOLDOWN_H, ESCALATE_COOLDOWN_H)),
            )
            .group_by(FunnelDecision.kind)
        )
    ).all()
    recent_meta = {kind: ts for kind, ts in meta_rows}

    return MetaSnapshot(
        projection_age_min=projection_age_min,
        persons_total=int(total or 0),
        lead_new=int(lead_new or 0),
        lead_new_no_email=int(lead_new_no_email or 0),
        nurture_backlog=int(nurture_backlog or 0),
        invites_7d=int(invite_rows or 0),
        decisions_today=int(decisions_today or 0),
        watchers_failing=sorted(watcher_rows),
        publish_pending=int(publish_pending or 0),
        publish_oldest_age_h=oldest_age_h,
        accounts_unhealthy=int(accounts_unhealthy or 0),
        recent_meta=recent_meta,
    )


# ---------------------------------------------------------------------------
# ANALYZE — pure classification
# ---------------------------------------------------------------------------


def analyze(snap: MetaSnapshot) -> list[DomainState]:
    """ANALYZE — classify each domain. Pure function, no IO."""
    domains: list[DomainState] = []

    if snap.projection_age_min is None:
        domains.append(DomainState("funnel_projection", "starved", "no projection rows at all"))
    elif snap.projection_age_min > PROJECTION_STARVED_MIN:
        domains.append(
            DomainState(
                "funnel_projection",
                "starved",
                f"projection {snap.projection_age_min:.0f}min stale — funnel-sync starving",
                {"age_min": round(snap.projection_age_min, 1)},
            )
        )
    elif snap.projection_age_min > PROJECTION_WARN_MIN:
        domains.append(
            DomainState(
                "funnel_projection",
                "degraded",
                f"projection {snap.projection_age_min:.0f}min old — sync lagging",
                {"age_min": round(snap.projection_age_min, 1)},
            )
        )
    else:
        domains.append(DomainState("funnel_projection", "ok", "projection fresh", {"age_min": round(snap.projection_age_min, 1)}))

    if snap.lead_new > LANE_MASS_THRESHOLD and snap.invites_7d == 0:
        domains.append(
            DomainState(
                "linkedin_lane",
                "stalled",
                f"{snap.lead_new} leads in lead_new but zero invite stamps in 7d",
                {"lead_new": snap.lead_new, "invites_7d": snap.invites_7d},
            )
        )
    else:
        domains.append(DomainState("linkedin_lane", "ok", "invite lane moving or mass small", {"invites_7d": snap.invites_7d}))

    if snap.watchers_failing:
        domains.append(
            DomainState(
                "watchers",
                "error",
                f"{len(snap.watchers_failing)} celery watchers failing: {', '.join(snap.watchers_failing[:5])}",
                {"failing": snap.watchers_failing},
            )
        )
    else:
        domains.append(DomainState("watchers", "ok", "no failing celery watchers"))

    if snap.publish_pending and (snap.publish_oldest_age_h or 0) > PUBLISH_STUCK_H:
        domains.append(
            DomainState(
                "publish_pipeline",
                "stalled",
                f"{snap.publish_pending} pending, oldest {snap.publish_oldest_age_h:.1f}h — queue not draining",
                {"pending": snap.publish_pending, "oldest_age_h": round(snap.publish_oldest_age_h or 0, 2)},
            )
        )
    else:
        domains.append(DomainState("publish_pipeline", "ok", "queue draining", {"pending": snap.publish_pending}))

    if snap.accounts_unhealthy:
        domains.append(
            DomainState(
                "accounts",
                "degraded",
                f"{snap.accounts_unhealthy} accounts expired/revoked/error",
                {"unhealthy": snap.accounts_unhealthy},
            )
        )
    else:
        domains.append(DomainState("accounts", "ok", "accounts healthy"))

    return domains


# ---------------------------------------------------------------------------
# PLAN — pure decision rules over the classified domains
# ---------------------------------------------------------------------------


def _cooling(snap: MetaSnapshot, kind: str, hours: float) -> bool:
    """True if a meta decision of this kind fired inside the cooldown window."""
    ts = snap.recent_meta.get(kind)
    if ts is None:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (_now() - ts).total_seconds() < hours * 3600


def decide(snap: MetaSnapshot, domains: list[DomainState]) -> list[MetaDecision]:
    """PLAN — deterministic meta decisions. Pure function, no IO."""
    out: list[MetaDecision] = []
    by_domain = {d.domain: d for d in domains}

    proj = by_domain.get("funnel_projection")
    if proj and proj.status == "starved":
        if not _cooling(snap, "meta_requeue_sync", REQUEUE_COOLDOWN_H):
            out.append(
                MetaDecision(
                    kind="meta_requeue_sync",
                    instruction="Requeue funnel-sync + funnel-score beat tasks out-of-schedule (idempotent).",
                    reason=proj.reason,
                    priority=90,
                    auto=True,
                )
            )
        elif not _cooling(snap, "meta_starvation", ESCALATE_COOLDOWN_H):
            out.append(
                MetaDecision(
                    kind="meta_starvation",
                    instruction=(
                        "Funnel projection still starved after an automatic requeue — this is infrastructure, "
                        "not funnel logic. Check docker engine/WSL stability waves, worker liveness, and "
                        "Postgres reachability before touching funnel code."
                    ),
                    reason=proj.reason + "; requeue already attempted inside cooldown",
                    priority=95,
                    auto=False,
                )
            )

    lane = by_domain.get("linkedin_lane")
    if lane and lane.status == "stalled" and not _cooling(snap, "meta_lane_stalled", ESCALATE_COOLDOWN_H):
        out.append(
            MetaDecision(
                kind="meta_lane_stalled",
                instruction=(
                    "LinkedIn invite lane stalled while the lead mass waits. Check the rotating-hour beat "
                    "delivery, sidecar session health, and the daily platform budget — do not raise the pace."
                ),
                reason=lane.reason,
                priority=70,
                auto=False,
            )
        )

    watchers = by_domain.get("watchers")
    if watchers and watchers.status == "error" and not _cooling(snap, "meta_watcher_fail", ESCALATE_COOLDOWN_H):
        names = ", ".join(snap.watchers_failing[:5])
        out.append(
            MetaDecision(
                kind="meta_watcher_fail",
                instruction=(
                    f"Celery watchers with consecutive failures >= {WATCHER_FAIL_THRESHOLD}: {names}. "
                    "Inspect last_output_tail in ops_watchers and the worker logs before restarting anything."
                ),
                reason=watchers.reason,
                priority=75,
                auto=False,
            )
        )

    pub = by_domain.get("publish_pipeline")
    if pub and pub.status == "stalled" and not _cooling(snap, "meta_publish_stuck", ESCALATE_COOLDOWN_H):
        out.append(
            MetaDecision(
                kind="meta_publish_stuck",
                instruction=(
                    "Publish queue has been sitting un-drained for hours. Check process-publish-queue "
                    "delivery, per-platform error signatures, and maintenance windows."
                ),
                reason=pub.reason,
                priority=80,
                auto=False,
            )
        )

    return out


# ---------------------------------------------------------------------------
# EXECUTE — bounded actuation
# ---------------------------------------------------------------------------


async def _execute_requeue_sync() -> dict[str, Any]:
    """Requeue the idempotent funnel monitor tasks out-of-schedule."""
    from app.worker.celery_app import celery_app

    queued: list[str] = []
    for task_name in (
        "app.worker.tasks.funnel_sync.run_funnel_sync",
        "app.worker.tasks.funnel_score.run_funnel_score",
    ):
        try:
            celery_app.send_task(task_name)
            queued.append(task_name.rsplit(".", 1)[-1])
        except Exception as exc:  # noqa: BLE001 — broker down is itself a signal
            logger.warning("meta_brain requeue failed for %s: %s", task_name, str(exc)[:160])
            return {"mode": "dispatch", "queued": queued, "error": str(exc)[:160]}
    return {"mode": "dispatch", "queued": queued}


async def _execute_escalation(decision: MetaDecision, domains: list[DomainState]) -> dict[str, Any]:
    """Escalate to the ops channel — Telegram dedups repeats by itself."""
    from app.services.slack_notifications import send_telegram_alert

    degraded = "; ".join(f"{d.domain}={d.status}" for d in domains if d.status != "ok") or "all domains ok"
    text = f"[meta-brain] {decision.kind}: {decision.instruction}\nstate: {degraded}"
    sent = await send_telegram_alert("ops", text[:900])
    return {"mode": "escalated", "telegram_sent": bool(sent)}


# ---------------------------------------------------------------------------
# Orchestration — one team's sweep
# ---------------------------------------------------------------------------


def worst_status(domains: list[DomainState]) -> str:
    """Ranked worst domain state for compact reporting."""
    for rank in ("starved", "stalled", "error", "degraded"):
        if any(d.status == rank for d in domains):
            return rank
    return "ok"


def _summary_text(snap: MetaSnapshot, domains: list[DomainState], decisions: list[MetaDecision]) -> str:
    lines = [f"meta-brain sweep {_now().strftime('%Y-%m-%d %H:%M')}Z"]
    for d in domains:
        lines.append(f"- {d.domain}: {d.status} — {d.reason}")
    if decisions:
        for dec in decisions:
            lines.append(f"decision {dec.kind} (auto={dec.auto}): {dec.instruction[:120]}")
    else:
        lines.append("no meta decisions — system within tolerance")
    lines.append(
        f"mass: {snap.lead_new} lead_new ({snap.lead_new_no_email} no-email), "
        f"nurture backlog {snap.nurture_backlog}, invites7d {snap.invites_7d}, "
        f"publish pending {snap.publish_pending}, accounts unhealthy {snap.accounts_unhealthy}"
    )
    return "\n".join(lines)


async def run_for_team(db: Any, team: Any) -> dict[str, Any]:
    """One MAPE-K sweep for a team: sense → analyze → plan → execute → journal."""
    snap = await collect(db, team.id)
    domains = analyze(snap)
    decisions = decide(snap, domains)

    results: list[dict[str, Any]] = []
    auto_budget = MAX_AUTO_REQUEUES_PER_SWEEP
    today = _now().date()

    for seq, decision in enumerate(decisions, start=1):
        row = FunnelDecision(
            team_id=team.id,
            sweep_day=today,
            seq=seq,
            kind=decision.kind,
            target_ref=None,
            target_count=0,
            instruction=decision.instruction,
            priority=decision.priority,
            reason=decision.reason,
            reversible=True,
            requires_approval=False,
            est_sends=0,
        )
        if decision.auto and auto_budget > 0:
            auto_budget -= 1
            outcome = await _execute_requeue_sync()
            row.status = FunnelDecisionStatus.done if not outcome.get("error") else FunnelDecisionStatus.failed
            row.outcome = outcome
        elif decision.auto:
            row.status = FunnelDecisionStatus.proposed
            row.outcome = {"mode": "skipped", "note": "auto actuation budget exhausted for this sweep"}
        else:
            outcome = await _execute_escalation(decision, domains)
            row.status = FunnelDecisionStatus.done
            row.outcome = outcome
        row.resolved_at = _now() if row.status == FunnelDecisionStatus.done else None
        db.add(row)
        results.append({"kind": decision.kind, "status": getattr(row.status, "value", str(row.status)), "auto": decision.auto})

    worst = worst_status(domains)
    domain_map = {d.domain: d.status for d in domains}

    # Workforce-observable artifact: even a quiet sweep must prove it ran.
    # The company_brain journal is memory/recall; this row is the liveness
    # evidence scripts/workforce_audit.py can query without depending on
    # external Chroma/Nextcloud availability.
    db.add(
        AuditLog(
            team_id=team.id,
            action="meta-brain-sweep",
            resource_type="sweep",
            detail=(
                f"worst={worst} decisions={len(results)} "
                f"lead_new={snap.lead_new} publish_pending={snap.publish_pending} "
                f"accounts_unhealthy={snap.accounts_unhealthy}"
            ),
            meta={
                "worst": worst,
                "domains": domain_map,
                "decisions": results,
                "metrics": {
                    "projection_age_min": round(snap.projection_age_min, 1) if snap.projection_age_min is not None else None,
                    "persons_total": snap.persons_total,
                    "lead_new": snap.lead_new,
                    "lead_new_no_email": snap.lead_new_no_email,
                    "nurture_backlog": snap.nurture_backlog,
                    "invites_7d": snap.invites_7d,
                    "decisions_today": snap.decisions_today,
                    "watchers_failing": snap.watchers_failing,
                    "publish_pending": snap.publish_pending,
                    "publish_oldest_age_h": round(snap.publish_oldest_age_h, 2) if snap.publish_oldest_age_h is not None else None,
                    "accounts_unhealthy": snap.accounts_unhealthy,
                },
            },
        )
    )
    await db.flush()

    summary = _summary_text(snap, domains, decisions)
    try:
        from app.services.company_brain import remember

        await remember(
            team.id,
            f"meta-brain-sweep-{today.isoformat()}",
            summary,
            {"source": "meta_brain", "sweep_day": today.isoformat()},
        )
    except Exception as exc:  # noqa: BLE001 — journaling must never break a sweep
        logger.warning("meta_brain journal failed: %s", str(exc)[:120])

    return {
        "team_id": str(team.id),
        "worst": worst,
        "domains": domain_map,
        "decisions": results,
    }
