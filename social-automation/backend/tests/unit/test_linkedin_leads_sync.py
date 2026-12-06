"""Unit tests for the LinkedIn lead-gen -> CRM sync task.

Covers the celery wrapper delegation, the async _run sweep (ad-account
iteration, response dedup by linkedin_response_id, Lead creation), and the
extract_company_size question-matching helper.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.worker.tasks import linkedin_leads_sync as L


class _FakeResult:
    def __init__(self, first=None, rows=None):
        self._first = first
        self._rows = rows if rows is not None else []

    def scalars(self):
        return self

    def first(self):
        return self._first

    def all(self):
        return self._rows


class _FakeDB:
    """execute() pops from a result queue; add()/commit() are recorded."""

    def __init__(self, results):
        self._results = list(results)
        self.added = []
        self.commit = AsyncMock()

    async def execute(self, stmt):
        if self._results:
            return self._results.pop(0)
        return _FakeResult()

    def add(self, obj):
        self.added.append(obj)


class _Sess:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


def _patch_run(monkeypatch, db, accounts, responses):
    # task_session is imported inside _run — patch it at the source module.
    monkeypatch.setattr("app.worker._async.task_session", lambda: _Sess(db))
    import app.services.linkedin_ads as ads

    monkeypatch.setattr(ads, "ad_accounts", AsyncMock(return_value=accounts))
    monkeypatch.setattr(ads, "lead_form_responses", AsyncMock(return_value=responses))


def test_wrapper_delegates_to_run_async(monkeypatch):
    closed = []
    monkeypatch.setattr("app.worker._async.run_async", lambda coro: closed.append(coro) or coro.close())
    L.sync_linkedin_leads.run()
    assert len(closed) == 1


class TestRunSweep:
    @pytest.mark.asyncio
    async def test_new_lead_created_with_answers(self, monkeypatch):
        acc = MagicMock()
        acc.team_id = "team-1"
        acc.id = "acc-1"
        db = _FakeDB([_FakeResult(first=acc), _FakeResult(first=None)])
        responses = [
            {
                "id": "resp-1",
                "formResponse": [
                    {"question": "firstName", "answer": "Jane"},
                    {"question": "lastName", "answer": "Doe"},
                    {"question": "emailAddress", "answer": "jane@acme.io"},
                    {"question": "Company size", "answer": "2-5"},
                ],
            }
        ]
        _patch_run(monkeypatch, db, [{"id": "777"}], responses)
        out = await L._run()
        assert out == {"new_leads": 1}
        assert len(db.added) == 1
        lead = db.added[0]
        assert lead.name == "Jane Doe"
        assert lead.email == "jane@acme.io"
        assert lead.team_id == "team-1"
        assert lead.social_account_id == "acc-1"
        assert lead.meta_data == {"linkedin_response_id": "resp-1"}
        from app.models.lead import LeadCompanySize, LeadSource

        assert lead.source == LeadSource.linkedin_ads
        assert lead.company_size == LeadCompanySize.s_2_5
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_urn_field_used_directly(self, monkeypatch):
        import app.services.linkedin_ads as ads

        db = _FakeDB([_FakeResult(first=None), _FakeResult(first=None)])
        _patch_run(monkeypatch, db, [{"urn": "urn:li:sponsoredAccount:42"}], [{"id": "r1", "formResponse": []}])
        out = await L._run()
        assert out["new_leads"] == 1
        assert ads.lead_form_responses.await_args.args[1] == "urn:li:sponsoredAccount:42"

    @pytest.mark.asyncio
    async def test_existing_response_deduped(self, monkeypatch):
        existing = MagicMock()
        db = _FakeDB([_FakeResult(first=None), _FakeResult(first=existing)])
        _patch_run(monkeypatch, db, [{"id": "1"}], [{"id": "resp-dup", "formResponse": []}])
        out = await L._run()
        assert out == {"new_leads": 0}
        assert db.added == []

    @pytest.mark.asyncio
    async def test_response_without_id_skipped(self, monkeypatch):
        db = _FakeDB([_FakeResult(first=None)])
        _patch_run(monkeypatch, db, [{"id": "1"}], [{"formResponse": []}, {"id": "", "formResponse": []}])
        out = await L._run()
        assert out == {"new_leads": 0}
        assert db.added == []

    @pytest.mark.asyncio
    async def test_answers_fallback_key_and_email_fallback(self, monkeypatch):
        db = _FakeDB([_FakeResult(first=None), _FakeResult(first=None)])
        responses = [
            {
                "id": "r9",
                "answers": [
                    {"question": "email", "answer": "fb@x.co"},
                ],
            }
        ]
        _patch_run(monkeypatch, db, [{"id": "1"}], responses)
        out = await L._run()
        assert out["new_leads"] == 1
        lead = db.added[0]
        assert lead.email == "fb@x.co"
        assert lead.name == "LinkedIn Lead"  # no firstName/lastName -> fallback

    @pytest.mark.asyncio
    async def test_no_linkedin_account_null_fks(self, monkeypatch):
        db = _FakeDB([_FakeResult(first=None), _FakeResult(first=None)])
        _patch_run(monkeypatch, db, [{"id": "1"}], [{"id": "r2", "formResponse": []}])
        out = await L._run()
        assert out["new_leads"] == 1
        assert db.added[0].team_id is None
        assert db.added[0].social_account_id is None

    @pytest.mark.asyncio
    async def test_no_ad_accounts_returns_zero(self, monkeypatch):
        db = _FakeDB([_FakeResult(first=None)])
        _patch_run(monkeypatch, db, [], [])
        out = await L._run()
        assert out == {"new_leads": 0}
        db.commit.assert_awaited_once()


class TestExtractCompanySize:
    """The question-matching helper — LinkedIn labels are free-form."""

    def test_employees_fallback_question(self):
        from app.models.lead import LeadCompanySize

        assert L.extract_company_size({"employees": "6-20"}) == LeadCompanySize.s_6_20

    def test_company_size_substring_match(self):
        from app.models.lead import LeadCompanySize

        assert L.extract_company_size({"Company size?": "51-200"}) == LeadCompanySize.s_51_200

    def test_linkedin_native_ranges_coerce(self):
        """LinkedIn's predefined ranges map by lower bound, not exact match."""
        from app.models.lead import LeadCompanySize

        assert L.extract_company_size({"Company size": "1"}) == LeadCompanySize.solo
        assert L.extract_company_size({"Company size": "2-10"}) == LeadCompanySize.s_2_5
        assert L.extract_company_size({"Company size": "11-50"}) == LeadCompanySize.s_6_20
        assert L.extract_company_size({"Company size": "201-500"}) == LeadCompanySize.s_200_plus
        assert L.extract_company_size({"Company size": "1,001-5,000"}) == LeadCompanySize.s_200_plus
        assert L.extract_company_size({"Company size": "10,001+"}) == LeadCompanySize.s_200_plus
