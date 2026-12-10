"""funnel_state — read-only funnel projection.

One row per resolved human in ``funnel_persons``, rebuilt from the systems of
record (EspoCRM, local leads, campaigns, surveys, agency pipeline). EspoCRM /
Postgres / Polar stay authoritative; this layer only projects so audits and
the funnel brain can answer "who is where" with one query.

Stage derivation is deterministic — the brain decides, this module only
projects. ``rebuild()`` is safe to run repeatedly (upsert on
``(team_id, person_key)``).
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.session import async_session_maker
from app.models.agency import AgencyAudit, AgencyProject, AgencyProposal
from app.models.email_campaign import EmailCampaign, EmailRecipient, EmailSuppression, SurveyResponse
from app.models.engagement import EngagementCandidate
from app.models.funnel_state import (
    FunnelEmailStatus,
    FunnelPerson,
    FunnelScoreTier,
    FunnelStage,
    FunnelStageSnapshot,
)
from app.models.inbox_snapshot import InboxSnapshot
from app.models.lead import Lead
from app.models.web_analytics import WebAnalyticsEvent
from app.models.whatsapp_message import WhatsAppMessage

logger = logging.getLogger(__name__)

# Highest stage wins when several signals apply to one person.
_STAGE_ORDER: tuple[FunnelStage, ...] = (
    FunnelStage.audience,
    FunnelStage.lead_new,
    FunnelStage.lead_nurtured,
    FunnelStage.engaged,
    FunnelStage.audit_done,
    FunnelStage.proposal_sent,
    FunnelStage.consult_booked,
    FunnelStage.won,
    FunnelStage.lost,
)

_ESPO_WON_STAGES = ("closed won", "closedwon", "won")
_ESPO_LOST_STAGES = ("closed lost", "closedlost", "lost", "dead")
_ESPO_CONSULT_STAGE = "appointmentscheduled"


def _now() -> datetime:
    return datetime.now(UTC)


def _norm_email(value: Any) -> str | None:
    email = str(value or "").strip().lower()
    return email or None


def _parse_dt(value: Any) -> datetime | None:
    """EspoCRM returns 'YYYY-MM-DD HH:MM:SS' strings; DB rows are datetime."""
    if value is None or isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace(" ", "T")).replace(tzinfo=UTC)
    except ValueError:
        return None


def _person_key(*, email: str | None, espo_lead_id: str | None, handle: str | None) -> str:
    """Dedupe precedence: email > espo_lead > platform handle."""
    if email:
        return f"email:{email}"
    if espo_lead_id:
        return f"espo:{espo_lead_id}"
    return f"handle:{handle or 'unknown'}"


def _norm_handle(value: Any) -> str:
    """Lowercase, whitespace-collapsed handle/name for stable keying."""
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _li_vanity(value: Any) -> str:
    """Extract a LinkedIn vanity slug from a URL-ish or bare-slug handle."""
    v = str(value or "").strip().lower()
    if not v:
        return ""
    m = re.search(r"linkedin\.com/(?:in|company)/([^/?\s]+)", v)
    return (m.group(1) if m else v).strip("/")


def _alnum(value: Any) -> str:
    """Alphanumeric-only lowercase form — cross-surface identity compare."""
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _is_reserved_or_test(email: str | None, name: str | None = None, meta: dict | None = None) -> bool:
    """E2E / reserved-domain / obvious test marker — never market to these."""
    from app.services.leads import is_reserved_email_domain

    if email and is_reserved_email_domain(email):
        return True
    local = (email or "").split("@", 1)[0].lower()
    if local.startswith(("e2e", "test-", "test_")) or local in ("probe", "test"):
        return True
    blob = " ".join(str(x or "") for x in (name, (meta or {}).get("source"), (meta or {}).get("utm_source"))).lower()
    return "e2e" in blob or "example.invalid" in blob or "test" in (name or "").lower()[:12]


def _meta_step_done(meta: dict[str, Any], key: str) -> int:
    try:
        return int(meta.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _next_nurture_due(lead: Lead) -> datetime | None:
    """Next scheduled nurture/quiet touch for a local lead.

    Mirrors ``nurture_sequence``'s day-offset cadence — the nurture ladder
    counts from ``created_at``, the quiet lane from ``quiet_lead_at`` — so
    the brain's ``nurture_due`` cohort only holds leads the sweep can
    actually mail. ``None`` when the lead is not in a mailable sequence or
    has finished it.
    """
    from app.services.nurture_sequence import NURTURE_FORMS, QUIET_AUTO_FORMS, QUIET_STEPS, STEPS

    meta = lead.meta_data or {}
    if meta.get("unsubscribed") or meta.get("nurture_opted_out"):
        return None
    form = meta.get("form")
    quiet = bool(meta.get("quiet_lead")) or form in QUIET_AUTO_FORMS
    if quiet:
        base_raw = meta.get("quiet_lead_at")
        steps, done_key = QUIET_STEPS, "quiet_step"
    elif form in NURTURE_FORMS:
        base_raw = getattr(lead, "created_at", None)
        steps, done_key = STEPS, "nurture_step"
    else:
        return None
    done = _meta_step_done(meta, done_key)
    base = _parse_dt(base_raw) or _parse_dt(getattr(lead, "created_at", None)) or _now()
    for idx, step in enumerate(steps, start=1):
        if idx <= done:
            continue
        due = base + timedelta(days=int(step["day"]))
        return due if due.tzinfo else due.replace(tzinfo=UTC)
    if not quiet:
        # Nurture ladder finished — the sweep rolls the lead into the quiet
        # lane on its next pass, so it is effectively due right now.
        return _now()
    return None


class _Person:
    """Mutable accumulator while merging source records."""

    def __init__(self, person_key: str) -> None:
        self.person_key = person_key
        self.display_name: str | None = None
        self.email: str | None = None
        self.phone: str | None = None
        self.espo_lead_id: str | None = None
        self.espo_contact_id: str | None = None
        self.espo_account_id: str | None = None
        self.espo_opp_id: str | None = None
        self.espo_opp_stage: str | None = None
        self.local_lead_id: Any = None
        self.source: str | None = None
        self.utm_source: str | None = None
        self.utm_medium: str | None = None
        self.utm_campaign: str | None = None
        self.first_seen_at: datetime | None = None
        self.suppress_email: str | None = None
        self.sent_count = 0
        self.failed_count = 0
        self.unsub_count = 0
        self.suppressed = False
        self.last_sent_at: datetime | None = None
        self.last_inbound_at: datetime | None = None
        self.survey_count = 0
        self.inbound_msg_count = 0
        self.site_intent_count = 0
        self.engagement_count = 0
        self.has_audit = False
        self.audit_completed = False
        self.has_proposal_sent = False
        self.has_project = False
        self.espo_status: str | None = None
        self.espo_source: str | None = None
        self.linkedin_handle: str | None = None
        self.is_test = False
        self.nurture_next_due: datetime | None = None
        self.meta: dict[str, Any] = {}
        self._touches: list[tuple[datetime, str]] = []

    def touch(self, at: datetime | None, channel: str) -> None:
        if at:
            self._touches.append((at, channel))

    @property
    def touch_count(self) -> int:
        return self.sent_count + self.survey_count + self.inbound_msg_count + self.site_intent_count + self.engagement_count

    @property
    def last_touch_at(self) -> datetime | None:
        stamps = [t for t, _ in self._touches] + ([self.last_sent_at] if self.last_sent_at else [])
        return max(stamps) if stamps else None

    @property
    def last_touch_channel(self) -> str | None:
        if not self._touches and not self.last_sent_at:
            return None
        all_t = self._touches + ([(self.last_sent_at, "email")] if self.last_sent_at else [])
        return max(all_t, key=lambda x: x[0])[1]


def _bump_stage(p: _Person, stage: FunnelStage) -> None:
    current = getattr(p, "_stage", FunnelStage.audience)
    if _STAGE_ORDER.index(stage) > _STAGE_ORDER.index(current):
        p._stage = stage  # type: ignore[attr-defined]


def _derive_stage(p: _Person) -> FunnelStage:
    """Deterministic stage from accumulated signals."""
    # Lost overrides everything except won-then-lost ambiguity — a dead/bounced
    # human is lost even if they once held a proposal. Espo "Converted" leads
    # are NOT lost (they became contacts/opportunities).
    if (p.espo_status or "").lower() == "dead":
        return FunnelStage.lost
    if p.email_status_lost():
        return FunnelStage.lost
    if p.has_project or (p.espo_opp_stage and p.espo_opp_stage.lower() in _ESPO_WON_STAGES):
        return FunnelStage.won
    if p.espo_opp_stage and p.espo_opp_stage.lower() == _ESPO_CONSULT_STAGE:
        return FunnelStage.consult_booked
    if p.espo_opp_stage and p.espo_opp_stage.lower() in _ESPO_LOST_STAGES:
        return FunnelStage.lost
    # Non-terminal progression — hard signals first.
    if p.has_proposal_sent:
        base = FunnelStage.proposal_sent
    elif p.audit_completed:
        base = FunnelStage.audit_done
    elif p.survey_count or p.last_inbound_at or p.inbound_msg_count or p.site_intent_count or p.espo_opp_id:
        base = FunnelStage.engaged
    elif p.sent_count or p.has_audit:
        base = FunnelStage.lead_nurtured
    elif p.espo_lead_id or p.local_lead_id or p.email or p.espo_contact_id or p.linkedin_handle:
        # A resolvable LinkedIn slug also means lead_new: the connect/DM lane
        # can reach that person, which is what separates a lead from audience.
        base = FunnelStage.lead_new
    else:
        base = FunnelStage.audience
    # The bump accumulator is a floor within the non-terminal progression.
    # _bump_stage captures intent the raw signals can't — an Espo lead in any
    # non-new status is being worked, so it is past first-touch even when no
    # local signal has fired yet. Terminal floors are ignored: won/lost truth
    # comes from hard signals only. The accumulator never persists across
    # rebuild passes, so a floor can't go stale.
    floor = getattr(p, "_stage", FunnelStage.audience)
    if floor in (FunnelStage.won, FunnelStage.lost):
        return base
    if _STAGE_ORDER.index(floor) > _STAGE_ORDER.index(base):
        return floor
    return base


def _email_status(p: _Person) -> FunnelEmailStatus | None:
    if p.suppressed:
        return FunnelEmailStatus.unsub
    if p.unsub_count and not p.sent_count:
        return FunnelEmailStatus.unsub
    if p.failed_count and not p.sent_count:
        return FunnelEmailStatus.bounced
    if p.sent_count:
        return FunnelEmailStatus.ok
    return None


# bind helpers used by _derive_stage without polluting the class signature
def _email_status_lost(self: _Person) -> bool:
    st = _email_status(self)
    return st in (FunnelEmailStatus.bounced, FunnelEmailStatus.complained, FunnelEmailStatus.unsub)


_Person.email_status_lost = _email_status_lost  # type: ignore[attr-defined]


async def _collect_espo() -> tuple[list[dict], list[dict], list[dict]]:
    """EspoCRM leads / opportunities / contacts — tolerant of unconfigured CRM."""
    from app.services import espocrm_client as espo

    if not espo.configured():
        return [], [], []
    try:
        leads = await espo.list_all(
            "Lead",
            select=["id", "name", "firstName", "lastName", "emailAddress", "phoneNumber", "status", "source", "accountId", "accountName", "createdAt"],
            max_items=25000,
        )
    except Exception:
        logger.warning("funnel_state: espo Lead pull failed", exc_info=True)
        leads = []
    try:
        opps = await espo.list_all(
            "Opportunity",
            select=["id", "name", "stage", "accountId", "accountName", "leadSource", "closeDate", "createdAt"],
            max_items=25000,
        )
    except Exception:
        logger.warning("funnel_state: espo Opportunity pull failed", exc_info=True)
        opps = []
    try:
        contacts = await espo.list_all(
            "Contact",
            select=["id", "firstName", "lastName", "emailAddress", "accountId", "phoneNumber", "createdAt"],
            max_items=25000,
        )
    except Exception:
        logger.warning("funnel_state: espo Contact pull failed", exc_info=True)
        contacts = []
    return leads, opps, contacts


async def _collect_postgres(db: Any, team_id: Any) -> dict[str, Any]:
    """All Postgres-side funnel signals for one team."""
    out: dict[str, Any] = {}

    out["local_leads"] = (await db.execute(select(Lead).where(Lead.team_id == team_id))).scalars().all()

    rows = (
        await db.execute(
            select(
                EmailRecipient.email,
                EmailRecipient.status,
                EmailRecipient.sent_at,
                EmailRecipient.lead_id,
                EmailCampaign.kind,
            )
            .join(EmailCampaign, EmailCampaign.id == EmailRecipient.campaign_id)
            .where(EmailRecipient.team_id == team_id)
        )
    ).all()
    out["recipients"] = rows

    out["suppressions"] = {
        _norm_email(r[0]) for r in (await db.execute(select(EmailSuppression.email).where(EmailSuppression.team_id == team_id))).all() if _norm_email(r[0])
    }

    out["surveys"] = (
        await db.execute(select(SurveyResponse.recipient_id, SurveyResponse.lead_id, SurveyResponse.submitted_at).where(SurveyResponse.team_id == team_id))
    ).all()

    out["audits"] = (await db.execute(select(AgencyAudit).where(AgencyAudit.team_id == team_id))).scalars().all()
    out["proposals"] = (await db.execute(select(AgencyProposal).where(AgencyProposal.team_id == team_id))).scalars().all()
    out["projects"] = (await db.execute(select(AgencyProject).where(AgencyProject.team_id == team_id))).scalars().all()

    # recipient_id → email for survey linkage
    out["recipient_emails"] = dict((await db.execute(select(EmailRecipient.id, EmailRecipient.email).where(EmailRecipient.team_id == team_id))).all())

    # Site-intent events that carry an email (contact form, newsletter,
    # playbook submits) — self-identified inbound action.
    out["site_intents"] = (
        await db.execute(
            select(WebAnalyticsEvent.payload, WebAnalyticsEvent.event_name, WebAnalyticsEvent.occurred_at).where(
                WebAnalyticsEvent.team_id == team_id, func.jsonb_exists(WebAnalyticsEvent.payload, "email")
            )
        )
    ).all()

    # WhatsApp inbound messages — keyed by sender phone.
    out["wa_inbound"] = (
        await db.execute(
            select(WhatsAppMessage.sender_phone, WhatsAppMessage.sender_name, WhatsAppMessage.created_at).where(
                WhatsAppMessage.team_id == team_id, WhatsAppMessage.direction == "inbound"
            )
        )
    ).all()

    # Unified-inbox threads — an existing thread means the person messaged us.
    out["inbox_threads"] = (
        await db.execute(
            select(InboxSnapshot.platform, InboxSnapshot.thread_id, InboxSnapshot.sender_name, InboxSnapshot.last_activity_at, InboxSnapshot.captured_at).where(
                InboxSnapshot.team_id == team_id
            )
        )
    ).all()

    # Engagement candidates — niche authors the engagement lanes orbit
    # (outbound likes/comments/follows). Team-agnostic table: like EspoCRM
    # records they project under the primary team. These are real identified
    # humans (platform + handle + connection tier) and are the social top of
    # funnel — without this fold they never become funnel persons at all.
    out["engagement_candidates"] = (
        await db.execute(
            select(
                EngagementCandidate.platform,
                EngagementCandidate.author_handle,
                EngagementCandidate.author_name,
                EngagementCandidate.posted_at,
                EngagementCandidate.is_connection,
                EngagementCandidate.is_followed,
                EngagementCandidate.connection_tier,
                EngagementCandidate.meta_data,
            )
        )
    ).all()

    # Own account handles per platform — self-exclusion so our own posts /
    # threads never project as marketable persons.
    from app.models.social_account import SocialAccount

    own: dict[str, set[str]] = defaultdict(set)
    for platform, username in (await db.execute(select(SocialAccount.platform, SocialAccount.username).where(SocialAccount.team_id == team_id))).all():
        if username:
            own[str(platform)].add(_norm_handle(username))
            own[str(platform)].add(_alnum(username))
    out["own_handles"] = own
    return out


async def _primary_team_id(db: Any) -> Any:
    """Team that owns the funnel — EspoCRM records are team-agnostic, so they
    project under the team with the most local leads (fallback: first team)."""
    from app.models.user import Team

    row = (await db.execute(select(Lead.team_id, func.count().label("n")).group_by(Lead.team_id).order_by(func.count().desc()).limit(1))).first()
    if row:
        return row[0]
    return (await db.execute(select(Team.id).order_by(Team.created_at).limit(1))).scalar()


def _merge_person(people: dict[str, _Person], key: str, **fields: Any) -> _Person:
    p = people.get(key)
    if p is None:
        p = _Person(key)
        people[key] = p
        p._stage = FunnelStage.audience  # type: ignore[attr-defined]
    for k, v in fields.items():
        if v in (None, "", []):
            continue
        cur = getattr(p, k, None)
        if cur in (None, "", 0, False) or k in ("sent_count", "failed_count", "unsub_count", "survey_count"):
            if isinstance(v, int) and not isinstance(cur, int):
                setattr(p, k, getattr(p, k, 0) + v)
            else:
                setattr(p, k, v)
    return p


def _apply_espo(people: dict[str, _Person], leads: list[dict], opps: list[dict], contacts: list[dict]) -> None:
    """Fold EspoCRM records into the person graph.

    Leads/contacts key on email when present, else ``espo:<id>``. Opps attach
    via accountId when possible, else become their own person rows.
    """
    # accountId → person key from leads/contacts
    account_to_key: dict[str, str] = {}

    for c in contacts:
        email = _norm_email(c.get("emailAddress"))
        key = _person_key(email=email, espo_lead_id=None, handle=None) if email else f"espo:{c.get('id')}"
        name = " ".join(p for p in (c.get("firstName"), c.get("lastName")) if p) or c.get("name")
        p = _merge_person(
            people,
            key,
            display_name=name or None,
            email=email,
            phone=c.get("phoneNumber"),
            espo_contact_id=c.get("id"),
            espo_account_id=c.get("accountId"),
            first_seen_at=c.get("createdAt"),
        )
        p.espo_status = p.espo_status or "Contact"
        if c.get("accountId"):
            account_to_key.setdefault(str(c["accountId"]), key)

    for lead in leads:
        email = _norm_email(lead.get("emailAddress"))
        lid = lead.get("id")
        key = _person_key(email=email, espo_lead_id=lid, handle=None)
        name = lead.get("name") or " ".join(p for p in (lead.get("firstName"), lead.get("lastName")) if p)
        status = str(lead.get("status") or "")
        p = _merge_person(
            people,
            key,
            display_name=name or None,
            email=email,
            phone=lead.get("phoneNumber"),
            espo_lead_id=lid,
            espo_account_id=lead.get("accountId"),
            source=lead.get("source"),
            first_seen_at=lead.get("createdAt"),
        )
        if status:
            p.espo_status = status
        if status.lower() in ("dead",):
            _bump_stage(p, FunnelStage.lost)
        elif status.lower() not in ("new", ""):
            _bump_stage(p, FunnelStage.lead_nurtured)
        if lead.get("accountId"):
            account_to_key.setdefault(str(lead["accountId"]), key)
        if email and _is_reserved_or_test(email, name, {"source": lead.get("source")}):
            p.is_test = True

    for opp in opps:
        oid = opp.get("id")
        stage = str(opp.get("stage") or "")
        account_id = str(opp.get("accountId") or "")
        key = account_to_key.get(account_id) if account_id else None
        if key is None:
            # Unlinked opportunity — its own funnel entity.
            key = f"espo-opp:{oid}"
            _merge_person(people, key, display_name=opp.get("name"), source=opp.get("leadSource"), first_seen_at=opp.get("createdAt"))
        p = people[key]
        p.espo_opp_id = oid
        p.espo_opp_stage = stage or p.espo_opp_stage
        p.espo_account_id = p.espo_account_id or (opp.get("accountId"))
        if stage.lower() in _ESPO_WON_STAGES:
            _bump_stage(p, FunnelStage.won)
        elif stage.lower() in _ESPO_LOST_STAGES:
            _bump_stage(p, FunnelStage.lost)
        elif stage.lower() == _ESPO_CONSULT_STAGE:
            _bump_stage(p, FunnelStage.consult_booked)
        elif stage:
            _bump_stage(p, FunnelStage.engaged)


def _apply_postgres(people: dict[str, _Person], pg: dict[str, Any]) -> None:
    """Fold local Postgres funnel signals into the same person graph."""
    recipient_id_to_email: dict[Any, str] = pg.get("recipient_emails") or {}
    suppressions: set[str] = pg.get("suppressions") or set()

    for lead in pg["local_leads"]:
        email = _norm_email(lead.email)
        meta = lead.meta_data or {}
        handle = meta.get("linkedin_url") or meta.get("linkedin") or meta.get("vanity")
        key = _person_key(email=email, espo_lead_id=meta.get("espo_lead_id"), handle=handle)
        p = _merge_person(
            people,
            key,
            display_name=lead.name,
            email=email,
            phone=meta.get("phone"),
            espo_lead_id=meta.get("espo_lead_id"),
            local_lead_id=lead.id,
            source=str(getattr(lead.source, "value", lead.source) or "") or None,
            utm_source=meta.get("utm_source"),
            utm_medium=meta.get("utm_medium"),
            utm_campaign=meta.get("utm_campaign"),
            first_seen_at=lead.created_at,
            linkedin_handle=str(handle) if handle else None,
        )
        if email and email in suppressions:
            p.suppressed = True
        if _is_reserved_or_test(email, lead.name, meta):
            p.is_test = True
        due = _next_nurture_due(lead)
        if due is not None:
            p.nurture_next_due = p.nurture_next_due or due
        _bump_stage(p, FunnelStage.lead_new)

    # email_recipients → nurture/touch signals keyed by email (and lead_id)
    lead_id_to_key: dict[Any, str] = {p.local_lead_id: k for k, p in people.items() if p.local_lead_id}
    for row in pg["recipients"]:
        # row: (email, status, sent_at, lead_id, kind)
        email, status, sent_at, lead_id, kind = row
        email_n = _norm_email(email)
        key = None
        if lead_id and lead_id in lead_id_to_key:
            key = lead_id_to_key[lead_id]
        if key is None and email_n:
            key = f"email:{email_n}"
            if key not in people:
                people[key] = _Person(key)
                people[key]._stage = FunnelStage.audience  # type: ignore[attr-defined]
        if key is None:
            continue
        p = people[key]
        if email_n and not p.email:
            p.email = email_n
            p.has_email = True
        if email_n and _is_reserved_or_test(email_n):
            p.is_test = True
        status_v = getattr(status, "value", status)
        if status_v == "sent":
            p.sent_count += 1
            p.touch(sent_at, "email")
            p.last_sent_at = max(p.last_sent_at, sent_at) if p.last_sent_at and sent_at else (sent_at or p.last_sent_at)
            _bump_stage(p, FunnelStage.lead_nurtured)
        elif status_v == "failed":
            p.failed_count += 1
        elif status_v == "unsubscribed":
            p.unsub_count += 1
        elif status_v == "skipped_suppressed":
            p.suppressed = True
        lane = getattr(kind, "value", kind)
        if lane == "survey":
            p.meta.setdefault("lanes", set()).add("survey")
        else:
            p.meta.setdefault("lanes", set()).add("drip")

    # survey_responses → engagement + inbound
    for recipient_id, lead_id, submitted_at in pg["surveys"]:
        key = None
        if recipient_id and recipient_id in recipient_id_to_email:
            em = _norm_email(recipient_id_to_email[recipient_id])
            key = f"email:{em}" if em else None
        if key is None and lead_id and lead_id in lead_id_to_key:
            key = lead_id_to_key[lead_id]
        if key is None or key not in people:
            continue
        p = people[key]
        p.survey_count += 1
        p.last_inbound_at = max(p.last_inbound_at, submitted_at) if p.last_inbound_at and submitted_at else (submitted_at or p.last_inbound_at)
        p.touch(submitted_at, "survey")
        _bump_stage(p, FunnelStage.engaged)

    # web_analytics_events with an email payload — a person filled a site form
    # (contact/newsletter/playbook). Match by email, dedupe per event.
    for payload, event_name, occurred_at in pg["site_intents"]:
        email = _norm_email((payload or {}).get("email")) if isinstance(payload, dict) else None
        if not email:
            continue
        key = f"email:{email}"
        if key not in people:
            people[key] = _Person(key)
            people[key]._stage = FunnelStage.audience  # type: ignore[attr-defined]
        p = people[key]
        p.email = p.email or email
        p.has_email = True
        if _is_reserved_or_test(email):
            p.is_test = True
        p.site_intent_count += 1
        p.last_inbound_at = max(p.last_inbound_at, occurred_at) if p.last_inbound_at and occurred_at else (occurred_at or p.last_inbound_at)
        p.touch(occurred_at, "site_intent")
        _bump_stage(p, FunnelStage.engaged)

    # Engagement candidates — the social top of funnel. Niche authors the
    # engagement lanes orbit project as audience persons keyed by
    # platform+handle; 1st-degree connections bump to lead_new and, when a
    # real LinkedIn slug is known, become LinkedIn-reachable for the brain's
    # human-paced connect/DM cohort. Without this fold the engagement
    # automation's identified humans never entered the funnel at all.
    tier_rank = {"high": 3, "medium": 2, "low": 1}
    li_vanity_to_key: dict[str, str] = {}
    for k, p0 in people.items():
        if p0.linkedin_handle:
            v0 = _li_vanity(p0.linkedin_handle)
            if v0:
                li_vanity_to_key.setdefault(v0, k)
    own_handles: dict[str, set[str]] = pg.get("own_handles") or {}
    own_names: set[str] = {h for handles in own_handles.values() for h in handles}
    cand_by_key: dict[str, dict[str, Any]] = {}
    for row in pg.get("engagement_candidates") or []:
        platform, author_handle, author_name, posted_at, is_conn, is_followed, tier, meta = row
        meta = meta or {}
        norm = _norm_handle(author_handle)
        if not norm:
            continue
        slug = _li_vanity(meta.get("prospect_handle") or meta.get("profile_slug")) if platform == "linkedin" else ""
        own = own_handles.get(str(platform), set())
        if norm in own or _alnum(author_handle) in own or (slug and slug in own):
            continue  # our own account — never a funnel person
        key = f"handle:{platform}:{slug or norm}"
        e = cand_by_key.setdefault(
            key,
            {
                "platform": str(platform),
                "slug": slug,
                "name": author_name or author_handle,
                "first": posted_at,
                "latest": posted_at,
                "posts": 0,
                "is_conn": False,
                "tier": "",
                "meta": meta,
            },
        )
        e["posts"] += 1
        e["is_conn"] = e["is_conn"] or bool(is_conn)
        if tier_rank.get(str(tier or ""), 0) > tier_rank.get(e["tier"], 0):
            e["tier"] = str(tier or "")
        if posted_at:
            if e["latest"] is None or posted_at > e["latest"]:
                e["latest"] = posted_at
            if e["first"] is None or posted_at < e["first"]:
                e["first"] = posted_at

    for key, e in cand_by_key.items():
        target_key = li_vanity_to_key.get(e["slug"], key) if e["slug"] else key
        p = _merge_person(
            people,
            target_key,
            display_name=e["name"],
            first_seen_at=e["first"] or e["latest"],
        )
        if e["slug"] and not p.linkedin_handle:
            p.linkedin_handle = e["slug"]
        p.engagement_count += 1  # one orbit touch per author, not per post
        p.touch(e["latest"], f"engagement:{e['platform']}")
        if _is_reserved_or_test(None, e["name"], e["meta"]):
            p.is_test = True
        p.meta.setdefault("lanes", set()).add("engagement")
        orbit = p.meta.get("engagement_orbit") or {}
        prev = orbit.get(e["platform"]) or {}
        orbit[e["platform"]] = {
            "posts": max(int(prev.get("posts") or 0), e["posts"]),
            "tier": e["tier"] or prev.get("tier") or "",
            "connection": bool(prev.get("connection")) or e["is_conn"],
        }
        p.meta["engagement_orbit"] = orbit

    # WhatsApp inbound — join on normalized phone digits.
    phone_to_key = {"".join(ch for ch in str(p.phone) if ch.isdigit()): k for k, p in people.items() if p.phone}
    for sender_phone, sender_name, created_at in pg["wa_inbound"]:
        digits = "".join(ch for ch in str(sender_phone or "") if ch.isdigit())
        key = phone_to_key.get(digits)
        if key is None and len(digits) > 10:
            key = phone_to_key.get(digits[-10:])  # country-code prefixed form
        if key is None or key not in people:
            if not digits:
                continue
            # Unknown inbound sender — they messaged us first, the strongest
            # engagement signal there is. Project them keyed by phone; the
            # digits join above re-resolves them on every later pass.
            key = f"handle:whatsapp:{digits}"
            p = _merge_person(people, key, display_name=sender_name or None, phone=str(sender_phone or ""), first_seen_at=created_at)
            p.meta.setdefault("lanes", set()).add("inbox")
        else:
            p = people[key]
        p.inbound_msg_count += 1
        p.last_inbound_at = max(p.last_inbound_at, created_at) if p.last_inbound_at and created_at else (created_at or p.last_inbound_at)
        p.touch(created_at, "whatsapp")
        _bump_stage(p, FunnelStage.engaged)

    # Unified-inbox threads (IG/Messenger/WA) — join on sender_name vs
    # display_name. Only count unique threads, not every snapshot row.
    name_to_keys: dict[str, list[str]] = {}
    for k, p in people.items():
        if p.display_name:
            name_to_keys.setdefault(str(p.display_name).strip().lower(), []).append(k)
    seen_threads: set[tuple[str, Any]] = set()
    for platform, thread_id, sender_name, last_activity, captured_at in pg["inbox_threads"]:
        tkey = (platform, thread_id or sender_name)
        if tkey in seen_threads:
            continue
        seen_threads.add(tkey)
        at = _parse_dt(last_activity) or captured_at
        keys = name_to_keys.get(str(sender_name or "").strip().lower()) or []
        if len(keys) > 1:
            continue  # ambiguous name match — skip
        if len(keys) == 1:
            p = people[keys[0]]
        else:
            # Unknown inbound sender — an inbound DM is a hot engagement
            # signal even when the person was never a lead. Project them
            # keyed by thread identity so the brain can see them.
            if not _norm_handle(sender_name) or _alnum(sender_name) in own_names:
                continue
            thread_part = _norm_handle(thread_id) if thread_id else _norm_handle(sender_name)
            if not thread_part:
                continue
            p = _merge_person(people, f"handle:{platform}:dm:{thread_part}", display_name=sender_name, first_seen_at=at)
            p.meta.setdefault("lanes", set()).add("inbox")
        p.inbound_msg_count += 1
        p.last_inbound_at = max(p.last_inbound_at, at) if p.last_inbound_at and at else (at or p.last_inbound_at)
        p.touch(at, f"inbox:{platform}")
        _bump_stage(p, FunnelStage.engaged)

    for audit in pg["audits"]:
        keys = _person_keys_for(p=people, lead_id=audit.lead_id, espo_lead_id=audit.espo_lead_id, email=None)
        for key in keys:
            p = people[key]
            p.has_audit = True
            if getattr(audit.status, "value", audit.status) == "completed":
                p.audit_completed = True
                p.touch(audit.completed_at or audit.created_at, "audit")
                _bump_stage(p, FunnelStage.audit_done)
            else:
                _bump_stage(p, FunnelStage.lead_nurtured)

    for prop in pg["proposals"]:
        keys = _person_keys_for(p=people, lead_id=prop.lead_id, espo_lead_id=prop.espo_lead_id, email=_norm_email(prop.recipient_email))
        for key in keys:
            p = people[key]
            if getattr(prop.status, "value", prop.status) == "sent":
                p.has_proposal_sent = True
                p.touch(prop.sent_at or prop.created_at, "proposal")
                _bump_stage(p, FunnelStage.proposal_sent)

    for proj in pg["projects"]:
        keys = _person_keys_for(p=people, lead_id=proj.lead_id, espo_lead_id=proj.espo_lead_id, email=_norm_email(proj.client_email))
        for key in keys:
            p = people[key]
            p.has_project = True
            p.touch(proj.created_at, "project")
            _bump_stage(p, FunnelStage.won)


def _person_keys_for(*, p: dict[str, _Person], lead_id: Any, espo_lead_id: str | None, email: str | None) -> list[str]:
    """Resolve which accumulated person(s) an agency row belongs to."""
    keys: list[str] = []
    lid_to_key = {v.local_lead_id: k for k, v in p.items() if v.local_lead_id}
    espo_to_key = {v.espo_lead_id: k for k, v in p.items() if v.espo_lead_id}
    if lead_id and lead_id in lid_to_key:
        keys.append(lid_to_key[lead_id])
    if espo_lead_id and espo_lead_id in espo_to_key:
        keys.append(espo_to_key[espo_lead_id])
    if email:
        keys.append(f"email:{email}")
    # dedupe, keep only existing
    seen, out = set(), []
    for k in keys:
        if k in p and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _owner_emails() -> set[str]:
    """Owner/admin mailboxes that must never be treated as marketable leads."""
    try:
        from app.core.config import settings

        return {e.strip().lower() for e in (getattr(settings, "SOCIAL_ADMIN_EMAIL", ""), getattr(settings, "SMTP_USER", "")) if e and "@" in e}
    except Exception:  # noqa: BLE001 — never break the rebuild on config
        return set()


_STAGE_SCORE = {
    FunnelStage.audience: 0,
    FunnelStage.lead_new: 15,
    FunnelStage.lead_nurtured: 30,
    FunnelStage.engaged: 50,
    FunnelStage.audit_done: 60,
    FunnelStage.proposal_sent: 70,
    FunnelStage.consult_booked: 80,
    FunnelStage.won: 90,
    FunnelStage.lost: 0,
}


def _score_tier(p: _Person, stage: FunnelStage, *, is_owner: bool = False) -> FunnelScoreTier:
    """Deterministic hot/warm/cold band for the funnel projection.

    Mirrors the CRM lifecycle cut-offs (hot >=65, warm >=35) using only
    signals already accumulated on the person — no LLM, no external lookup.
    """
    if p.is_test or is_owner or stage == FunnelStage.lost:
        return FunnelScoreTier.cold

    score = _STAGE_SCORE.get(stage, 0)
    if p.last_inbound_at:
        inbound = p.last_inbound_at if p.last_inbound_at.tzinfo else p.last_inbound_at.replace(tzinfo=UTC)
        age_days = max(0.0, (_now() - inbound).total_seconds() / 86400)
        if age_days <= 30:
            score += 20
        elif age_days <= 90:
            score += 10
    if p.touch_count >= 3:
        score += 10
    elif p.touch_count:
        score += 5
    if p.email:
        score += 5
    if p.linkedin_handle or (not p.email and p.espo_lead_id):
        score += 5
    if p.source or p.utm_source or p.utm_campaign:
        score += 5
    if p.survey_count:
        score += 5

    score = min(score, 100)
    if score >= 65:
        return FunnelScoreTier.hot
    if score >= 35:
        return FunnelScoreTier.warm
    return FunnelScoreTier.cold


def _finalize(p: _Person, team_id: Any) -> dict[str, Any]:
    stage = _derive_stage(p)
    email_status = _email_status(p)
    lanes = p.meta.get("lanes") or set()
    if p.suppressed or email_status in (FunnelEmailStatus.unsub, FunnelEmailStatus.bounced):
        marketing_ok = False
    else:
        marketing_ok = True
    do_not_contact = bool(p.suppressed) or (email_status == FunnelEmailStatus.unsub)
    is_owner = bool(p.email and p.email.lower() in _owner_emails())
    return {
        "team_id": team_id,
        "person_key": p.person_key,
        "display_name": p.display_name,
        "email": p.email,
        "phone": p.phone,
        "espo_lead_id": p.espo_lead_id,
        "espo_contact_id": p.espo_contact_id,
        "espo_account_id": p.espo_account_id,
        "espo_opp_id": p.espo_opp_id,
        "local_lead_id": p.local_lead_id,
        "stage": stage.value,
        "pipeline_stage": p.espo_opp_stage,
        "source": p.source or p.espo_source,
        "utm_source": p.utm_source,
        "utm_medium": p.utm_medium,
        "utm_campaign": p.utm_campaign,
        "has_email": bool(p.email),
        "email_status": email_status.value if email_status else None,
        "linkedin_reachable": bool(p.linkedin_handle) or (not p.email and bool(p.espo_lead_id)),
        "marketing_ok": marketing_ok,
        "do_not_contact": do_not_contact,
        "touch_count": p.touch_count,
        "last_touch_at": p.last_touch_at,
        "last_touch_channel": p.last_touch_channel,
        "last_inbound_at": p.last_inbound_at,
        "first_seen_at": _parse_dt(p.first_seen_at) or _now(),
        "nurture_lane": ("survey" if "survey" in lanes else "drip" if "drip" in lanes else "none"),
        "nurture_step": min(p.sent_count, 2**31 - 1),
        "nurture_next_due": p.nurture_next_due,
        "nurture_done": stage in (FunnelStage.won, FunnelStage.lost),
        "score_tier": _score_tier(p, stage, is_owner=is_owner).value,
        "is_test": p.is_test,
        "is_owner": is_owner,
        # lanes is always written (even empty): the sync upsert merges
        # meta_data (existing || excluded), so a key the sync omits would
        # survive stale forever — e.g. after a draft deletion removes the
        # last recipient. Writing lanes: [] lets the sync retract its own key.
        "meta_data": {
            **{k: (sorted(v) if isinstance(v, set) else v) for k, v in p.meta.items()},
            "lanes": sorted(lanes),
        },
    }


async def rebuild(*, session_factory=None, team_id: Any = None) -> dict[str, Any]:
    """Rebuild funnel_persons for a team (default: primary team) and write
    today's stage snapshot. Returns counts for the caller to log."""
    factory = session_factory or async_session_maker
    espo_leads, espo_opps, espo_contacts = await _collect_espo()

    async with factory() as db:
        tid = team_id or await _primary_team_id(db)
        pg = await _collect_postgres(db, tid)

        people: dict[str, _Person] = {}
        _apply_espo(people, espo_leads, espo_opps, espo_contacts)
        _apply_postgres(people, pg)

        # Prior stage per person — stage_entered_at only moves when the
        # derived stage actually transitions, so "silent since stage X"
        # cohorts measure real dwell time.
        prior = {
            key: (stage, entered)
            for key, stage, entered in (
                await db.execute(select(FunnelPerson.person_key, FunnelPerson.stage, FunnelPerson.stage_entered_at).where(FunnelPerson.team_id == tid))
            ).all()
        }

        rows = [_finalize(p, tid) for p in people.values()]
        now = _now()
        for r in rows:
            r["created_at"] = now
            r["updated_at"] = now
            prev = prior.get(r["person_key"])
            prev_stage = getattr(prev[0], "value", prev[0]) if prev else None
            r["stage_entered_at"] = prev[1] if prev and prev_stage == r["stage"] and prev[1] else now

        if rows:
            stmt = pg_insert(FunnelPerson).values(rows)
            stmt = stmt.on_conflict_do_update(
                constraint="uq_funnel_persons_team_key",
                set_={
                    "display_name": stmt.excluded.display_name,
                    "email": stmt.excluded.email,
                    "phone": stmt.excluded.phone,
                    "espo_lead_id": stmt.excluded.espo_lead_id,
                    "espo_contact_id": stmt.excluded.espo_contact_id,
                    "espo_account_id": stmt.excluded.espo_account_id,
                    "espo_opp_id": stmt.excluded.espo_opp_id,
                    "local_lead_id": stmt.excluded.local_lead_id,
                    "stage": stmt.excluded.stage,
                    "pipeline_stage": stmt.excluded.pipeline_stage,
                    "source": stmt.excluded.source,
                    "utm_source": stmt.excluded.utm_source,
                    "utm_medium": stmt.excluded.utm_medium,
                    "utm_campaign": stmt.excluded.utm_campaign,
                    "has_email": stmt.excluded.has_email,
                    "email_status": stmt.excluded.email_status,
                    "linkedin_reachable": stmt.excluded.linkedin_reachable,
                    "marketing_ok": stmt.excluded.marketing_ok,
                    "do_not_contact": stmt.excluded.do_not_contact,
                    "touch_count": stmt.excluded.touch_count,
                    "last_touch_at": stmt.excluded.last_touch_at,
                    "last_touch_channel": stmt.excluded.last_touch_channel,
                    "last_inbound_at": stmt.excluded.last_inbound_at,
                    "first_seen_at": stmt.excluded.first_seen_at,
                    "nurture_lane": stmt.excluded.nurture_lane,
                    "nurture_step": stmt.excluded.nurture_step,
                    "nurture_next_due": stmt.excluded.nurture_next_due,
                    "nurture_done": stmt.excluded.nurture_done,
                    "score_tier": stmt.excluded.score_tier,
                    "is_test": stmt.excluded.is_test,
                    "is_owner": stmt.excluded.is_owner,
                    "stage_entered_at": stmt.excluded.stage_entered_at,
                    # merge, don't replace: automation lanes stamp their own keys
                    # (linkedin_invite_at/unavailable, brain marks) into meta_data
                    # and a wholesale replace wipes them every sync pass. Sync
                    # keys win conflicts (right side of ||), lane keys survive.
                    "meta_data": func.coalesce(FunnelPerson.meta_data, stmt.excluded.meta_data).op("||")(stmt.excluded.meta_data),
                    "updated_at": now,
                },
            )
            await db.execute(stmt)

        counts = await write_stage_snapshot(db, tid, date.today())
        await db.commit()

    by_stage: dict[str, int] = defaultdict(int)
    for r in rows:
        by_stage[r["stage"]] += 1
    return {
        "team_id": str(tid),
        "persons": len(rows),
        "by_stage": dict(by_stage),
        "snapshot": counts,
        "espo": {"leads": len(espo_leads), "opps": len(espo_opps), "contacts": len(espo_contacts)},
    }


async def write_stage_snapshot(db: Any, team_id: Any, day: date) -> dict[str, Any]:
    """Materialize today's per-stage headcounts + conversion vs prior day."""
    stage_counts = dict((await db.execute(select(FunnelPerson.stage, func.count()).where(FunnelPerson.team_id == team_id).group_by(FunnelPerson.stage))).all())
    stage_counts = {getattr(s, "value", s): c for s, c in stage_counts.items()}

    latest_day = (
        await db.execute(
            select(func.max(FunnelStageSnapshot.snapshot_date)).where(FunnelStageSnapshot.team_id == team_id, FunnelStageSnapshot.snapshot_date < day)
        )
    ).scalar()
    # latest snapshot date's counts
    prev: dict[str, int] = {}
    if latest_day:
        prev = {
            getattr(s, "value", s): c
            for s, c in (
                await db.execute(
                    select(FunnelStageSnapshot.stage, FunnelStageSnapshot.persons).where(
                        FunnelStageSnapshot.team_id == team_id,
                        FunnelStageSnapshot.snapshot_date == latest_day,
                    )
                )
            ).all()
        }

    # Exclusive stages make raw stage-to-stage ratios meaningless (a person at
    # audit_done is not also counted at engaged). Conversion is therefore
    # cumulative: conv into stage S = persons at stage >= S / persons at
    # stage >= previous stage. ``lost`` is terminal-negative — excluded from
    # the progression ladder entirely.
    progression = [s for s in _STAGE_ORDER if s is not FunnelStage.lost]
    order_index = {s.value: i for i, s in enumerate(progression)}
    cumulative: dict[str, int] = {}
    running = 0
    for s in reversed(progression):
        running += int(stage_counts.get(s.value, 0))
        cumulative[s.value] = running

    written = 0
    for stage in _STAGE_ORDER:
        count = int(stage_counts.get(stage.value, 0))
        conv = None
        if stage in progression:
            idx = order_index[stage.value]
            if idx > 0:
                prev_stage = progression[idx - 1]
                prev_cum = cumulative[prev_stage.value]
                conv = round(cumulative[stage.value] / prev_cum, 4) if prev_cum else None
        prev_count = int(prev.get(stage.value, 0))
        meta = {"prev_day_count": prev_count} if prev_count else {}
        stmt = pg_insert(FunnelStageSnapshot).values(
            team_id=team_id,
            snapshot_date=day,
            stage=stage.value,
            persons=count,
            conv_from_prev=conv,
            meta=meta,
            created_at=_now(),
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_funnel_stage_snapshots_day",
            set_={"persons": count, "conv_from_prev": conv, "meta": meta},
        )
        await db.execute(stmt)
        written += 1
    return {"stages": written, "date": day.isoformat()}
