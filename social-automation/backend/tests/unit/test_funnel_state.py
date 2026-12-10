"""Unit tests for the funnel_state projection — pure derivation logic only.

DB/EspoCRM collection is exercised by the live backfill; here we pin the
deterministic stage rules and identity resolution that the funnel brain
will depend on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.models.funnel_state import FunnelScoreTier, FunnelStage
from app.services.funnel_state import (
    _derive_stage,
    _email_status,
    _finalize,
    _is_reserved_or_test,
    _norm_email,
    _parse_dt,
    _Person,
    _person_key,
    _score_tier,
)


def _person(**kw) -> _Person:
    p = _Person(kw.pop("person_key", "email:x@y.z"))
    p._stage = FunnelStage.audience  # noqa: SLF001
    for k, v in kw.items():
        setattr(p, k, v)
    return p


class TestPersonKey:
    def test_email_wins_over_espo(self):
        assert _person_key(email="a@b.c", espo_lead_id="L1", handle="h") == "email:a@b.c"

    def test_espo_when_no_email(self):
        assert _person_key(email=None, espo_lead_id="L1", handle="h") == "espo:L1"

    def test_handle_last_resort(self):
        assert _person_key(email=None, espo_lead_id=None, handle="li:foo") == "handle:li:foo"

    def test_unknown_handle(self):
        assert _person_key(email=None, espo_lead_id=None, handle=None) == "handle:unknown"


class TestParseAndNorm:
    def test_norm_email_lowercases(self):
        assert _norm_email("  Foo@Bar.COM ") == "foo@bar.com"
        assert _norm_email("") is None
        assert _norm_email(None) is None

    def test_parse_dt_espo_format(self):
        dt = _parse_dt("2026-01-02 03:04:05")
        assert dt == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    def test_parse_dt_passthrough(self):
        now = datetime.now(UTC)
        assert _parse_dt(now) is now
        assert _parse_dt(None) is None
        assert _parse_dt("garbage") is None


class TestReservedTest:
    def test_reserved_domain_flagged(self):
        assert _is_reserved_or_test("e2e@example.invalid")
        assert _is_reserved_or_test("x@example.com")
        assert not _is_reserved_or_test("real@company.gr")

    def test_e2e_name_flagged(self):
        assert _is_reserved_or_test("a@b.co", name="E2E survey bot")
        assert not _is_reserved_or_test("a@b.co", name="Maria Papadopoulos")


class TestStageDerivation:
    def test_bare_espo_lead_is_new(self):
        p = _person(espo_lead_id="L1")
        assert _derive_stage(p) == FunnelStage.lead_new

    def test_bare_email_only_is_new(self):
        p = _person(email="a@b.c")
        assert _derive_stage(p) == FunnelStage.lead_new

    def test_sent_mail_is_nurtured(self):
        p = _person(email="a@b.c", sent_count=2)
        assert _derive_stage(p) == FunnelStage.lead_nurtured

    def test_survey_response_is_engaged(self):
        p = _person(email="a@b.c", survey_count=1)
        assert _derive_stage(p) == FunnelStage.engaged

    def test_inbound_is_engaged(self):
        p = _person(email="a@b.c", last_inbound_at=datetime.now(UTC))
        assert _derive_stage(p) == FunnelStage.engaged

    def test_completed_audit_beats_nurture(self):
        p = _person(email="a@b.c", sent_count=5, audit_completed=True)
        assert _derive_stage(p) == FunnelStage.audit_done

    def test_proposal_sent_beats_audit(self):
        p = _person(email="a@b.c", audit_completed=True, has_proposal_sent=True)
        assert _derive_stage(p) == FunnelStage.proposal_sent

    def test_consult_stage(self):
        p = _person(email="a@b.c", espo_opp_id="O1", espo_opp_stage="appointmentscheduled")
        assert _derive_stage(p) == FunnelStage.consult_booked

    def test_won_opp(self):
        p = _person(email="a@b.c", espo_opp_id="O1", espo_opp_stage="Closed Won")
        assert _derive_stage(p) == FunnelStage.won

    def test_lost_opp(self):
        p = _person(email="a@b.c", espo_opp_id="O1", espo_opp_stage="Closed Lost")
        assert _derive_stage(p) == FunnelStage.lost

    def test_dead_lead_is_lost(self):
        p = _person(espo_lead_id="L1", espo_status="Dead")
        assert _derive_stage(p) == FunnelStage.lost

    def test_project_is_won(self):
        p = _person(email="a@b.c", has_project=True)
        assert _derive_stage(p) == FunnelStage.won

    def test_handle_only_without_identity_is_audience(self):
        p = _person(person_key="handle:twitter:@someone")
        assert _derive_stage(p) == FunnelStage.audience

    def test_handle_only_with_linkedin_slug_is_lead_new(self):
        # A resolvable LinkedIn identity is reachable by the human-paced
        # connect/DM lane — the same class as the connections.csv harvest
        # leads the funnel already treats as lead_new + linkedin_reachable.
        p = _person(person_key="handle:linkedin:jane-prospect", linkedin_handle="jane-prospect")
        assert _derive_stage(p) == FunnelStage.lead_new

    def test_stage_floor_raises_base_within_nonterminal_progression(self):
        # _bump_stage captures intent the raw signals can't — the accumulator
        # is a floor: an Espo lead being worked (non-new status) is past
        # first-touch even before any local signal fires.
        p = _person(espo_lead_id="L1")
        p._stage = FunnelStage.lead_nurtured  # as _bump_stage leaves it
        assert _derive_stage(p) == FunnelStage.lead_nurtured

    def test_stage_floor_never_lowers_or_overrides_hard_signals(self):
        p = _person(email="a@b.c", has_proposal_sent=True)
        p._stage = FunnelStage.lead_nurtured
        assert _derive_stage(p) == FunnelStage.proposal_sent

    def test_terminal_floor_ignored(self):
        # won/lost truth comes from hard signals only — a stale or speculative
        # terminal bump must not manufacture a won/lost person.
        p = _person(email="a@b.c")
        p._stage = FunnelStage.won
        assert _derive_stage(p) == FunnelStage.lead_new
        p._stage = FunnelStage.lost
        assert _derive_stage(p) == FunnelStage.lead_new

    def test_terminal_hard_signal_still_dominates(self):
        p = _person(espo_lead_id="L1", espo_status="Dead")
        p._stage = FunnelStage.lead_nurtured
        assert _derive_stage(p) == FunnelStage.lost


class TestScoreTier:
    def test_new_lead_without_signals_is_cold(self):
        p = _person(email="a@b.c")
        assert _score_tier(p, _derive_stage(p)) == FunnelScoreTier.cold

    def test_nurtured_contact_is_warm(self):
        p = _person(email="a@b.c", sent_count=2)
        assert _score_tier(p, _derive_stage(p)) == FunnelScoreTier.warm

    def test_recent_inbound_is_hot(self):
        p = _person(email="a@b.c", sent_count=1, last_inbound_at=datetime.now(UTC))
        assert _score_tier(p, _derive_stage(p)) == FunnelScoreTier.hot

    def test_audit_done_is_hot(self):
        p = _person(email="a@b.c", audit_completed=True)
        assert _score_tier(p, _derive_stage(p)) == FunnelScoreTier.hot

    def test_lost_and_test_are_cold(self):
        lost = _person(espo_lead_id="L1", espo_status="Dead")
        test = _person(email="e2e@example.invalid", is_test=True, sent_count=3)
        assert _score_tier(lost, _derive_stage(lost)) == FunnelScoreTier.cold
        assert _score_tier(test, _derive_stage(test)) == FunnelScoreTier.cold

    def test_finalize_writes_score_tier(self):
        p = _person(email="a@b.c", sent_count=1)
        row = _finalize(p, uuid.uuid4())
        assert row["score_tier"] == FunnelScoreTier.warm.value

    def test_stale_inbound_gets_smaller_recency_boost(self):
        # 31-90d inbound is +10 (not +20): engaged 50 + 10 = 60 → warm
        p = _person(last_inbound_at=datetime.now(UTC) - timedelta(days=60))
        assert _score_tier(p, FunnelStage.engaged) == FunnelScoreTier.warm

    def test_fresh_inbound_gets_full_recency_boost(self):
        # <=30d inbound is +20: engaged 50 + 20 = 70 → hot
        p = _person(last_inbound_at=datetime.now(UTC) - timedelta(days=10))
        assert _score_tier(p, FunnelStage.engaged) == FunnelScoreTier.hot

    def test_three_or_more_touches_gets_bigger_boost(self):
        # touch>=3 is +10: engaged 50 + 10 + email 5 = 65 → hot
        many = _person(email="a@b.c", sent_count=3)
        # touch 1-2 is +5: engaged 50 + 5 + email 5 = 60 → warm
        few = _person(email="a@b.c", sent_count=1)
        assert _score_tier(many, FunnelStage.engaged) == FunnelScoreTier.hot
        assert _score_tier(few, FunnelStage.engaged) == FunnelScoreTier.warm

    def test_linkedin_or_espo_identity_boosts_score(self):
        # +5 alternate-channel identity: lead_nurtured 30 + 5 = 35 → warm
        li = _person(linkedin_handle="li:x")
        espo = _person(espo_lead_id="L1")
        assert _score_tier(li, FunnelStage.lead_nurtured) == FunnelScoreTier.warm
        assert _score_tier(espo, FunnelStage.lead_nurtured) == FunnelScoreTier.warm
        assert _score_tier(_person(), FunnelStage.lead_nurtured) == FunnelScoreTier.cold

    def test_survey_response_boosts_score(self):
        # survey counts as a touch AND +5: engaged 50 + 5 + email 5 + 5 = 65 → hot
        p = _person(email="a@b.c", survey_count=1)
        assert _score_tier(p, FunnelStage.engaged) == FunnelScoreTier.hot


class TestEmailStatus:
    def test_ok_after_send(self):
        assert _email_status(_person(sent_count=1)) == "ok"  # type: ignore[comparison-overlap]

    def test_unsub_when_suppressed(self):
        p = _person(sent_count=3)
        p.suppressed = True
        assert _email_status(p) is not None
        assert _email_status(p).value == "unsub"  # type: ignore[union-attr]

    def test_bounced_when_only_failures(self):
        p = _person(failed_count=2)
        assert _email_status(p).value == "bounced"  # type: ignore[union-attr]

    def test_none_without_sends(self):
        assert _email_status(_person()) is None


class TestFinalize:
    def test_row_shape(self):
        team = uuid.uuid4()
        p = _person(person_key="email:a@b.c", email="a@b.c", sent_count=2, espo_lead_id="L1", display_name="A B")
        p.touch(datetime(2026, 1, 1, tzinfo=UTC), "email")
        row = _finalize(p, team)
        assert row["team_id"] == team
        assert row["person_key"] == "email:a@b.c"
        assert row["stage"] == FunnelStage.lead_nurtured.value
        assert row["has_email"] is True
        assert row["touch_count"] == 2
        assert row["nurture_lane"] == "drip" or row["nurture_lane"] == "none"
        assert row["is_test"] is False

    def test_test_flag_surfaces(self):
        p = _person(email="e2e@example.com", is_test=True)
        row = _finalize(p, uuid.uuid4())
        assert row["is_test"] is True

    def test_dnc_on_unsub(self):
        p = _person(email="a@b.c", unsub_count=1)
        p.suppressed = True
        row = _finalize(p, uuid.uuid4())
        assert row["do_not_contact"] is True
        assert row["marketing_ok"] is False
