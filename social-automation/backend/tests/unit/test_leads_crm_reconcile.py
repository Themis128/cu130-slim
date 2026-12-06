"""Unit tests for the leads→CRM reconciliation sweep (leads_crm_reconcile).

The sweep heals the 'In CRM' funnel metric: leads whose fire-and-forget
webhook write-back was lost get their ``meta_data.espocrm_lead_id`` restored
from a read-only EspoCRM lookup, and genuinely missing leads get a resync.
"""

import json

import pytest

from app.worker.tasks import leads_crm_reconcile as R


class TestReconcileDecisionMatrix:
    """The pure routing table — every cohort the panel surfaced."""

    def test_espo_id_present_always_writeback(self):
        assert R.reconcile_decision(source="website", espo_id="espo-1", too_fresh=True) == "writeback"
        assert R.reconcile_decision(source="espo_crm", espo_id="espo-1", too_fresh=False) == "writeback"

    def test_espo_crm_source_never_resurrected(self):
        """The 22/0 cohort: CRM-originated leads missing locally must NOT be
        re-pushed into the CRM they came from."""
        assert R.reconcile_decision(source="espo_crm", espo_id=None, too_fresh=False) == "skip"

    def test_fresh_lead_deferred_for_inflight_webhook(self):
        assert R.reconcile_decision(source="website", espo_id=None, too_fresh=True) == "defer"

    def test_missing_lead_resyncs(self):
        assert R.reconcile_decision(source="website", espo_id=None, too_fresh=False) == "resync"
        assert R.reconcile_decision(source="linkedin_ads", espo_id=None, too_fresh=False) == "resync"


class TestLookupEspoId:
    @pytest.mark.asyncio
    async def test_lookup_uses_exact_email_equals_readonly(self, monkeypatch):
        """The lookup must be a read-only GET with an exact-email filter —
        the guardrail is that reconciliation never writes to EspoCRM."""
        captured = {}

        async def fake_espo_get(path, params=None):
            captured["path"] = path
            captured["params"] = params
            return {"list": [{"id": "espo-abc"}]}

        monkeypatch.setattr("app.services.espocrm_client.espo_get", fake_espo_get)
        result = await R._lookup_espo_id("Lead@Example.com")
        assert result == "espo-abc"
        assert captured["path"] == "/Lead"
        search = json.loads(captured["params"]["searchParams"])
        assert search["where"] == [{"type": "equals", "attribute": "emailAddress", "value": "Lead@Example.com"}]
        assert search["maxSize"] == 1

    @pytest.mark.asyncio
    async def test_lookup_missing_returns_none(self, monkeypatch):
        async def fake_espo_get(path, params=None):
            return {"list": []}

        monkeypatch.setattr("app.services.espocrm_client.espo_get", fake_espo_get)
        assert await R._lookup_espo_id("nobody@example.com") is None

    @pytest.mark.asyncio
    async def test_lookup_malformed_row_returns_none(self, monkeypatch):
        async def fake_espo_get(path, params=None):
            return {"list": [{}]}

        monkeypatch.setattr("app.services.espocrm_client.espo_get", fake_espo_get)
        assert await R._lookup_espo_id("x@example.com") is None


class TestLinkedinCompanySizeExtraction:
    """linkedin_leads_sync.extract_company_size — the unknown-bucket fix."""

    def test_standard_form_question(self):
        from app.models.lead import LeadCompanySize
        from app.worker.tasks.linkedin_leads_sync import extract_company_size

        answers = {"firstName": "Jane", "Company size": "2-5", "emailAddress": "j@x.co"}
        assert extract_company_size(answers) == LeadCompanySize.s_2_5

    def test_compact_question_label(self):
        from app.models.lead import LeadCompanySize
        from app.worker.tasks.linkedin_leads_sync import extract_company_size

        assert extract_company_size({"companySize": "21-50"}) == LeadCompanySize.s_21_50

    def test_no_size_question_returns_none(self):
        from app.worker.tasks.linkedin_leads_sync import extract_company_size

        assert extract_company_size({"firstName": "A", "emailAddress": "a@x.co"}) is None
        assert extract_company_size({}) is None
        assert extract_company_size(None) is None

    def test_uncoercable_answer_returns_none_not_garbage(self):
        from app.worker.tasks.linkedin_leads_sync import extract_company_size

        assert extract_company_size({"Company size": "banana"}) is None


def _lead(email="j@x.co", *, source="website", created_hours_ago=2, meta=None):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import MagicMock

    lead = MagicMock()
    lead.id = "lead-1"
    lead.email = email
    src = MagicMock()
    src.value = source
    lead.source = src
    lead.meta_data = dict(meta or {})
    lead.created_at = datetime.now(UTC) - timedelta(hours=created_hours_ago)
    lead.updated_at = lead.created_at
    lead.interest = None
    lead.company_size = None
    lead.notes = None
    lead.thread_id = None
    lead.social_account_id = None
    return lead


def _fake_db(leads):
    from unittest.mock import AsyncMock, MagicMock

    fake_db = MagicMock()
    fake_db.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: list(leads))))
    fake_db.commit = AsyncMock()
    return fake_db


class _Sess:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


class TestRunSweep:
    """End-to-end _run coverage over the faked session — mirrors the
    account_status_reconcile test pattern."""

    def _patch_base(self, monkeypatch, leads):
        monkeypatch.setattr(R, "task_session", lambda: _Sess(_fake_db(leads)))
        monkeypatch.setattr("app.services.espocrm_client.configured", lambda: True)

    @pytest.mark.asyncio
    async def test_writeback_path_restores_crm_flag(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead()
        self._patch_base(monkeypatch, [lead])
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(return_value="espo-9"))
        stats = await R._run()
        assert stats["writeback"] == 1 and stats["candidates"] == 1
        assert lead.meta_data["espocrm_lead_id"] == "espo-9"

    @pytest.mark.asyncio
    async def test_resync_path_refires_webhook(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead()
        self._patch_base(monkeypatch, [lead])
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(return_value=None))
        hook = AsyncMock()
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", hook)
        stats = await R._run()
        assert stats["resync"] == 1
        hook.assert_awaited_once()
        payload = hook.await_args.args[0]
        assert payload["operation"] == "resync" and payload["event"] == "lead.upserted"

    @pytest.mark.asyncio
    async def test_espo_crm_source_skipped_never_resurrected(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead(source="espo_crm")
        self._patch_base(monkeypatch, [lead])
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(return_value=None))
        hook = AsyncMock()
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", hook)
        stats = await R._run()
        assert stats["skip"] == 1
        hook.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fresh_lead_deferred(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead(created_hours_ago=0)
        self._patch_base(monkeypatch, [lead])
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(return_value=None))
        hook = AsyncMock()
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", hook)
        stats = await R._run()
        assert stats["defer"] == 1
        hook.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_synthetic_email_skipped_without_lookup(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead(email="u123@messenger.local")
        self._patch_base(monkeypatch, [lead])
        lookup = AsyncMock(return_value="espo-1")
        monkeypatch.setattr(R, "_lookup_espo_id", lookup)
        stats = await R._run()
        assert stats["skipped_synthetic"] == 1
        lookup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lookup_failure_counted_never_aborts(self, monkeypatch):
        from unittest.mock import AsyncMock

        self._patch_base(monkeypatch, [_lead(), _lead(email="b@x.co")])
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(side_effect=RuntimeError("espo down")))
        stats = await R._run()
        assert stats["errors"] == 2 and stats["candidates"] == 2

    @pytest.mark.asyncio
    async def test_unconfigured_espo_is_noop(self, monkeypatch):
        monkeypatch.setattr("app.services.espocrm_client.configured", lambda: False)
        stats = await R._run()
        assert stats["candidates"] == 0

    def test_celery_wrapper_delegates_to_run_async(self, monkeypatch):
        closed = []
        monkeypatch.setattr(R, "run_async", lambda coro: closed.append(coro) or coro.close())
        R.reconcile_leads_crm.run()
        assert len(closed) == 1

    @pytest.mark.asyncio
    async def test_reserved_domain_never_reaches_crm(self, monkeypatch):
        """Battle-test finding: example.com seed leads must not be upserted."""
        from unittest.mock import AsyncMock

        lead = _lead(email="lead@example.com")
        self._patch_base(monkeypatch, [lead])
        lookup = AsyncMock(return_value=None)
        monkeypatch.setattr(R, "_lookup_espo_id", lookup)
        hook = AsyncMock()
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", hook)
        stats = await R._run()
        assert stats["skipped_test"] == 1
        lookup.assert_not_awaited()
        hook.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ci_marker_lead_never_reaches_crm(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead(email="ci-test-abc@realcorp.io")
        self._patch_base(monkeypatch, [lead])
        lookup = AsyncMock(return_value=None)
        monkeypatch.setattr(R, "_lookup_espo_id", lookup)
        hook = AsyncMock()
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", hook)
        stats = await R._run()
        assert stats["skipped_test"] == 1
        hook.assert_not_awaited()


class TestRotationWindow:
    """Starvation fix — every processed row gets ``crm_reconcile_checked_at``
    stamped so chronic no-ops rotate out of the 100-row window."""

    @pytest.mark.asyncio
    async def test_processed_leads_get_checked_stamp(self, monkeypatch):
        from unittest.mock import AsyncMock

        lead = _lead()
        monkeypatch.setattr(R, "task_session", lambda: _Sess(_fake_db([lead])))
        monkeypatch.setattr("app.services.espocrm_client.configured", lambda: True)
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(return_value=None))
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", AsyncMock())
        await R._run()
        assert "crm_reconcile_checked_at" in lead.meta_data

    @pytest.mark.asyncio
    async def test_skipped_rows_also_stamped(self, monkeypatch):
        """Reserved-domain skips must rotate too — else they starve the window."""
        lead = _lead(email="lead@example.com")
        monkeypatch.setattr(R, "task_session", lambda: _Sess(_fake_db([lead])))
        monkeypatch.setattr("app.services.espocrm_client.configured", lambda: True)
        await R._run()
        assert "crm_reconcile_checked_at" in lead.meta_data

    @pytest.mark.asyncio
    async def test_naive_created_at_compares_against_utc_cutoff(self, monkeypatch):
        """Naive DB datetimes get UTC attached before the freshness compare."""
        from datetime import UTC, datetime, timedelta
        from unittest.mock import AsyncMock

        lead = _lead()
        lead.created_at = (datetime.now(UTC) - timedelta(hours=3)).replace(tzinfo=None)
        monkeypatch.setattr(R, "task_session", lambda: _Sess(_fake_db([lead])))
        monkeypatch.setattr("app.services.espocrm_client.configured", lambda: True)
        monkeypatch.setattr(R, "_lookup_espo_id", AsyncMock(return_value=None))
        hook = AsyncMock()
        monkeypatch.setattr("app.services.leads._post_cloudless_leads_webhook", hook)
        stats = await R._run()
        assert stats["resync"] == 1
        assert stats["errors"] == 0
        hook.assert_awaited_once()
