"""Meta-brain — the supervisor brain over the funnel/channel brains and lanes.

MAPE-K one level up from ``funnel_brain`` / ``central_brain``: where those
brains decide *within* their domain, the meta-brain watches the domains
themselves — is the funnel projection fresh, are the drain lanes moving,
are the watchers erroring, is the publish pipeline flowing — and acts when
a subsystem is starved or stalled rather than when a lead needs a nudge.

Design rules (hard constraints, same control philosophy as funnel_brain):

- Auto-actuation is limited to *idempotent requeues* of existing beat tasks
  (including the canonical nurture sweep) plus internal company_brain memory
  feedback. Nothing irreversible, nothing the platform wouldn't do on its own
  schedule an hour later anyway, and no direct platform mutation.
- Everything human-shaped becomes an escalation: a ``meta_*`` decision row
  plus a Telegram #ops alert (which carries its own dedup window).
- Cooldowns are derived from successfully completed rows in the meta decision
  log itself — skipped or failed attempts never suppress the next sweep, while
  completed work never spams inside its cooldown window.
- Every sweep journals a compact summary to company_brain so later sweeps
  (and humans, and other agents) can recall what the meta-brain saw.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.models.content import Post, PostStatus, PostTarget
from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus, FunnelPerson
from app.models.ops_watcher import OpsWatcher, WatcherExecutor
from app.models.queue import PublishQueue
from app.models.social_account import SocialAccount
from app.models.trends import TrendSignal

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
SUPPRESSION_WINDOW_D = 7
SUPPRESSION_WARN_TARGETS = 3
TREND_STALE_H = 30.0
TREND_HOT_WINDOW_D = 7
MAX_AUTO_REQUEUES_PER_SWEEP = 2


def classify_suppression(reason: str | None) -> str:
    """Bucket a publish-guardrail skip reason into a generation-feedback class."""
    low = (reason or "").lower()
    if "unverified-percent" in low:
        return "unverified-percent"
    if "unverified-money" in low or "unverified numeric" in low or "fabrication" in low:
        return "fabrication-claims"
    if "identical media" in low or ("media" in low and "already published" in low and "30d" in low):
        return "duplicate-media-30d"
    if "duplicate content" in low or "near-duplicate" in low:
        return "duplicate-30d"
    if "media" in low or "pdf" in low or "image" in low or "video" in low:
        return "media-semantics"
    return "other"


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
    suppressed_targets_7d: int
    suppression_classes: dict[str, int]
    trend_latest_age_h: float | None
    trend_hot_7d: int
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
            select(func.count(PublishQueue.id), func.min(PublishQueue.scheduled_at)).where(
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
                FunnelDecision.status == FunnelDecisionStatus.done,
                FunnelDecision.created_at > _now() - timedelta(hours=max(REQUEUE_COOLDOWN_H, ESCALATE_COOLDOWN_H)),
            )
            .group_by(FunnelDecision.kind)
        )
    ).all()
    recent_meta = {kind: ts for kind, ts in meta_rows}

    # Publish-guardrail feedback: suppression is currently terminal truth in
    # post_targets, but unless the brain reads the distribution the generation
    # layer repeats the same fabrication/duplicate/media mistakes.
    supp_cutoff = _now() - timedelta(days=SUPPRESSION_WINDOW_D)
    supp_rows = (
        await db.execute(
            select(PostTarget.error_message, func.count(PostTarget.post_id))
            .join(Post, Post.id == PostTarget.post_id)
            .where(
                Post.team_id == team_id,
                Post.status == PostStatus.SUPPRESSED,
                Post.updated_at >= supp_cutoff,
                PostTarget.error_message.is_not(None),
            )
            .group_by(PostTarget.error_message)
        )
    ).all()
    suppression_classes: dict[str, int] = {}
    for message, count in supp_rows:
        cls = classify_suppression(message)
        suppression_classes[cls] = suppression_classes.get(cls, 0) + int(count or 0)
    suppressed_targets_7d = sum(suppression_classes.values())

    # Trend signals are global market memory, not team-scoped. Read latest
    # capture across all time plus the hot-signal count inside the decision
    # window so "ingest is down" and "ingest runs but nothing actionable" are
    # distinct states.
    trend_cutoff = _now() - timedelta(days=TREND_HOT_WINDOW_D)
    trend_row = (
        await db.execute(
            select(
                func.max(TrendSignal.captured_at),
                func.count(TrendSignal.id).filter(
                    TrendSignal.captured_at >= trend_cutoff,
                    TrendSignal.classification.in_(("opportunity", "early_window")),
                ),
            )
        )
    ).one()
    trend_latest, trend_hot_7d = trend_row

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
        suppressed_targets_7d=suppressed_targets_7d,
        suppression_classes=suppression_classes,
        trend_latest_age_h=_hours_old(trend_latest),
        trend_hot_7d=int(trend_hot_7d or 0),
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

    if snap.suppressed_targets_7d >= SUPPRESSION_WARN_TARGETS:
        class_bits = ", ".join(f"{k}={v}" for k, v in sorted(snap.suppression_classes.items(), key=lambda kv: (-kv[1], kv[0])))
        domains.append(
            DomainState(
                "publish_suppression",
                "degraded",
                f"{snap.suppressed_targets_7d} targets suppressed in 7d ({class_bits})",
                {"suppressed_targets_7d": snap.suppressed_targets_7d, "classes": snap.suppression_classes},
            )
        )
    else:
        domains.append(
            DomainState(
                "publish_suppression",
                "ok",
                "guardrail suppression below feedback threshold",
                {"suppressed_targets_7d": snap.suppressed_targets_7d},
            )
        )

    if snap.trend_latest_age_h is None:
        domains.append(DomainState("trend_freshness", "starved", "no trend signals persisted at all"))
    elif snap.trend_latest_age_h > TREND_STALE_H:
        domains.append(
            DomainState(
                "trend_freshness",
                "starved",
                f"latest trend signal {snap.trend_latest_age_h:.1f}h old — ingest missing before central-brain",
                {"latest_age_h": round(snap.trend_latest_age_h, 2), "hot_7d": snap.trend_hot_7d},
            )
        )
    elif snap.trend_hot_7d == 0:
        domains.append(
            DomainState(
                "trend_freshness",
                "degraded",
                "zero opportunity/early_window trend signals in 7d — market adjustment layer cold",
                {"latest_age_h": round(snap.trend_latest_age_h, 2), "hot_7d": snap.trend_hot_7d},
            )
        )
    else:
        domains.append(
            DomainState(
                "trend_freshness",
                "ok",
                "trend signals fresh and carrying hot classifications",
                {"latest_age_h": round(snap.trend_latest_age_h or 0, 2), "hot_7d": snap.trend_hot_7d},
            )
        )

    if snap.nurture_backlog >= NURTURE_BACKLOG_THRESHOLD:
        domains.append(
            DomainState(
                "nurture_lane",
                "stalled",
                f"{snap.nurture_backlog} emailable lead_new contacts still await nurture",
                {"nurture_backlog": snap.nurture_backlog, "lead_new_no_email": snap.lead_new_no_email},
            )
        )
    else:
        domains.append(
            DomainState(
                "nurture_lane",
                "ok",
                "nurture backlog below threshold",
                {"nurture_backlog": snap.nurture_backlog, "lead_new_no_email": snap.lead_new_no_email},
            )
        )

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

    suppression = by_domain.get("publish_suppression")
    if suppression and suppression.status == "degraded" and not _cooling(snap, "meta_suppression_feedback", ESCALATE_COOLDOWN_H):
        out.append(
            MetaDecision(
                kind="meta_suppression_feedback",
                instruction=(
                    "Write the 7d publish-guardrail suppression signature distribution into company_brain "
                    "so central-brain/strategy generation stops repeating the same fabrication, duplicate, "
                    "and media-semantics patterns."
                ),
                reason=suppression.reason,
                priority=85,
                auto=True,
            )
        )

    trends = by_domain.get("trend_freshness")
    if trends and trends.status == "starved":
        if not _cooling(snap, "meta_requeue_trends", REQUEUE_COOLDOWN_H):
            out.append(
                MetaDecision(
                    kind="meta_requeue_trends",
                    instruction="Requeue the idempotent trend-ingest task before the next central-brain planning cycle.",
                    reason=trends.reason,
                    priority=88,
                    auto=True,
                )
            )
        elif not _cooling(snap, "meta_trend_starvation", ESCALATE_COOLDOWN_H):
            out.append(
                MetaDecision(
                    kind="meta_trend_starvation",
                    instruction=(
                        "Trend signals are still stale after an automatic requeue. Check trend-ingest beat "
                        "registration, outbound access to Google/TikTok sources, and worker delivery."
                    ),
                    reason=trends.reason + "; requeue already attempted inside cooldown",
                    priority=82,
                    auto=False,
                )
            )
    elif trends and trends.status == "degraded" and not _cooling(snap, "meta_trend_cold", ESCALATE_COOLDOWN_H):
        out.append(
            MetaDecision(
                kind="meta_trend_cold",
                instruction=(
                    "Trend ingest is fresh but has produced zero opportunity/early_window classifications "
                    "for 7d. Inspect the niche matrix and source coverage before assuming the market is silent."
                ),
                reason=trends.reason,
                priority=60,
                auto=False,
            )
        )

    nurture = by_domain.get("nurture_lane")
    if nurture and nurture.status == "stalled":
        if not _cooling(snap, "meta_requeue_nurture", REQUEUE_COOLDOWN_H):
            out.append(
                MetaDecision(
                    kind="meta_requeue_nurture",
                    instruction="Requeue the canonical idempotent nurture sweep; stamps prevent duplicate touches.",
                    reason=nurture.reason,
                    priority=72,
                    auto=True,
                )
            )
        elif not _cooling(snap, "meta_nurture_stalled", ESCALATE_COOLDOWN_H):
            out.append(
                MetaDecision(
                    kind="meta_nurture_stalled",
                    instruction=(
                        "Nurture backlog remains high after an automatic sweep requeue. Inspect nurture-sweep "
                        "delivery, sender health, and lead email quality before widening the audience."
                    ),
                    reason=nurture.reason + "; requeue already attempted inside cooldown",
                    priority=76,
                    auto=False,
                )
            )

    return out


# ---------------------------------------------------------------------------
# EXECUTE — bounded actuation
# ---------------------------------------------------------------------------


async def _send_idempotent_tasks(task_names: tuple[str, ...]) -> dict[str, Any]:
    """Dispatch existing idempotent beat tasks out-of-schedule."""
    from app.worker.celery_app import celery_app

    queued: list[str] = []
    for task_name in task_names:
        try:
            celery_app.send_task(task_name)
            queued.append(task_name.rsplit(".", 1)[-1])
        except Exception as exc:  # noqa: BLE001 — broker down is itself a signal
            logger.warning("meta_brain requeue failed for %s: %s", task_name, str(exc)[:160])
            return {"mode": "dispatch", "queued": queued, "error": str(exc)[:160]}
    return {"mode": "dispatch", "queued": queued}


async def _execute_requeue_sync() -> dict[str, Any]:
    """Requeue the idempotent funnel monitor tasks out-of-schedule."""
    return await _send_idempotent_tasks(
        (
            "app.worker.tasks.funnel_sync.run_funnel_sync",
            "app.worker.tasks.funnel_score.run_funnel_score",
        )
    )


async def _execute_requeue_trends() -> dict[str, Any]:
    """Requeue trend ingest; upserts are keyed by source/query/geo/period."""
    return await _send_idempotent_tasks(("app.worker.tasks.trend_ingest.ingest_trends",))


async def _execute_requeue_nurture() -> dict[str, Any]:
    """Requeue the nurture sweep; per-lead meta_data stamps keep it idempotent."""
    return await _send_idempotent_tasks(("app.worker.tasks.nurture.run_nurture_sweep",))


async def _execute_suppression_feedback(team_id: Any, snap: MetaSnapshot) -> dict[str, Any]:
    """Persist guardrail suppression classes as generation memory.

    This is intentionally internal-memory actuation, not platform actuation:
    the central brain and strategist already recall company_brain before
    planning, so writing the signature distribution closes the loop without
    relaxing any publish guardrail.
    """
    from app.services.company_brain import remember

    today = _now().date().isoformat()
    classes = dict(sorted(snap.suppression_classes.items(), key=lambda kv: (-kv[1], kv[0])))
    class_lines = "\n".join(f"- {name}: {count} suppressed targets" for name, count in classes.items()) or "- none"
    text = (
        f"publish-guardrail suppression feedback — {today}\n"
        f"In the last {SUPPRESSION_WINDOW_D} days, {snap.suppressed_targets_7d} publish targets were "
        "suppressed by guardrails. Treat these as generation feedback, not as publish failures:\n"
        f"{class_lines}\n"
        "Adaptation rules for future plans and drafts: never invent numeric or money claims; use only "
        "documented real outcomes or omit the number; do not rehash a post published in the last 30 days — "
        "change the angle, evidence, hook, and CTA; validate media fit and platform semantics before "
        "scheduling. If one class dominates, inspect the generation prompt and media pipeline before "
        "producing more volume."
    )
    written = await remember(
        team_id,
        f"meta-suppression-feedback-{today}",
        text,
        {"source": "meta_brain", "kind": "suppression-feedback", "day": today},
    )
    return {"mode": "memory", "memory_written": bool(written), "classes": classes}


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
        f"publish pending {snap.publish_pending}, accounts unhealthy {snap.accounts_unhealthy}, "
        f"suppressed7d {snap.suppressed_targets_7d}, trend hot7d {snap.trend_hot_7d}"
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
        if decision.auto:
            outcome: dict[str, Any] | None = None
            if decision.kind == "meta_suppression_feedback":
                # Internal memory feedback is not a broker requeue and must not
                # consume the small anti-flap budget reserved for task dispatch.
                outcome = await _execute_suppression_feedback(team.id, snap)
            elif auto_budget > 0:
                auto_budget -= 1
                if decision.kind == "meta_requeue_sync":
                    outcome = await _execute_requeue_sync()
                elif decision.kind == "meta_requeue_trends":
                    outcome = await _execute_requeue_trends()
                elif decision.kind == "meta_requeue_nurture":
                    outcome = await _execute_requeue_nurture()
                else:
                    outcome = {"mode": "skipped", "error": f"no executor for auto decision {decision.kind}"}
            if outcome is None:
                row.status = FunnelDecisionStatus.proposed
                row.outcome = {"mode": "skipped", "note": "auto requeue budget exhausted for this sweep"}
            else:
                row.status = FunnelDecisionStatus.done if not outcome.get("error") else FunnelDecisionStatus.failed
                row.outcome = outcome
        else:
            outcome = await _execute_escalation(decision, domains)
            row.status = FunnelDecisionStatus.done
            row.outcome = outcome
        row.resolved_at = _now() if row.status == FunnelDecisionStatus.done else None
        db.add(row)
        results.append({"kind": decision.kind, "status": getattr(row.status, "value", str(row.status)), "auto": decision.auto})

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

    worst = worst_status(domains)
    return {
        "team_id": str(team.id),
        "worst": worst,
        "domains": {d.domain: d.status for d in domains},
        "decisions": results,
    }
