"""Coverage tests for funnel_state's DB/EspoCRM paths.

test_funnel_state.py pins the pure derivation rules; this file exercises
``_collect_espo`` / ``_collect_postgres`` / ``_apply_*`` / ``rebuild`` /
``write_stage_snapshot`` against fakes so the projection's IO shell is
covered without a live database.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.funnel_state import FunnelStage
from app.services import funnel_state as fs


class _Res:
    """Minimal stand-in for a SQLAlchemy Result."""

    def __init__(self, v):
        self._v = v

    def all(self):
        return self._v if isinstance(self._v, list) else []

    def scalars(self):
        return self

    def scalar(self):
        v = self._v
        if isinstance(v, list):
            return v[0] if v else None
        return v

    def first(self):
        v = self._v
        if isinstance(v, list):
            return v[0] if v else None
        return v


class _SeqDB:
    """Async session fake — execute() pops canned results in call order."""

    def __init__(self, results=()):
        self._q = list(results)
        self.added = []
        self.flushed = 0
        self.committed = 0

    async def execute(self, stmt, *a, **k):
        return _Res(self._q.pop(0) if self._q else None)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed += 1

    async def commit(self):
        self.committed += 1


class _Ctx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


_NOW = datetime.now(UTC)


def _lead(**kw):
    base = dict(
        id=uuid.uuid4(),
        email="person@corp.example",
        name="Real Person",
        source="web",
        meta_data={},
        created_at=_NOW - timedelta(days=3),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _pg_bundle(**over):
    """Canned _collect_postgres payload for _apply_postgres tests."""
    pg = {
        "local_leads": [],
        "recipients": [],
        "suppressions": set(),
        "surveys": [],
        "audits": [],
        "proposals": [],
        "projects": [],
        "recipient_emails": {},
        "site_intents": [],
        "wa_inbound": [],
        "inbox_threads": [],
        "engagement_candidates": [],
        "own_handles": {},
    }
    pg.update(over)
    return pg


class TestCollectEspo:
    @pytest.mark.asyncio
    async def test_unconfigured_returns_empty(self, monkeypatch):
        import app.services.espocrm_client as espo

        monkeypatch.setattr(espo, "configured", lambda: False)
        assert await fs._collect_espo() == ([], [], [])

    @pytest.mark.asyncio
    async def test_collects_all_three_entities(self, monkeypatch):
        import app.services.espocrm_client as espo

        data = {
            "Lead": [{"id": "L1", "emailAddress": "a@b.c"}],
            "Opportunity": [{"id": "O1", "stage": "Closed Won"}],
            "Contact": [{"id": "C1", "emailAddress": "c@d.e"}],
        }

        async def fake_list_all(entity, **kw):
            return data[entity]

        monkeypatch.setattr(espo, "configured", lambda: True)
        monkeypatch.setattr(espo, "list_all", fake_list_all)
        leads, opps, contacts = await fs._collect_espo()
        assert leads == data["Lead"] and opps == data["Opportunity"] and contacts == data["Contact"]

    @pytest.mark.asyncio
    async def test_entity_failures_are_isolated(self, monkeypatch):
        import app.services.espocrm_client as espo

        async def fake_list_all(entity, **kw):
            if entity == "Lead":
                raise RuntimeError("espo down")
            if entity == "Opportunity":
                raise RuntimeError("espo down")
            return [{"id": "C1"}]

        monkeypatch.setattr(espo, "configured", lambda: True)
        monkeypatch.setattr(espo, "list_all", fake_list_all)
        leads, opps, contacts = await fs._collect_espo()
        assert leads == [] and opps == [] and contacts == [{"id": "C1"}]


class TestCollectPostgres:
    @pytest.mark.asyncio
    async def test_collects_every_signal(self):
        lead = _lead()
        rid = uuid.uuid4()
        db = _SeqDB(
            [
                [lead],  # local_leads scalars
                [("a@b.c", "sent", _NOW, lead.id, "drip")],  # recipients join
                [("sup@x.io",)],  # suppressions
                [(rid, lead.id, _NOW)],  # surveys
                [SimpleNamespace(lead_id=lead.id, espo_lead_id=None)],  # audits
                [SimpleNamespace(lead_id=lead.id, espo_lead_id=None, recipient_email=None)],  # proposals
                [SimpleNamespace(lead_id=lead.id, espo_lead_id=None, client_email=None)],  # projects
                [(rid, "a@b.c")],  # recipient_emails
                [({"email": "a@b.c"}, "contact_submit", _NOW)],  # site_intents
                [("+30 697 000 0000", "Sender", _NOW)],  # wa_inbound
                [("messenger", "t1", "Sender", "2026-12-01 10:00:00", _NOW)],  # inbox_threads
                [("linkedin", "someone", "Some One", _NOW, True, True, "high", {})],  # engagement_candidates
                [("linkedin", "cloudless-gr")],  # own account row
            ]
        )
        out = await fs._collect_postgres(db, uuid.uuid4())
        assert out["local_leads"] == [lead]
        assert out["recipients"][0][0] == "a@b.c"
        assert out["suppressions"] == {"sup@x.io"}
        assert out["surveys"] == [(rid, lead.id, _NOW)]
        assert out["audits"] and out["proposals"] and out["projects"]
        assert out["recipient_emails"] == {rid: "a@b.c"}
        assert out["site_intents"][0][1] == "contact_submit"
        assert out["wa_inbound"][0][0] == "+30 697 000 0000"
        assert out["inbox_threads"][0][1] == "t1"
        assert out["engagement_candidates"][0][0] == "linkedin"
        assert "cloudless-gr" in out["own_handles"]["linkedin"]


class TestPrimaryTeamId:
    @pytest.mark.asyncio
    async def test_grouped_lead_count_wins(self):
        tid = uuid.uuid4()
        db = _SeqDB([[(tid, 7)]])
        assert await fs._primary_team_id(db) == tid

    @pytest.mark.asyncio
    async def test_falls_back_to_first_team(self):
        tid = uuid.uuid4()
        db = _SeqDB([[], tid])
        assert await fs._primary_team_id(db) == tid


class TestApplyEspo:
    def test_contacts_leads_opps_merge(self):
        people: dict = {}
        fs._apply_espo(
            people,
            leads=[
                {
                    "id": "L1",
                    "name": "Lead One",
                    "emailAddress": "Lead@Corp.example",
                    "phoneNumber": "+30",
                    "status": "Contacted",
                    "source": "webinar",
                    "accountId": "ACC1",
                    "createdAt": "2026-01-01 10:00:00",
                },
                {"id": "L2", "status": "Dead", "createdAt": "2026-01-02 10:00:00"},
                {"id": "L3", "emailAddress": "e2e@example.invalid", "status": "New"},
            ],
            opps=[
                {"id": "O1", "name": "Opp One", "stage": "Closed Won", "accountId": "ACC1", "createdAt": "2026-01-03 10:00:00"},
                {"id": "O2", "name": "Opp Two", "stage": "AppointmentScheduled", "accountId": "", "createdAt": "2026-01-04 10:00:00"},
                {"id": "O3", "name": "Opp Three", "stage": "Closed Lost", "accountId": "NOPE", "createdAt": "2026-01-05 10:00:00"},
            ],
            contacts=[
                {"id": "C1", "firstName": "Con", "lastName": "Tact", "emailAddress": "c@d.e", "accountId": "ACC9", "createdAt": "2026-01-01 09:00:00"},
                {"id": "C2", "firstName": "NoMail", "accountId": "ACC8", "createdAt": "2026-01-01 09:00:00"},
            ],
        )
        by_key = people
        # contact with email keys on email
        assert "email:c@d.e" in by_key and by_key["email:c@d.e"].espo_contact_id == "C1"
        # lead with email keys on email, status bumps stage, dead lead lost
        lead_p = by_key["email:lead@corp.example"]
        assert lead_p.espo_lead_id == "L1" and lead_p.source == "webinar"
        assert fs._derive_stage(lead_p) == FunnelStage.won  # Closed Won opp attached via accountId
        assert lead_p.espo_opp_id == "O1"
        assert by_key["espo:L2"].espo_status == "Dead"
        assert fs._derive_stage(by_key["espo:L2"]) == FunnelStage.lost
        assert by_key["email:e2e@example.invalid"].is_test is True
        # unlinked opps become their own persons
        assert "espo-opp:O2" in by_key
        assert fs._derive_stage(by_key["espo-opp:O2"]) == FunnelStage.consult_booked
        assert fs._derive_stage(by_key["espo-opp:O3"]) == FunnelStage.lost
        # contact without email keys on espo id
        assert "espo:C2" in by_key

    def test_empty_inputs_noop(self):
        people: dict = {}
        fs._apply_espo(people, [], [], [])
        assert people == {}

    def test_non_new_espo_status_raises_stage_to_nurtured(self):
        # The regression pin for the dead `_bump_stage` bug: an Espo lead in
        # any non-new status is being worked, so it is past the first-touch
        # drip cohort even when no local signal has fired yet.
        people: dict = {}
        fs._apply_espo(
            people,
            [{"id": "LW", "emailAddress": "worked@corp.example", "status": "In Process"}],
            [],
            [],
        )
        assert fs._derive_stage(people["email:worked@corp.example"]) == FunnelStage.lead_nurtured

    def test_new_espo_status_stays_lead_new(self):
        people: dict = {}
        fs._apply_espo(people, [{"id": "LN", "emailAddress": "fresh@corp.example", "status": "New"}], [], [])
        assert fs._derive_stage(people["email:fresh@corp.example"]) == FunnelStage.lead_new


class TestApplyPostgres:
    def test_full_signal_fold(self):
        lead = _lead(id=uuid.uuid4(), email="a@b.c", meta_data={"espo_lead_id": "ESP1", "utm_source": "nl"})
        sup_lead = _lead(id=uuid.uuid4(), email="sup@x.io", name="Suppressed Person")
        rid = uuid.uuid4()
        audit = SimpleNamespace(lead_id=lead.id, espo_lead_id=None, status="completed", completed_at=_NOW, created_at=_NOW)
        prop = SimpleNamespace(lead_id=lead.id, espo_lead_id=None, recipient_email=None, status="sent", sent_at=_NOW, created_at=_NOW)
        proj = SimpleNamespace(lead_id=lead.id, espo_lead_id=None, client_email=None, created_at=_NOW)
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                local_leads=[lead, sup_lead],
                suppressions={"sup@x.io"},
                recipients=[
                    ("a@b.c", "sent", _NOW, lead.id, "drip"),
                    ("a@b.c", "sent", _NOW, lead.id, "survey"),
                    ("new@x.io", "failed", _NOW, None, "drip"),
                    (None, "sent", _NOW, uuid.uuid4(), "drip"),  # no resolvable key → skipped
                    ("b@b.c", "unsubscribed", _NOW, None, "drip"),
                    ("c@b.c", "skipped_suppressed", _NOW, None, "drip"),
                    ("test-e2e@x.io", "sent", _NOW, None, "drip"),
                ],
                surveys=[(rid, None, _NOW), (uuid.uuid4(), lead.id, _NOW)],
                audits=[audit],
                proposals=[prop],
                projects=[proj],
                recipient_emails={rid: "a@b.c"},
            ),
        )
        p = people["email:a@b.c"]
        assert p.local_lead_id == lead.id and p.espo_lead_id == "ESP1"
        assert p.suppressed is False
        assert p.sent_count == 2 and p.failed_count == 0
        assert p.survey_count == 2  # recipient_id + lead_id paths
        assert p.has_audit and p.audit_completed and p.has_proposal_sent and p.has_project
        assert fs._derive_stage(p) == FunnelStage.won
        assert "survey" in p.meta["lanes"] and "drip" in p.meta["lanes"]
        # recipients-only person created by email
        assert "email:new@x.io" in people and people["email:new@x.io"].failed_count == 1
        assert "email:b@b.c" in people and people["email:b@b.c"].unsub_count == 1
        assert "email:c@b.c" in people and people["email:c@b.c"].suppressed is True
        assert people["email:test-e2e@x.io"].is_test is True
        # suppression list marks the lead's person suppressed → derives lost
        assert people["email:sup@x.io"].suppressed is True
        assert fs._derive_stage(people["email:sup@x.io"]) == FunnelStage.lost

    def test_minimal_inputs(self):
        people: dict = {}
        fs._apply_postgres(people, _pg_bundle(local_leads=[_lead(email=None, meta_data={"linkedin_url": "li:me"})]))
        assert len(people) == 1
        p = next(iter(people.values()))
        assert p.person_key == "handle:li:me" and p.linkedin_handle == "li:me"


class TestInboundSignalFolds:
    """The widened engaged triggers — site form submits, WhatsApp inbound,
    and DM threads — promote lead_nurtured without a survey response."""

    def test_site_intent_creates_person_and_engages(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                site_intents=[
                    ({"email": "Form@Corp.example"}, "contact_submit", _NOW),
                    ({"email": "form@corp.example"}, "newsletter_submit", _NOW + timedelta(hours=1)),
                ]
            ),
        )
        p = people["email:form@corp.example"]
        assert p.email == "form@corp.example" and p.has_email is True
        assert p.site_intent_count == 2 and p.touch_count == 2
        assert p.last_inbound_at == _NOW + timedelta(hours=1)
        assert fs._derive_stage(p) == FunnelStage.engaged

    def test_site_intent_skips_bad_rows_and_flags_test(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                site_intents=[
                    (None, "click", _NOW),  # non-dict payload
                    ({"no_email": True}, "click", _NOW),  # no email key
                    ({"email": "e2e-deep@example.invalid"}, "contact_submit", _NOW),
                    ({"email": "notime@x.io"}, "contact_submit", None),  # no occurred_at
                ]
            ),
        )
        assert len(people) == 2
        assert people["email:e2e-deep@example.invalid"].is_test is True
        p = people["email:notime@x.io"]
        assert p.site_intent_count == 1 and p.last_inbound_at is None and p.touch_count == 1
        assert fs._derive_stage(p) == FunnelStage.engaged

    def test_wa_inbound_matches_exact_and_country_prefixed_phones(self):
        people: dict = {}
        fs._merge_person(people, "email:a@b.c", phone="+30 697 111 2222")
        fs._merge_person(people, "email:c@d.e", phone="6973334444")
        fs._apply_postgres(
            people,
            _pg_bundle(
                wa_inbound=[
                    ("+30 697-111-2222", "Person A", _NOW),  # exact digits
                    ("306973334444", "Person C", _NOW),  # 12 digits → last-10 match
                    ("99999999", "Ghost", _NOW),  # no person → new phone-keyed person
                ]
            ),
        )
        pa = people["email:a@b.c"]
        assert pa.inbound_msg_count == 1 and pa.last_inbound_at == _NOW
        assert fs._derive_stage(pa) == FunnelStage.engaged
        assert people["email:c@d.e"].inbound_msg_count == 1
        # unmatched sender now projects as a phone-keyed engaged person —
        # an inbound WhatsApp message is the strongest engagement signal
        ghost = people["handle:whatsapp:99999999"]
        assert ghost.inbound_msg_count == 1 and ghost.display_name == "Ghost"
        assert fs._derive_stage(ghost) == FunnelStage.engaged
        assert len(people) == 3

    def test_inbox_threads_unique_name_match_dedup_and_fallbacks(self):
        people: dict = {}
        fs._merge_person(people, "email:sofia@x.io", display_name="Sofia Nikolaidou")
        fs._merge_person(people, "email:a@x.io", display_name="Shared Name")
        fs._merge_person(people, "email:b@x.io", display_name="Shared Name")
        fs._apply_postgres(
            people,
            _pg_bundle(
                inbox_threads=[
                    ("messenger", "t1", "Sofia Nikolaidou", "2026-12-01 10:00:00", _NOW),
                    ("messenger", "t1", "Sofia Nikolaidou", "2026-12-02 10:00:00", _NOW),  # same thread → deduped
                    ("messenger", "t2", "shared name", None, _NOW),  # ambiguous → skipped
                    ("instagram", "t3", "Unknown Person", None, _NOW),  # no match → thread-keyed person
                    ("whatsapp", None, "Sofia Nikolaidou", "2026-12-03 10:00:00", _NOW),  # no thread_id → tkey by name
                ]
            ),
        )
        sofia = people["email:sofia@x.io"]
        assert sofia.inbound_msg_count == 2  # t1 once + whatsapp-name thread
        assert sofia.last_inbound_at == fs._parse_dt("2026-12-03 10:00:00")
        assert fs._derive_stage(sofia) == FunnelStage.engaged
        assert people["email:a@x.io"].inbound_msg_count == 0
        unknown = people["handle:instagram:dm:t3"]
        assert unknown.display_name == "Unknown Person"
        assert unknown.inbound_msg_count == 1
        assert fs._derive_stage(unknown) == FunnelStage.engaged

    def test_inbox_threads_fall_back_to_captured_at(self):
        people: dict = {}
        fs._merge_person(people, "email:x@x.io", display_name="Solo Name")
        fs._apply_postgres(
            people,
            _pg_bundle(inbox_threads=[("messenger", "t9", "Solo Name", None, _NOW)]),
        )
        p = people["email:x@x.io"]
        assert p.inbound_msg_count == 1 and p.last_inbound_at == _NOW


class TestEngagementCandidateFold:
    """engagement_candidates → funnel persons — the social engagement →
    funnel sync. Niche authors project as audience; 1st-degree connections
    bump to lead_new and become LinkedIn-reachable when a slug is known."""

    def _cand(self, platform="linkedin", handle="Jane Prospect", name=None, is_conn=False, tier="medium", meta=None, posted=None):
        return (platform, handle, name or handle, posted or _NOW, is_conn, True, tier, meta or {})

    def test_candidate_projects_audience_person(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(engagement_candidates=[self._cand(platform="twitter", handle="@nichedev")]),
        )
        p = people["handle:twitter:@nichedev"]
        assert p.engagement_count == 1 and p.touch_count == 1
        assert "engagement" in p.meta["lanes"]
        assert fs._derive_stage(p) == FunnelStage.audience

    def test_posts_by_same_author_merge_into_one_person(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                engagement_candidates=[
                    self._cand(handle="Jane Prospect", posted=_NOW - timedelta(days=2)),
                    self._cand(handle="jane prospect", posted=_NOW),
                ]
            ),
        )
        keyed = [k for k in people if "jane" in k]
        assert len(keyed) == 1
        p = people[keyed[0]]
        assert p.engagement_count == 1  # one orbit touch per author
        assert p.meta["engagement_orbit"]["linkedin"]["posts"] == 2

    def test_linkedin_connection_bumps_lead_new_and_reachable(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                engagement_candidates=[
                    self._cand(is_conn=True, meta={"prospect_handle": "jane-prospect"}),
                ]
            ),
        )
        p = people["handle:linkedin:jane-prospect"]
        assert fs._derive_stage(p) == FunnelStage.lead_new
        assert p.linkedin_handle == "jane-prospect"
        fin = fs._finalize(p, uuid.uuid4())
        assert fin["linkedin_reachable"] is True

    def test_display_name_only_candidate_not_linkedin_reachable(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(engagement_candidates=[self._cand(is_conn=True)]),  # no slug in meta
        )
        p = people["handle:linkedin:jane prospect"]
        assert fs._derive_stage(p) == FunnelStage.audience  # display names can't drive automation
        fin = fs._finalize(p, uuid.uuid4())
        assert fin["linkedin_reachable"] is False

    def test_candidate_with_blank_handle_skipped(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(engagement_candidates=[("linkedin", "  ", "Jane Prospect", _NOW, False, True, "medium", {})]),
        )
        assert not people

    def test_candidate_first_seen_tracks_earliest_post(self):
        # Rows arrive out of order — first_seen must be the earliest post.
        people: dict = {}
        earlier = _NOW - timedelta(days=5)
        fs._apply_postgres(
            people,
            _pg_bundle(
                engagement_candidates=[
                    self._cand(handle="Jane Prospect", posted=_NOW),
                    self._cand(handle="jane prospect", posted=earlier),
                ]
            ),
        )
        p = people["handle:linkedin:jane prospect"]
        assert p.first_seen_at == earlier

    def test_wa_inbound_sender_without_digits_skipped(self):
        people: dict = {}
        fs._apply_postgres(people, _pg_bundle(wa_inbound=[("not-a-phone", "Name", _NOW)]))
        assert not people

    def test_inbox_unknown_sender_matching_own_account_skipped(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                inbox_threads=[("instagram", "t5", "cloudless.gr", None, _NOW)],
                own_handles={"instagram": {"cloudless.gr", "cloudlessgr"}},
            ),
        )
        assert not people

    def test_inbox_unknown_sender_whitespace_thread_skipped(self):
        # thread_id truthy-but-blank normalizes to nothing — without a
        # thread part there is no stable key to project the sender under.
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(inbox_threads=[("instagram", "   ", "Total Stranger", None, _NOW)]),
        )
        assert not people

    def test_slug_matches_existing_person_enriches_instead_of_duplicating(self):
        people: dict = {}
        fs._merge_person(people, "email:jane@corp.example", linkedin_handle="https://www.linkedin.com/in/jane-prospect/")
        fs._apply_postgres(
            people,
            _pg_bundle(
                engagement_candidates=[
                    self._cand(is_conn=True, meta={"prospect_handle": "jane-prospect"}),
                ]
            ),
        )
        assert "handle:linkedin:jane-prospect" not in people
        p = people["email:jane@corp.example"]
        assert p.engagement_count == 1 and "engagement" in p.meta["lanes"]

    def test_own_account_handles_excluded(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(
                engagement_candidates=[
                    self._cand(platform="instagram", handle="cloudless.gr"),
                    self._cand(platform="instagram", handle="realprospect"),
                ],
                own_handles={"instagram": {"cloudless.gr"}},
            ),
        )
        assert not any("cloudless" in k for k in people)
        assert "handle:instagram:realprospect" in people

    def test_test_flagged_names_marked(self):
        people: dict = {}
        fs._apply_postgres(
            people,
            _pg_bundle(engagement_candidates=[self._cand(platform="tiktok", handle="test-account", name="test acc")]),
        )
        assert people["handle:tiktok:test-account"].is_test is True



class TestPersonKeysFor:
    def test_resolves_by_lead_espo_email_and_dedupes(self):
        people = {}
        fs._merge_person(people, "email:a@b.c", local_lead_id=uuid.uuid4(), espo_lead_id="E1")
        fs._merge_person(people, "email:z@z.z", local_lead_id=uuid.uuid4())
        keys = fs._person_keys_for(
            p=people,
            lead_id=next(p.local_lead_id for p in people.values() if p.espo_lead_id == "E1"),
            espo_lead_id="E1",
            email="a@b.c",
        )
        assert keys == ["email:a@b.c"]
        assert fs._person_keys_for(p=people, lead_id=None, espo_lead_id=None, email="nobody@x.io") == []


class TestOwnerEmails:
    def test_reads_settings(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "SOCIAL_ADMIN_EMAIL", "Admin@Cloudless.gr", raising=False)
        monkeypatch.setattr(settings, "SMTP_USER", "smtp@cloudless.gr", raising=False)
        assert fs._owner_emails() == {"admin@cloudless.gr", "smtp@cloudless.gr"}


class TestWriteStageSnapshot:
    @pytest.mark.asyncio
    async def test_writes_all_stages_no_prev(self):
        db = _SeqDB(
            [
                [
                    ("audience", 0),
                    ("lead_new", 4),
                    ("lead_nurtured", 2),
                    ("engaged", 1),
                    ("audit_done", 1),
                    ("proposal_sent", 0),
                    ("consult_booked", 0),
                    (FunnelStage.won, 1),
                    ("lost", 2),
                ],  # stage_counts — mixed str/enum
                [],  # prev_rows empty → skips latest-day lookups
            ]
        )
        out = await fs.write_stage_snapshot(db, uuid.uuid4(), date(2026, 12, 1))
        assert out == {"stages": len(fs._STAGE_ORDER), "date": "2026-12-01"}

    @pytest.mark.asyncio
    async def test_prev_day_counts_loaded(self):
        tid = uuid.uuid4()
        db = _SeqDB(
            [
                [("lead_new", 3)],  # stage_counts
                date(2026, 11, 30),  # latest snapshot day scalar
                [("lead_new", 2)],  # prev stage counts
            ]
        )
        out = await fs.write_stage_snapshot(db, tid, date(2026, 12, 1))
        assert out["stages"] == len(fs._STAGE_ORDER)


class TestRebuild:
    @pytest.mark.asyncio
    async def test_rebuild_end_to_end(self, monkeypatch):
        tid = uuid.uuid4()
        lead = _lead(email="real@corp.example")

        async def fake_espo():
            return (
                [{"id": "L1", "name": "Espo Lead", "emailAddress": "espo@x.io", "status": "New"}],
                [],
                [],
            )

        async def fake_snapshot(db, team_id, day):
            return {"stages": 9, "date": day.isoformat()}

        monkeypatch.setattr(fs, "_collect_espo", fake_espo)
        monkeypatch.setattr(fs, "write_stage_snapshot", fake_snapshot)

        # _primary_team_id (.first) then the 8 _collect_postgres reads, the
        # prior-stage lookup, then the upsert.
        db = _SeqDB(
            [
                [(tid, 3)],
                [lead],
                [("real@corp.example", "sent", _NOW, lead.id, "drip")],
                [],
                [],
                [],
                [],
                [],
                [],
                [],  # prior stage/entered lookup — no existing rows
                None,  # pg_insert execute
            ]
        )
        out = await fs.rebuild(session_factory=lambda: _Ctx(db))
        assert out["team_id"] == str(tid)
        assert out["persons"] == 2  # espo lead + local lead
        assert out["espo"]["leads"] == 1
        assert out["snapshot"] == {"stages": 9, "date": date.today().isoformat()}
        assert db.committed == 1
        stages = out["by_stage"]
        assert stages.get("lead_new") == 1 and stages.get("lead_nurtured") == 1

    @pytest.mark.asyncio
    async def test_rebuild_empty_people_skips_upsert(self, monkeypatch):
        tid = uuid.uuid4()

        async def fake_espo():
            return ([], [], [])

        async def fake_snapshot(db, team_id, day):
            return {"stages": 9, "date": day.isoformat()}

        monkeypatch.setattr(fs, "_collect_espo", fake_espo)
        monkeypatch.setattr(fs, "write_stage_snapshot", fake_snapshot)

        # explicit team_id skips _primary_team_id; 8 empty pg reads + the
        # prior-stage lookup, no upsert (no people)
        db = _SeqDB([[], [], [], [], [], [], [], [], []])
        out = await fs.rebuild(session_factory=lambda: _Ctx(db), team_id=tid)
        assert out["persons"] == 0 and out["by_stage"] == {}
        assert db.committed == 1


class TestNextNurtureDue:
    """_next_nurture_due mirrors nurture_sequence's day-offset cadence."""

    def test_non_sequence_form_returns_none(self):
        assert fs._next_nurture_due(_lead(meta_data={"form": "other"})) is None
        assert fs._next_nurture_due(_lead(meta_data={})) is None

    def test_opted_out_returns_none(self):
        assert fs._next_nurture_due(_lead(meta_data={"form": "newsletter", "unsubscribed": True})) is None
        assert fs._next_nurture_due(_lead(meta_data={"form": "newsletter", "nurture_opted_out": True})) is None

    def test_nurture_due_from_created_at(self):
        created = _NOW - timedelta(days=1)
        due = fs._next_nurture_due(_lead(meta_data={"form": "newsletter"}, created_at=created))
        assert due == created + timedelta(days=2)  # STEPS[0].day == 2

    def test_done_stamp_advances_to_next_step(self):
        created = _NOW - timedelta(days=10)
        due = fs._next_nurture_due(_lead(meta_data={"form": "newsletter", "nurture_step": 1}, created_at=created))
        assert due == created + timedelta(days=4)  # STEPS[1].day == 4

    def test_finished_ladder_is_due_now(self):
        lead = _lead(meta_data={"form": "newsletter", "nurture_step": 99}, created_at=_NOW - timedelta(days=30))
        due = fs._next_nurture_due(lead)
        assert due is not None and abs((due - datetime.now(UTC)).total_seconds()) < 60

    def test_quiet_lane_uses_quiet_lead_at(self):
        base = _NOW - timedelta(days=2)
        lead = _lead(meta_data={"quiet_lead": True, "quiet_lead_at": base.isoformat(), "quiet_step": 0})
        assert fs._next_nurture_due(lead) == base + timedelta(days=1)  # QUIET_STEPS[0].day == 1

    def test_quiet_finished_returns_none(self):
        lead = _lead(meta_data={"quiet_lead": True, "quiet_step": 99})
        assert fs._next_nurture_due(lead) is None

    def test_audit_request_form_enters_quiet_lane(self):
        created = _NOW - timedelta(hours=1)
        due = fs._next_nurture_due(_lead(meta_data={"form": "audit-request"}, created_at=created))
        assert due == created + timedelta(days=1)

    def test_bad_step_stamp_treated_as_zero(self):
        created = _NOW - timedelta(hours=1)
        due = fs._next_nurture_due(_lead(meta_data={"form": "newsletter", "nurture_step": "junk"}, created_at=created))
        assert due == created + timedelta(days=2)
        due = fs._next_nurture_due(_lead(meta_data={"form": "newsletter", "nurture_step": [1]}, created_at=created))
        assert due == created + timedelta(days=2)


class TestStageEnteredAt:
    @pytest.mark.asyncio
    async def test_stage_entered_at_only_moves_on_transition(self, monkeypatch):
        tid = uuid.uuid4()
        lead_a = _lead(id=uuid.uuid4(), email="a@x.io")
        lead_b = _lead(id=uuid.uuid4(), email="b@x.io")
        old_same = _NOW - timedelta(days=30)
        old_other = _NOW - timedelta(days=20)

        async def fake_espo():
            return ([], [], [])

        async def fake_snapshot(db, team_id, day):
            return {"stages": 9, "date": day.isoformat()}

        monkeypatch.setattr(fs, "_collect_espo", fake_espo)
        monkeypatch.setattr(fs, "write_stage_snapshot", fake_snapshot)

        class _RecDB(_SeqDB):
            def __init__(self, results):
                super().__init__(results)
                self.stmts = []

            async def execute(self, stmt, *a, **k):
                self.stmts.append(stmt)
                return await super().execute(stmt, *a, **k)

        # lead_a: sent recipient → lead_nurtured, prior stage matches → keeps old stamp.
        # lead_b: no signals → lead_new, prior was audience → transition → restamped.
        db = _RecDB(
            [
                [lead_a, lead_b],
                [("a@x.io", "sent", _NOW, lead_a.id, "drip")],
                [],
                [],
                [],
                [],
                [],
                [],
                [],  # site_intents
                [],  # wa_inbound
                [],  # inbox_threads
                [],  # engagement_candidates
                [],  # own_handles
                [
                    ("email:a@x.io", FunnelStage.lead_nurtured, old_same),
                    ("email:b@x.io", "audience", old_other),
                ],
                None,  # pg_insert execute
            ]
        )
        await fs.rebuild(session_factory=lambda: _Ctx(db), team_id=tid)

        insert_stmt = db.stmts[-1]
        params = insert_stmt.compile().params
        assert params["stage_entered_at_m0"] == old_same
        assert params["stage_entered_at_m1"] > old_other
