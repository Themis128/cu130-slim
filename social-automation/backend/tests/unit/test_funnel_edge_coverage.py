"""Edge-branch coverage for the funnel projection + brain + decision API.

Targets the residual uncovered lines reported by the coverage gate after
test_funnel_brain*.py / test_funnel_state_cov.py / test_funnel_decision_api.py:
_days_old edges, audit_stuck cohort, decide() dispatch cap, HMAC token
malformed/expired paths, empty approval markup, resolve_decision guards,
_decision_outcome no-dispatcher fallback, alert-failure swallow, espo
contact-pull failure, opp stage→engaged, survey/audit skips, owner-email
config failure, and the api/funnel.py 4xx guards.
"""

from __future__ import annotations

import sys
import types
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import funnel as funnel_api
from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus, FunnelStage
from app.services import funnel_brain as fb
from app.services import funnel_state as fs
from app.services.funnel_brain import (
    MAX_DISPATCHES,
    BrainDecision,
    FunnelCohort,
    FunnelSnapshot,
    _decision_outcome,
    approval_markup,
    decide,
    resolve_decision,
    verify_decision_action_token,
)

_NOW = datetime.now(UTC)


# ── funnel_brain helpers ──────────────────────────────────────────────


class TestDaysOld:
    def test_none_and_naive(self):
        assert fb._days_old(None) == 0.0
        naive = datetime(2026, 12, 1, 12, 0, 0)  # tzinfo None → UTC assumed
        assert fb._days_old(naive) >= 0.0


class _Res:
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
        return self.scalar()


class _SeqDB:
    def __init__(self, results=()):
        self._q = list(results)
        self.added = []
        self.flushed = 0

    async def execute(self, stmt, *a, **k):
        return _Res(self._q.pop(0) if self._q else None)

    def add(self, obj):
        self.added.append(obj)

    async def get(self, model, pk):
        return getattr(self, "_get_row", None)

    async def flush(self):
        self.flushed += 1


def _person(**kw):
    base = dict(
        id=uuid.uuid4(),
        first_seen_at=_NOW - timedelta(days=10),
        has_email=True,
        linkedin_reachable=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _collect_results(**over):
    """Ordered canned results for collect()'s db.execute calls (same shape
    as test_funnel_brain_cov._collect_results)."""
    r = {
        "stage_counts": [("lead_new", 5)],
        "latest_day": None,
        "cohort_counts": [0, 0, 0, 0, 0, 0],
        "cohort_reachable": [0, 0, 0, 0, 0, 0],
        "cohort_rows": [[], [], [], [], [], []],
        "pending_stale": 0,
        "stuck_proposals": 0,
        "stuck_audits": 0,
        "last_send": None,
        "pending_any": 0,
        "bounced": 0,
        "posts_7d": 3,
        "persons_new": 0,
        "survey_responses": 0,
        "li_lane_stamps": 2,
    }
    r.update(over)
    results = [r["stage_counts"], r["latest_day"]]
    if r["latest_day"]:
        results.append(r.get("conv_rows", []))
    for i in range(6):
        results += [r["cohort_counts"][i], r["cohort_reachable"][i], r["cohort_rows"][i]]
    results += [
        r["li_lane_stamps"],
        r["pending_stale"],
        r["stuck_proposals"],
        r["stuck_audits"],
        r["last_send"],
        r["pending_any"],
        r["bounced"],
        r["posts_7d"],
        r["persons_new"],
        r["survey_responses"],
    ]
    return results


class TestCollectAuditStuck:
    @pytest.mark.asyncio
    async def test_nonzero_stuck_audits_creates_queue(self):
        db = _SeqDB(_collect_results(stuck_audits=2))
        snap = await fb.collect(db, uuid.uuid4())
        assert snap.queues["audit_stuck"].persons == 2


class TestDecideCaps:
    def test_more_queues_than_max_dispatches_drops_tail(self):
        """All 11 decision sites present → the 11th add() hits MAX_DISPATCHES."""
        queues = {
            key: FunnelCohort(key=key, persons=1, sample_ids=["p1"])
            for key in (
                "send_silence",
                "survey_pending",
                "unsub_bounce_spike",
                "proposal_stuck",
                "audit_stuck",
                "nurture_due",
                "drip_due",
                "booking_silent",
                "nurture_unenrolled",
                "won_lifecycle",
                "linkedin_only",
            )
        }
        snap = FunnelSnapshot(
            team_id=uuid.uuid4(),
            generated_at=_NOW,
            stage_counts={},
            stage_conv={},
            queues=queues,
            funnel_events_7d={},
        )
        decisions = decide(snap)
        assert len(decisions) == MAX_DISPATCHES  # 11th (linkedin_only) dropped
        assert all(d.cohort != "linkedin_only" for d in decisions)


class TestTokenEdges:
    def _signed(self, payload: bytes) -> str:
        import base64
        import hashlib
        import hmac

        raw = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        sig = base64.urlsafe_b64encode(hmac.new(fb._action_secret(), raw.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        return f"{raw}.{sig}"

    def test_malformed_json_payload(self):
        assert verify_decision_action_token(self._signed(b"not-json{")) is None

    def test_non_dict_and_bad_action(self):
        assert verify_decision_action_token(self._signed(b"[1,2,3]")) is None
        assert verify_decision_action_token(self._signed(b'{"act":"nuke","exp":9999999999}')) is None

    def test_non_integer_exp(self):
        tok = self._signed(b'{"act":"approve","exp":"soon"}')
        assert verify_decision_action_token(tok) is None

    def test_expired(self):
        tok = self._signed(b'{"act":"approve","exp":1}')
        assert verify_decision_action_token(tok) is None

    def test_approval_markup_empty(self):
        assert approval_markup([]) is None


class TestResolveGuards:
    @pytest.mark.asyncio
    async def test_bad_action_raises_valueerror(self):
        db = _SeqDB()
        with pytest.raises(ValueError, match="approve"):
            await resolve_decision(db, uuid.uuid4(), "maybe", actor="t")

    @pytest.mark.asyncio
    async def test_missing_row_raises_lookup(self):
        db = _SeqDB()
        db._get_row = None
        with pytest.raises(LookupError):
            await resolve_decision(db, uuid.uuid4(), "approve", actor="t")


class TestDecisionOutcomeEdges:
    def test_dispatch_enabled_kind_without_dispatcher(self):
        d = BrainDecision(kind="nurture_wave", cohort="nurture_due")
        out = _decision_outcome(d, True, {})
        assert out == {"mode": "observe", "note": "kind has no dispatcher"}


class _Team:
    def __init__(self):
        self.id = uuid.uuid4()


def _run_snap() -> FunnelSnapshot:
    return FunnelSnapshot(
        team_id=uuid.uuid4(),
        generated_at=_NOW,
        stage_counts={"lead_new": 2},
        stage_conv={},
        queues={
            "nurture_due": FunnelCohort(key="nurture_due", persons=3, sample_ids=["p1"], est_reachable=2, oldest_waiting_days=1.0),
            "proposal_stuck": FunnelCohort(key="proposal_stuck", persons=1),
        },
        funnel_events_7d={},
    )


class TestAlertFailureIsolated:
    @pytest.mark.asyncio
    async def test_telegram_alert_exception_does_not_break_sweep(self, monkeypatch):
        import app.services.company_brain as cb
        import app.services.slack_notifications as sn
        from app.core.config import settings

        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=_run_snap()))
        monkeypatch.setattr(settings, "FUNNEL_BRAIN_DISPATCH_ENABLED", False)
        monkeypatch.setattr(cb, "remember", AsyncMock())
        monkeypatch.setattr(sn, "send_telegram_alert", AsyncMock(side_effect=RuntimeError("tg down")))
        db = _SeqDB([[], []])
        out = await fb.run_for_team(db, _Team())
        assert out["status"] == "ok"


# ── funnel_state edges ────────────────────────────────────────────────


class TestEmailStatusEdges:
    def test_unsub_without_sends(self):
        p = fs._Person("email:x@x.io")
        p.unsub_count = 1
        assert fs._email_status(p) == fs.FunnelEmailStatus.unsub
        p.sent_count = 1
        assert fs._email_status(p) == fs.FunnelEmailStatus.ok

    def test_bounced_without_sends(self):
        p = fs._Person("email:y@y.io")
        p.failed_count = 2
        assert fs._email_status(p) == fs.FunnelEmailStatus.bounced

    def test_suppressed_wins(self):
        p = fs._Person("email:z@z.io")
        p.suppressed = True
        p.sent_count = 5
        assert fs._email_status(p) == fs.FunnelEmailStatus.unsub


class TestCollectEspoContactFailure:
    @pytest.mark.asyncio
    async def test_contact_pull_failure_returns_empty_contacts(self, monkeypatch):
        import app.services.espocrm_client as espo

        async def fake_list_all(entity, **kw):
            if entity == "Contact":
                raise RuntimeError("contact endpoint down")
            return []

        monkeypatch.setattr(espo, "configured", lambda: True)
        monkeypatch.setattr(espo, "list_all", fake_list_all)
        leads, opps, contacts = await fs._collect_espo()
        assert leads == [] and opps == [] and contacts == []


class TestMergePersonIntAdd:
    def test_int_field_with_missing_current_adds_from_zero(self):
        people: dict = {}
        fs._merge_person(people, "email:n@x.io")
        # custom_metric was never set → cur=None → int value adds onto default 0
        fs._merge_person(people, "email:n@x.io", custom_metric=4)
        assert people["email:n@x.io"].custom_metric == 4


class TestApplyEspoEngagedStage:
    def test_nonterminal_opp_stage_bumps_engaged(self):
        people: dict = {}
        fs._apply_espo(
            people,
            leads=[],
            contacts=[],
            opps=[{"id": "O9", "name": "Mid Opp", "stage": "Negotiation", "accountId": "", "createdAt": "2026-01-01 10:00:00"}],
        )
        p = people["espo-opp:O9"]
        assert p.espo_opp_stage == "Negotiation"
        assert fs._derive_stage(p) == FunnelStage.engaged


class TestApplyPostgresSkips:
    def test_survey_with_unresolvable_key_is_skipped(self):
        lead = SimpleNamespace(id=uuid.uuid4(), email="a@b.c", name="A", source="web", meta_data={}, created_at=_NOW)
        people: dict = {}
        fs._apply_postgres(
            people,
            {
                "local_leads": [lead],
                "recipients": [],
                "suppressions": set(),
                "surveys": [(uuid.uuid4(), uuid.uuid4(), _NOW)],  # unknown recipient + lead
                "audits": [],
                "proposals": [],
                "projects": [],
                "recipient_emails": {},
                "site_intents": [],
                "wa_inbound": [],
                "inbox_threads": [],
            },
        )
        p = people["email:a@b.c"]
        assert p.survey_count == 0

    def test_noncompleted_audit_bumps_lead_nurtured(self):
        lead = SimpleNamespace(id=uuid.uuid4(), email="au@b.c", name="Au", source="web", meta_data={}, created_at=_NOW)
        audit = SimpleNamespace(lead_id=lead.id, espo_lead_id=None, status="running", completed_at=None, created_at=_NOW)
        people: dict = {}
        fs._apply_postgres(
            people,
            {
                "local_leads": [lead],
                "recipients": [],
                "suppressions": set(),
                "surveys": [],
                "audits": [audit],
                "proposals": [],
                "projects": [],
                "recipient_emails": {},
                "site_intents": [],
                "wa_inbound": [],
                "inbox_threads": [],
            },
        )
        p = people["email:au@b.c"]
        assert p.has_audit and not p.audit_completed
        assert fs._derive_stage(p) == FunnelStage.lead_nurtured


class TestOwnerEmailsFailure:
    def test_config_import_failure_returns_empty_set(self, monkeypatch):
        fake = types.ModuleType("app.core.config")  # no `settings` attr → ImportError
        monkeypatch.setitem(sys.modules, "app.core.config", fake)
        assert fs._owner_emails() == set()


class TestUtcnow:
    def test_utcnow_returns_aware_datetime(self):
        from app.models.funnel_state import _utcnow

        assert _utcnow().tzinfo is not None


# ── api/funnel.py 4xx guards ──────────────────────────────────────────


class _ExecResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, *, team_id=None, row=None, rows=None):
        self.team_id = team_id if team_id is not None else uuid.uuid4()
        self.row = row
        self.rows = rows or []
        self.commits = 0

    async def scalar(self, _stmt):
        return self.team_id

    async def execute(self, _stmt):
        return _ExecResult(self.rows)

    async def get(self, _model, _id):
        return self.row

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1


def _user():
    return SimpleNamespace(id=uuid.uuid4())


class TestApiGuards:
    @pytest.mark.asyncio
    async def test_user_team_id_no_membership_403(self):
        db = _FakeDB(team_id=None)
        db.scalar = AsyncMock(return_value=None)
        with pytest.raises(HTTPException) as exc:
            await funnel_api._user_team_id(db, _user())
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_resolve_lookup_error_maps_404(self):
        db = _SeqDB()
        db._get_row = None
        with pytest.raises(HTTPException) as exc:
            await funnel_api._resolve(uuid.uuid4(), "approve", actor="t", db=db)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_reject_decision_row_missing_404(self):
        db = _FakeDB(row=None)
        with pytest.raises(HTTPException) as exc:
            await funnel_api.reject_decision(uuid.uuid4(), db=db, user=_user())
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_decision_action_token_bad_uuid_401(self):
        from app.services.funnel_brain import make_decision_action_token

        token = make_decision_action_token("not-a-uuid", "approve")
        with pytest.raises(HTTPException) as exc:
            await funnel_api.decision_action_token(token, db=_FakeDB())
        assert exc.value.status_code == 401


# ── telegram fd: callback + ntfy header + funnel_audit IO edges ───────


class _TGClient:
    def __init__(self, send_exc=None):
        self.answers = []
        self.sent = []
        self._send_exc = send_exc

    async def answer_callback_query(self, callback_id, text=None, show_alert=False):
        self.answers.append((callback_id, text))

    async def send_message(self, chat_id, text, **kw):
        if self._send_exc:
            raise self._send_exc
        self.sent.append((chat_id, text))


def _fd_callback(data: str, user_id: str = "7017840434") -> dict:
    return {
        "callback_id": "cb1",
        "data": data,
        "from_user_id": user_id,
        "chat_id": 555,
        "message_id": 42,
    }


def _fd_db(row):
    db = _SeqDB()
    db._get_row = row
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    return db


class TestTelegramFunnelCallback:
    @pytest.mark.asyncio
    async def test_bad_decision_uuid_rejected(self):
        from app.api.telegram import _handle_funnel_decision_callback

        client = _TGClient()
        response: dict = {}
        await _handle_funnel_decision_callback(_fd_db(None), SimpleNamespace(), client, _fd_callback("fd:not-a-uuid:a"), "fd:not-a-uuid:a", response)
        assert response["funnel_decision"] == "invalid"
        assert client.answers and "bad funnel action" in client.answers[0][1]

    @pytest.mark.asyncio
    async def test_non_owner_forbidden(self):
        from app.api.telegram import _handle_funnel_decision_callback

        client = _TGClient()
        response: dict = {}
        await _handle_funnel_decision_callback(
            _fd_db(None), SimpleNamespace(), client, _fd_callback(f"fd:{uuid.uuid4()}:a", user_id="999"), f"fd:{uuid.uuid4()}:a", response
        )
        assert response["funnel_decision"] == "forbidden"

    @pytest.mark.asyncio
    async def test_resolve_error_reports_on_button(self, monkeypatch):
        import app.services.funnel_brain as fbmod
        from app.api.telegram import _handle_funnel_decision_callback

        async def boom(*a, **k):
            raise RuntimeError("db exploded")

        monkeypatch.setattr(fbmod, "resolve_decision", boom)
        client = _TGClient()
        response: dict = {}
        did = uuid.uuid4()
        await _handle_funnel_decision_callback(_fd_db(None), SimpleNamespace(), client, _fd_callback(f"fd:{did}:r"), f"fd:{did}:r", response)
        assert response["funnel_decision"] == "error"
        assert "failed" in client.answers[0][1]

    @pytest.mark.asyncio
    async def test_success_confirm_send_failure_still_answers(self, monkeypatch):
        import app.services.funnel_brain as fbmod
        from app.api.telegram import _handle_funnel_decision_callback

        row = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=datetime.now(UTC).date(),
            kind="human_gate",
            target_ref="proposal_stuck",
            status=FunnelDecisionStatus.done,
            outcome={"mode": "acknowledged"},
        )

        async def fake_resolve(db, decision_id, action, *, actor, note=None):
            return row

        monkeypatch.setattr(fbmod, "resolve_decision", fake_resolve)
        client = _TGClient(send_exc=RuntimeError("send failed"))
        response: dict = {}
        did = uuid.uuid4()
        await _handle_funnel_decision_callback(_fd_db(row), SimpleNamespace(), client, _fd_callback(f"fd:{did}:a"), f"fd:{did}:a", response)
        assert response["funnel_decision"] == "done"
        assert client.answers  # toast still confirms the tap


class TestNtfyActionsHeaderEdges:
    def test_method_headers_body_extras(self):
        from app.services.slack_notifications import _ntfy_actions_header

        header = _ntfy_actions_header(
            [
                {
                    "action": "http",
                    "label": "Approve it",
                    "url": "https://x.example/a",
                    "method": "POST",
                    "headers": {"Authorization": "Bearer t"},
                    "body": "hi",
                    "clear": True,
                },
                "not-a-dict",
                {"action": "view", "label": "nope", "url": "https://x"},
            ]
        )
        assert "method=POST" in header and "headers.Authorization=Bearer t" in header and "body=hi" in header and "clear=true" in header


class TestFunnelAuditIOEdges:
    @pytest.mark.asyncio
    async def test_audit_row_session_failure_swallowed(self, monkeypatch):
        from app.worker import _async as worker_async
        from app.worker.tasks import funnel_audit as fa

        def boom():
            raise RuntimeError("no db")

        monkeypatch.setattr(worker_async, "get_session_factory", boom)
        await fa._audit_row("ok", 0)  # must not raise

    @pytest.mark.asyncio
    async def test_post_funnel_alert_failure_swallowed(self, monkeypatch):
        import app.services.slack_notifications as sn
        from app.worker.tasks import funnel_audit as fa

        async def boom(*a, **k):
            raise RuntimeError("ntfy down")

        monkeypatch.setattr(sn, "send_telegram_alert", boom)
        await fa._post_funnel("audit text")  # must not raise
