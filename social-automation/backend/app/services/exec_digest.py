"""Executive morning digest — one daily email replacing the scattered
operational scan reports (lead pulse + attribution dailies folded in).

Sections, every number carrying its window inline, plus a conditional
"Awaiting your review" block when human-gate queues are non-empty (draft
proposals, funnel-brain decisions awaiting approval):

0. **Bottom line** — a one-sentence verdict (action needed vs clean) so the
   reader gets the "so what" before the data.
1. **Publishing truth (24h)** — per-platform published *targets* counted
   from ``post_targets.published_at`` with ``platform_post_id`` present
   (real publishes, not status counts), real failures humanized into
   cause + implied action, guard-skipped targets summarized by reason
   class, 3h/7d publish rollups, stale queue locks.
2. **Funnel pulse** — SocialAuto + EspoCRM leads (24h + 7d totals),
   consultation visits and bookings by source, unread inbox threads from
   the persisted snapshot, WhatsApp unanswered threads.
   Followed by the person-level funnel: stage pipeline with day-over-day
   deltas, the nurture cohorts due for action, the funnel brain's 24h
   decision receipts, and the latest datalake-insights signals/actions.
3. **Exceptions + verification** — recently-changed non-active accounts
   (long-dead rows collapse to one line), sessions healed overnight,
   LinkedIn ad spend, and a self-audit line that compares claimed
   publishes against verifiable platform_post_id rows.

Builders reuse the ``FunnelReport`` contract from ``funnel_reports`` so the
existing Redis dedupe + delivery watcher apply unchanged.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.db.session import async_session_maker
from app.models.agency import AgencyProposal, AgencyProposalStatus
from app.models.analytics import AnalyticsEvent
from app.models.content import Post, PostStatus, PostTarget
from app.models.funnel_state import (
    FunnelDecision,
    FunnelDecisionStatus,
    FunnelPerson,
    FunnelStage,
    FunnelStageSnapshot,
)
from app.models.linkedin_ads import AdDailyMetric
from app.models.queue import PublishQueue, QueueStatus
from app.models.social_account import SocialAccount
from app.models.user import Team
from app.models.web_analytics import WebAnalyticsEvent
from app.services.funnel_reports import (
    ATHENS,
    FunnelReport,
    _espo_count,
    _referrer_host,
    _since_hours,
    _social_leads_by_source,
)

logger = logging.getLogger(__name__)

# Map post_targets.error_message text → a coarse reason class so the digest
# can say "124 skipped · dedup 118, orphan sweep 4, QA 2" instead of listing
# every skipped row.
_SKIP_REASONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"duplicate content|identical (media|content)", re.I), "dedup"),
    (re.compile(r"orphan|parent post is failed|terminally dead", re.I), "orphan"),
    (re.compile(r"mangled|quality gate|seo_score|policy|spam", re.I), "policy/quality"),
    (re.compile(r"media|qa failed|image does not match", re.I), "media/QA"),
]


def _skip_class(err: str | None) -> str:
    for pat, name in _SKIP_REASONS:
        if err and pat.search(err):
            return name
    return "other"


# Map post_targets.error_message → (human cause, implied action). Raw API
# signatures stay appended in parens for debugging, but the reader gets the
# plain-language "what happened / what to do" first.
_FAIL_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(r"spam_risk_too_many_pending_share", re.I),
        "TikTok inbox-draft cap (max 5 pending shares/24h)",
        "auto-retries when the cap rolls",
    ),
    (re.compile(r"rate_limit_exceeded|\b429\b", re.I), "rate limit hit", "transient — retry backoff handles it"),
    (
        re.compile(r"session.{0,20}expir|login_required|logged_out|checkpoint|needs_upgrade", re.I),
        "session expired",
        "needs a relogin — see instagram-ops",
    ),
    (re.compile(r"oauthexception|token.{0,20}expir|\berror 190\b|subcode", re.I), "auth token rejected", "refresh/re-auth lane"),
]


def _fail_human(platform: str, err: str | None) -> str:
    raw = (err or "").strip()
    for pat, label, action in _FAIL_PATTERNS:
        if raw and pat.search(raw):
            return f"[{platform}] {label} — {action} · sig: {raw[:60]}"
    return f"[{platform}] {raw[:110] or 'unknown error'}"


async def _funnel_pipeline_rows(
    since: datetime, now: datetime
) -> tuple[list, list, Any, list, list]:
    """Funnel-person pipeline, nurture cohorts, brain receipts and the
    latest datalake signals — advisory reads; any failure degrades to
    empty rows so the digest never dies on a missing funnel table."""
    try:
        async with async_session_maker() as db:
            stage_rows = (
                await db.execute(select(FunnelPerson.stage, func.count()).group_by(FunnelPerson.stage))
            ).all()
            prev_day = (
                select(func.max(FunnelStageSnapshot.snapshot_date))
                .where(FunnelStageSnapshot.snapshot_date < datetime.now(ATHENS).date())
                .scalar_subquery()
            )
            snap_rows = (
                await db.execute(
                    select(FunnelStageSnapshot.stage, func.sum(FunnelStageSnapshot.persons))
                    .where(FunnelStageSnapshot.snapshot_date == prev_day)
                    .group_by(FunnelStageSnapshot.stage)
                )
            ).all()
            consent_clean = [
                FunnelPerson.do_not_contact.is_(False),
                FunnelPerson.is_test.is_(False),
                FunnelPerson.is_owner.is_(False),
            ]
            mailable = [
                FunnelPerson.has_email.is_(True),
                FunnelPerson.marketing_ok.is_(True),
                *consent_clean,
            ]
            due_now = [
                FunnelPerson.nurture_next_due.isnot(None),
                FunnelPerson.nurture_next_due <= now,
            ]
            nurture_row = (
                await db.execute(
                    select(
                        func.count().filter(
                            FunnelPerson.stage == FunnelStage.lead_nurtured, *mailable, *due_now
                        ).label("nurture_due"),
                        func.count().filter(
                            FunnelPerson.stage == FunnelStage.lead_nurtured,
                            *mailable,
                            FunnelPerson.local_lead_id.is_(None),
                        ).label("nurture_unenrolled"),
                        func.count().filter(
                            FunnelPerson.stage == FunnelStage.lead_new, *mailable, *due_now
                        ).label("drip_due"),
                        func.count().filter(
                            FunnelPerson.stage == FunnelStage.lead_new,
                            FunnelPerson.has_email.is_(False),
                            FunnelPerson.linkedin_reachable.is_(True),
                            FunnelPerson.first_seen_at < now - timedelta(days=14),
                            *consent_clean,
                        ).label("linkedin_only"),
                        func.count().filter(
                            FunnelPerson.stage.in_(
                                [FunnelStage.audit_done, FunnelStage.proposal_sent]
                            ),
                            FunnelPerson.stage_entered_at < now - timedelta(days=7),
                            *consent_clean,
                        ).label("booking_silent"),
                    ).select_from(FunnelPerson)
                )
            ).one()
            dec_rows = (
                await db.execute(
                    select(
                        FunnelDecision.kind,
                        FunnelDecision.status,
                        func.count(),
                        func.sum(FunnelDecision.est_sends),
                    )
                    .where(FunnelDecision.created_at >= since)
                    .group_by(FunnelDecision.kind, FunnelDecision.status)
                )
            ).all()
            # Latest datalake_signals event per team — the 6h insights sweep
            # persists computed signals + suggested actions here; the digest
            # surfaces them instead of recomputing. Scoped to teams that
            # actually run the funnel — the table is full of E2E/CI teams
            # emitting identical junk signals.
            sig_rows = (
                await db.execute(
                    select(AnalyticsEvent.team_id, AnalyticsEvent.meta_data)
                    .where(
                        AnalyticsEvent.event_type == "datalake_signals",
                        AnalyticsEvent.team_id.in_(select(FunnelPerson.team_id).distinct()),
                    )
                    .order_by(AnalyticsEvent.occurred_at.desc())
                    .limit(50)
                )
            ).all()
        return list(stage_rows), list(snap_rows), nurture_row, list(dec_rows), list(sig_rows)
    except Exception:
        logger.warning("exec digest: funnel pipeline section failed", exc_info=True)
        return [], [], None, [], []


async def build_exec_digest() -> FunnelReport:
    now = datetime.now(UTC)
    since = _since_hours(24)
    day = datetime.now(ATHENS).date().isoformat()

    report = FunnelReport(
        key="exec_digest",
        title="Morning Brief — Cloudless SocialAuto",
        subject="[Cloudless] Morning brief — {d}",
        preheader="Publishing truth, funnel pulse and exceptions in one email.",
    )

    # ── 1. publishing truth ──────────────────────────────────────────────
    async with async_session_maker() as db:
        pub_rows = (
            await db.execute(
                select(
                    SocialAccount.platform,
                    PostTarget.platform_post_id,
                    PostTarget.post_id,
                    PostTarget.published_at,
                    Post.content_text,
                )
                .join(SocialAccount, SocialAccount.id == PostTarget.social_account_id)
                .outerjoin(Post, Post.id == PostTarget.post_id)
                .where(PostTarget.status == "published", PostTarget.published_at >= since)
            )
        ).all()
        week_ago = now - timedelta(days=7)
        recent_since = now - timedelta(hours=3)
        pub_rollup = (
            await db.execute(
                select(
                    func.count().filter(PostTarget.published_at >= recent_since),
                    func.count(),
                ).where(PostTarget.status == "published", PostTarget.published_at >= week_ago)
            )
        ).one()

    pub_3h, pub_7d = (pub_rollup or (0, 0))[:2] if pub_rollup else (0, 0)
    per_platform: dict[str, int] = {}
    verified = 0
    unverified: list[str] = []
    post_ids: set[str] = set()
    for plat, pid, post_id, _ts, text in pub_rows:
        per_platform[plat] = per_platform.get(plat, 0) + 1
        post_ids.add(str(post_id))
        if pid:
            verified += 1
        else:
            unverified.append(f"{plat} target on {str(post_id)[:8]} — {str(text or '')[:60]}")

    pub_lines = [f"• {p}: {n}" for p, n in sorted(per_platform.items(), key=lambda kv: -kv[1])] or ["none in window"]
    pub_lines.append(
        f"— {len(pub_rows)} targets across {len(post_ids)} posts; {verified} verified with platform_post_id"
    )
    pub_lines.append(f"• context: {int(pub_3h)} in last 3h · {int(pub_7d)} in 7d ({int(pub_7d) / 7:.1f}/day avg)")
    report.line(
        "Published (24h)",
        *pub_lines,
        *([f"⚠️ unverified: {u}" for u in unverified[:5]] if unverified else []),
    )

    async with async_session_maker() as db:
        target_rows = (
            await db.execute(
                select(PostTarget.status, SocialAccount.platform, func.left(PostTarget.error_message, 120))
                .join(SocialAccount, SocialAccount.id == PostTarget.social_account_id)
                .where(PostTarget.status.in_(("failed", "skipped")), PostTarget.updated_at >= since)
            )
        ).all()
        failed_posts = (
            await db.execute(
                select(Post.id, Post.failure_reason).where(Post.status == PostStatus.FAILED, Post.updated_at >= since).order_by(Post.updated_at.desc()).limit(8)
            )
        ).all()
        stale_locks = (
            await db.execute(
                select(func.count(PublishQueue.id)).where(
                    PublishQueue.status == QueueStatus.PROCESSING,
                    PublishQueue.locked_at < now - timedelta(minutes=15),
                )
            )
        ).scalar() or 0
        queue_state = (await db.execute(select(PublishQueue.status, func.count()).group_by(PublishQueue.status))).all()

    real_failed = [(p, e) for s, p, e in target_rows if s == "failed"]
    skip_classes: dict[str, int] = {}
    for s, _p, e in target_rows:
        if s == "skipped":
            skip_classes[_skip_class(e)] = skip_classes.get(_skip_class(e), 0) + 1

    if real_failed or failed_posts:
        report.line(
            "Real failures (24h)",
            *[_fail_human(p, e) for p, e in real_failed[:8]],
            *[f"• post {str(pid)[:8]} — {(reason or '')[:110]}" for pid, reason in failed_posts],
        )
    if skip_classes:
        report.line(
            "Guarded skips (24h) — not failures",
            f"• {sum(skip_classes.values())} total: " + ", ".join(f"{k} {v}" for k, v in sorted(skip_classes.items(), key=lambda kv: -kv[1])),
        )
    if not real_failed and not failed_posts and not skip_classes:
        report.line("Publish failures (24h)", "• none — clean window")

    qs = ", ".join(f"{s} {n}" for s, n in queue_state) or "empty"
    report.line(
        "Queue state",
        f"• {qs}",
        f"• stale locks (>15min processing): {stale_locks}" + ("  ⚠️" if stale_locks else ""),
    )

    # ── 2. funnel pulse ──────────────────────────────────────────────────
    sa_leads = await _social_leads_by_source(since)
    espo_leads = await _espo_count("Lead", since=since)
    espo_opps = await _espo_count("Opportunity", since=since, group_attr="stage")
    sa_leads_7d = await _social_leads_by_source(_since_hours(24 * 7))
    espo_leads_7d = await _espo_count("Lead", since=_since_hours(24 * 7))
    leads_7d = sum(sa_leads_7d.values()) + sum(max(v, 0) for v in espo_leads_7d.values())
    report.line(
        "Leads (24h)",
        f"• SocialAuto: {', '.join(f'{k} {v}' for k, v in sa_leads.items()) or 'none'}",
        f"• EspoCRM: {', '.join(f'{k} {v}' for k, v in espo_leads.items() if v > 0) or 'none'}",
        f"• Opportunities: {', '.join(f'{k} {v}' for k, v in espo_opps.items() if v > 0) or 'none'}",
        f"• context: {leads_7d} leads in 7d",
    )

    # ── 2b. funnel pipeline + nurture queue + brain receipts ────────────
    # The person-level funnel the brain sweeps every morning — stage
    # headcounts with day-over-day deltas, the actionable nurture cohorts,
    # and what the brain actually dispatched/failed in the last 24h.
    stage_rows, snap_rows, nurture_row, dec_rows, sig_rows = await _funnel_pipeline_rows(since, now)

    stage_now = {str(getattr(s, "value", s)): int(c) for s, c in stage_rows}
    stage_prev = {str(getattr(s, "value", s)): int(p or 0) for s, p in snap_rows}
    _STAGE_LABELS = [
        (FunnelStage.audience, "audience"),
        (FunnelStage.lead_new, "new"),
        (FunnelStage.lead_nurtured, "nurtured"),
        (FunnelStage.engaged, "engaged"),
        (FunnelStage.audit_done, "audit"),
        (FunnelStage.proposal_sent, "proposal"),
        (FunnelStage.consult_booked, "booked"),
        (FunnelStage.won, "won"),
        (FunnelStage.lost, "lost"),
    ]
    if stage_now:
        flow_parts = []
        for stage, label in _STAGE_LABELS:
            key = stage.value
            n = stage_now.get(key, 0)
            if n or key in ("lead_new", "proposal_sent", "won", "lost"):
                delta = n - stage_prev.get(key, 0) if stage_prev else 0
                suffix = f" ({delta:+d})" if delta else ""
                flow_parts.append(f"{label} {n}{suffix}")
        report.line(
            "Funnel pipeline",
            " • ".join(flow_parts) if flow_parts else "empty",
            f"— {sum(stage_now.values())} persons tracked"
            + ("" if stage_prev else " · no prior-day snapshot for deltas"),
        )
    else:
        report.line("Funnel pipeline", "• no persons tracked yet")

    if nurture_row is not None:
        n_due, n_unenrolled, n_drip, n_linkedin, n_silent = (int(x or 0) for x in nurture_row[:5])
        nurture_bits = []
        if n_due:
            nurture_bits.append(f"{n_due} nurture due")
        if n_drip:
            nurture_bits.append(f"{n_drip} drip due")
        if n_linkedin:
            nurture_bits.append(f"{n_linkedin} LinkedIn-only (>14d, no email)")
        if n_silent:
            nurture_bits.append(f"{n_silent} booking-silent (>7d)")
        if n_unenrolled:
            nurture_bits.append(f"{n_unenrolled} unenrolled (no local lead row)")
        report.line(
            "Nurture queue",
            " • ".join(nurture_bits) if nurture_bits else "• nothing due — pipeline is quiet",
        )

    acted_kinds: dict[str, int] = {}
    brain_failed = 0
    brain_sends = 0
    for kind, status, n, est in dec_rows:
        status_v = getattr(status, "value", status)
        n = int(n or 0)
        if status_v == FunnelDecisionStatus.failed.value:
            brain_failed += n
            continue
        if status_v in (
            FunnelDecisionStatus.proposed.value,
            FunnelDecisionStatus.rejected.value,
            FunnelDecisionStatus.expired.value,
        ):
            continue
        kind_v = str(getattr(kind, "value", kind))
        acted_kinds[kind_v] = acted_kinds.get(kind_v, 0) + n
        if kind_v == "nurture_wave":
            brain_sends += int(est or 0)
    if acted_kinds or brain_failed:
        bits = [f"{k}×{v}" for k, v in sorted(acted_kinds.items())]
        extra = []
        if brain_sends:
            extra.append(f"~{brain_sends} est. sends")
        if acted_kinds.get("escalate"):
            extra.append(f"{acted_kinds['escalate']} escalated → ops_incidents")
        if brain_failed:
            extra.append(f"{brain_failed} failed")
        report.line("Funnel brain (24h)", " • ".join(bits) + (" · " + " · ".join(extra) if extra else ""))

    # Datalake signals — reuse the insights sweep's own renderer so the
    # email and the Slack signal digest can never drift apart.
    latest_signals: dict[Any, dict] = {}
    for team_id, meta in sig_rows:
        latest_signals.setdefault(team_id, meta or {})
    signal_bullets: list[str] = []
    signal_actions: list[str] = []
    for meta in latest_signals.values():
        try:
            from app.services.datalake_insights import render_slack_lines

            lines = render_slack_lines(meta)
            signal_bullets.extend(line.lstrip("*• ").rstrip() for line in lines[1:6])
            for act in (meta.get("actions") or [])[:3]:
                reason = str(act.get("reason") or "")
                if reason:
                    signal_actions.append(f"{act.get('type')}: {reason[:80]}")
        except Exception:  # noqa: BLE001 — signals are advisory, never fatal
            continue
    # Many teams emit near-identical signal text each sweep — dedupe so the
    # section reads as insights, not a repeated wall.
    signal_bullets = list(dict.fromkeys(signal_bullets))
    signal_actions = list(dict.fromkeys(signal_actions))
    if signal_bullets or signal_actions:
        report.line(
            "Datalake signals (latest sweep)",
            *([f"• {b}" for b in signal_bullets[:8]] if signal_bullets else ["• no signal lines"]),
            *([f"→ suggest: {a}" for a in signal_actions[:3]] if signal_actions else []),
        )

    utm_src = WebAnalyticsEvent.payload["utm_source"].astext
    booking_src = WebAnalyticsEvent.payload["utm_source"].astext
    async with async_session_maker() as db:
        consult = (
            await db.execute(
                select(utm_src, func.count()).where(WebAnalyticsEvent.occurred_at >= since, WebAnalyticsEvent.path.like("%consultation%")).group_by(utm_src)
            )
        ).all()
        bookings = (
            await db.execute(
                select(booking_src, func.count())
                .where(WebAnalyticsEvent.occurred_at >= since, WebAnalyticsEvent.event_name == "booking_created")
                .group_by(booking_src)
            )
        ).all()

    ccounts: dict[str, int] = {}
    for raw, n in consult:
        key = _referrer_host(raw) if raw and str(raw).startswith(("http", "www.")) else str(raw or "(untagged)")
        ccounts[key] = ccounts.get(key, 0) + int(n)
    bcounts = {str(r[0] or "(unattributed)"): int(r[1]) for r in bookings}
    report.line(
        "Site intent (24h)",
        f"• consultation visits: {', '.join(f'{k} {v}' for k, v in ccounts.items()) or 'none'}",
        f"• bookings: {', '.join(f'{k} {v}' for k, v in bcounts.items()) or 'none'}",
    )

    # Inbox: persisted snapshots only (the 6h beat captures live state).
    by_platform: dict[str, dict[str, int]] = {}
    unread_convos: list[dict[str, str]] = []
    frt_unanswered: list[dict[str, Any]] = []
    async with async_session_maker() as db:
        team_ids = (await db.execute(select(Team.id))).scalars().all()
        from app.services.inbox_snapshot import latest_summary, whatsapp_frt_stats

        for tid in team_ids:
            try:
                summary = await latest_summary(db, tid)
            except Exception:  # noqa: BLE001 — one team's snapshot must not kill the report
                continue
            for plat, counts in summary.by_platform.items():
                agg = by_platform.setdefault(plat, {"total": 0, "unread": 0})
                agg["total"] += counts.get("total", 0)
                agg["unread"] += counts.get("unread", 0)
            unread_convos.extend(summary.unread_conversations)
        try:
            frt = await whatsapp_frt_stats(db, since=now - timedelta(days=7))
            frt_unanswered = frt.get("unanswered", [])
        except Exception:  # noqa: BLE001
            pass

    report.line(
        "Inbox (latest snapshot)",
        *[f"• {p}: {c.get('total', 0)} threads, {c.get('unread', 0)} unread" for p, c in sorted(by_platform.items())] or ["no snapshot data"],
        *([f"• awaiting reply: [{u['platform']}] {u['sender']}" for u in unread_convos[:5]] if unread_convos else []),
        *([f"⚠️ WhatsApp >2h: {u.get('name', u.get('phone'))} ({u.get('waiting_hours')})" for u in frt_unanswered[:5]] if frt_unanswered else []),
    )

    # Human-gate queues — draft proposals + funnel-brain decisions awaiting
    # approval. One-shot Slack alerts fire at draft/propose time; this line
    # keeps unactioned items visible in every morning brief.
    async with async_session_maker() as db:
        draft_props = (
            await db.execute(
                select(
                    AgencyProposal.recipient_name,
                    AgencyProposal.recipient_email,
                    AgencyProposal.price_low_eur,
                    AgencyProposal.price_high_eur,
                    AgencyProposal.created_at,
                )
                .where(AgencyProposal.status == AgencyProposalStatus.draft)
                .order_by(AgencyProposal.created_at)
            )
        ).all()
        pending_decisions = (
            await db.execute(
                select(FunnelDecision.kind, FunnelDecision.target_ref, FunnelDecision.target_count).where(
                    FunnelDecision.status == FunnelDecisionStatus.proposed
                )
            )
        ).all()

    review_lines: list[str] = []
    if draft_props:
        oldest = draft_props[0][4]  # created_at (Row/tuple — tests mock tuples)
        if oldest is not None and oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        age_d = max(0, (now - oldest).days) if oldest else 0
        who = []
        for name, email, lo, hi, _ts in draft_props[:3]:
            who.append(f"{name or email or '?'}" + (f" (€{lo}–{hi})" if lo and hi else ""))
        more = f" +{len(draft_props) - 3} more" if len(draft_props) > 3 else ""
        review_lines.append(f"• {len(draft_props)} proposal(s) in draft — oldest {age_d}d: {', '.join(who)}{more}")
    if pending_decisions:
        dec = ", ".join(f"{k} ({ref or 'general'}×{n})" for k, ref, n in pending_decisions[:5])
        review_lines.append(f"• {len(pending_decisions)} funnel decision(s) awaiting approval: {dec}")
    if review_lines:
        report.line("Awaiting your review", *review_lines)

    # ── 3. exceptions + spend + verification ─────────────────────────────
    week_ago_dt = now - timedelta(days=7)
    async with async_session_maker() as db:
        dead_accounts = (
            await db.execute(
                select(SocialAccount.platform, SocialAccount.username, SocialAccount.status, SocialAccount.updated_at)
                .where(SocialAccount.status != "active")
                .order_by(SocialAccount.platform)
            )
        ).all()
        healed_rows = (
            await db.execute(
                select(SocialAccount.platform, func.count())
                .where(SocialAccount.meta_data["session_healed_at"].astext >= since.isoformat())
                .group_by(SocialAccount.platform)
            )
        ).all()
        spend_rows = (
            await db.execute(
                select(func.sum(AdDailyMetric.spend_eur), func.sum(AdDailyMetric.leads), func.sum(AdDailyMetric.clicks)).where(
                    AdDailyMetric.day >= (now - timedelta(days=1)).date()
                )
            )
        ).one()

    recent_dead = [(p, u, s) for p, u, s, ts in dead_accounts if ts is not None and ts >= week_ago_dt]
    old_dead_n = len(dead_accounts) - len(recent_dead)
    if recent_dead:
        report.line(
            "Account exceptions (changed in 7d)",
            *[f"• {p} @{u or '?'} — {s}" for p, u, s in recent_dead[:10]],
        )
    if old_dead_n:
        report.line("Account exceptions", f"• +{old_dead_n} long-dead rows unchanged (>7d) — not re-alerting")
    if healed_rows:
        healed_txt = ", ".join(f"{p}×{n}" for p, n in healed_rows)
        report.line("Automation (24h)", f"• sessions healed: {healed_txt}")
    if spend_rows and any(spend_rows):
        report.line(
            "LinkedIn ads (24h)",
            f"• spend €{float(spend_rows[0] or 0):.2f} · {int(spend_rows[1] or 0)} leads · {int(spend_rows[2] or 0)} clicks",
        )

    mismatch = len(pub_rows) - verified
    lead_total = sum(sa_leads.values()) + sum(max(v, 0) for v in espo_leads.values())
    report.line(
        "Self-check",
        f"• publish claims: {len(pub_rows)} reported, {verified} verified ({mismatch} unverifiable)",
        f"• {lead_total} new leads · {sum(bcounts.values())} bookings in window",
    )

    # Recovery signal — publishes landing after a bad stretch mean the
    # pipeline self-healed; surface it so "0 published" doesn't read as
    # ongoing breakage hours after the fact.
    if real_failed or failed_posts:
        if int(pub_3h) > 0:
            report.line(
                "Recovery",
                f"• {int(pub_3h)} target(s) published in the last 3h — pipeline is delivering again",
            )
        else:
            report.line("Recovery", "• nothing published in the last 3h — failures may be ongoing")

    # Bottom line — one-sentence verdict up front. "ACTION" when anything
    # needs a human or is actively broken; "OK" when the window was clean
    # or self-healed.
    n_fail = len(real_failed) + len(failed_posts)
    n_review = len(draft_props) + len(pending_decisions)
    issues: list[str] = []
    if n_fail:
        issues.append(f"{n_fail} publish failure(s)")
    # Zero publishes only counts as an issue when failures explain it —
    # a genuinely quiet day with nothing scheduled stays OK.
    if not pub_rows and n_fail:
        issues.append("no posts published")
    if recent_dead:
        issues.append(f"{len(recent_dead)} account(s) down")
    if stale_locks:
        issues.append(f"{stale_locks} stale queue lock(s)")
    if n_review:
        issues.append(f"{n_review} item(s) awaiting review")
    state = "ACTION" if issues else "OK"
    verdict = (
        f"{'⚠️ ' if issues else '✅ '}{'; '.join(issues) if issues else 'clean window'}"
        f" — {len(pub_rows)} published, {lead_total} new leads, {sum(bcounts.values())} bookings"
    )
    report.sections.insert(0, ("Bottom line", [verdict]))

    report.subject = (
        report.subject.format(d=day)
        + f" · {len(pub_rows)} published · {n_fail} failed · {lead_total} leads · {state}"
    )
    return report


BUILDER_KEY = "exec_digest"

# Self-register into the shared report builders. Done here (not only in
# funnel_reports' late-binding hook) so registration works regardless of
# import order — when this module is imported first, funnel_reports is still
# mid-import and its own _register call can't see build_exec_digest yet.
import app.services.funnel_reports as _fr  # noqa: E402

_fr.BUILDERS.setdefault("exec_digest", build_exec_digest)
