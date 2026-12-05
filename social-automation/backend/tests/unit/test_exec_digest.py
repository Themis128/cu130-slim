"""Coverage for app/services/exec_digest.py — the morning executive digest.

Verifies the publishing-truth semantics (targets with platform_post_id, not
Post.status counts), the failed-vs-guarded-skip split, and the FunnelReport
contract used by the shared delivery/dedupe path.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

import app.services.exec_digest as EX
import app.services.funnel_reports as FR
import app.services.inbox_snapshot as IBX


class _Result:
    def __init__(self, rows=(), scalar=None, one=None):
        self._rows = list(rows)
        self._scalar = scalar
        self._one = one if one is not None else (self._rows[0] if self._rows else None)

    def all(self):
        return self._rows

    def scalars(self):
        return self

    def scalar(self):
        return self._scalar

    def one(self):
        return self._one


class _Session:
    def __init__(self, queue):
        self.queue = queue

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *a, **k):
        assert self.queue, "unexpected db.execute"
        return self.queue.pop(0)


def _patch_db(monkeypatch, results):
    queue = list(results)
    monkeypatch.setattr(EX, "async_session_maker", lambda: _Session(queue))


def test_registered_in_builders():
    assert FR.BUILDERS.get("exec_digest") is EX.build_exec_digest


def test_skip_class():
    assert EX._skip_class("Skipped: identical media already published") == "dedup"
    assert EX._skip_class("orphan target — parent post is failed") == "orphan"
    assert EX._skip_class("seo_score below quality gate") == "policy/quality"
    assert EX._skip_class("image does not match content") == "media/QA"
    assert EX._skip_class(None) == "other"


@pytest.mark.asyncio
async def test_build_exec_digest_truth(monkeypatch):
    pid1, pid2 = uuid.uuid4(), uuid.uuid4()
    tid = uuid.uuid4()
    _patch_db(
        monkeypatch,
        [
            # session 1 — published targets in window
            _Result(
                rows=[
                    ("twitter", "t-123", pid1, datetime.now(UTC), "Agencies talk a lot"),
                    ("linkedin", "urn:li:1", pid2, datetime.now(UTC), "Your business grows"),
                    ("threads", None, pid2, datetime.now(UTC), "smoke test"),
                ]
            ),
            # publish rollup — (last-3h count, last-7d count)
            _Result(rows=[(2, 9)]),
            # session 2 — failed/skipped targets, failed posts, stale, queue
            _Result(
                rows=[
                    ("failed", "instagram", "video render failed: comfyui 400"),
                    ("skipped", "threads", "Skipped: identical media already published"),
                    ("skipped", "instagram", "Skipped: identical content in 30d window"),
                    ("skipped", "facebook", "orphan target — parent post is failed"),
                ]
            ),
            _Result(rows=[(uuid.uuid4(), "video render failed: [Errno -2] Name or service not known")]),
            _Result(scalar=1),  # stale locks
            _Result(rows=[("pending", 3), ("completed", 40)]),
            # session 2b — funnel pipeline, snapshots, nurture queue, brain, signals
            _Result(rows=[("audience", 142), ("lead_new", 23), ("lead_nurtured", 8), ("won", 1)]),
            _Result(rows=[("audience", 140), ("lead_new", 19)]),
            _Result(one=(12, 1, 3, 5, 2)),  # nurture_due, unenrolled, drip, linkedin_only, booking_silent
            _Result(
                rows=[
                    ("nurture_wave", "done", 2, 38),
                    ("content_seed", "dispatched", 1, 0),
                    ("escalate", "done", 1, 0),
                    ("segment_sync", "failed", 1, 0),
                ]
            ),
            _Result(
                rows=[
                    (
                        tid,
                        {
                            "best_converting": "linkedin",
                            "platform_funnels": {"linkedin": {"views": 100, "leads": 4}},
                            "lead_sources": [["espo_crm", 22]],
                            "actions": [{"type": "content_topic", "reason": "'cloud cost' showed up 6x in survey pain answers"}],
                        },
                    )
                ]
            ),
            # session 3 — consult visits, bookings
            _Result(rows=[("linkedin", 4), (None, 2)]),
            _Result(rows=[("linkedin", 1)]),
            # session 4 — team ids for inbox snapshots
            _Result(rows=[tid]),
            # review queue — draft proposals, pending funnel decisions
            _Result(rows=[]),
            _Result(rows=[]),
            # session 5 — non-active accounts (4-tuple w/ updated_at), healed, ad spend
            _Result(
                rows=[
                    ("threads", "cloudless.gr", "revoked", datetime.now(UTC) - timedelta(days=1)),
                    ("instagram", "cloudless.gr", "disabled", datetime.now(UTC) - timedelta(days=30)),
                ]
            ),
            _Result(rows=[("instagram", 2)]),  # sessions healed in window
            _Result(one=(17.0, 0, 42)),
        ],
    )

    monkeypatch.setattr(EX, "_social_leads_by_source", AsyncMock(return_value={"website": 18}))
    monkeypatch.setattr(
        EX,
        "_espo_count",
        AsyncMock(side_effect=[{"(unset)": 0}, {"Qualification": 1}, {"website": 30}]),
    )
    monkeypatch.setattr(
        IBX,
        "latest_summary",
        AsyncMock(
            return_value=IBX.InboxSummary(
                by_platform={"whatsapp": {"total": 3, "unread": 1}},
                unread_conversations=[{"platform": "whatsapp", "sender": "Bob", "preview": "hi"}],
            )
        ),
    )
    monkeypatch.setattr(
        IBX,
        "whatsapp_frt_stats",
        AsyncMock(return_value={"unanswered": [{"name": "Bob", "waiting_hours": "5h"}]}),
    )

    report = await EX.build_exec_digest()

    assert report.key == "exec_digest"
    text = report.to_text()

    # publishing truth — targets, one unverified (threads missing pid)
    assert "twitter: 1" in text and "linkedin: 1" in text and "threads: 1" in text
    assert "3 targets across 2 posts; 2 verified" in text
    assert "unverified" in text

    # failed vs guarded split — 1 real failed target + 1 failed post,
    # 3 skips classified
    assert "REAL FAILURES" in text.upper()
    assert "comfyui 400" in text
    assert "dedup 2" in text and "orphan 1" in text
    assert "not failures" in text.lower()

    # queue + stale lock flagged
    assert "stale locks (>15min processing): 1" in text

    # funnel
    assert "website 18" in text
    assert "linkedin: 4" in text or "linkedin 4" in text

    # person-level funnel — pipeline deltas, nurture queue, brain receipts,
    # datalake signals
    assert "FUNNEL PIPELINE" in text.upper()
    assert "new 23 (+4)" in text and "audience 142 (+2)" in text
    assert "NURTURE QUEUE" in text.upper()
    assert "12 nurture due" in text and "5 LinkedIn-only" in text and "2 booking-silent" in text
    assert "FUNNEL BRAIN (24H)" in text.upper()
    assert "nurture_wave×2" in text and "~38 est. sends" in text
    assert "1 escalated → ops_incidents" in text and "1 failed" in text
    assert "DATALAKE SIGNALS" in text.upper()
    assert "best funnel: linkedin (100 views → 4 leads)" in text
    assert "leads from espo_crm: 22" in text
    assert "suggest: content_topic" in text

    # exceptions + verification — recent death shown, old death collapsed
    assert "revoked" in text
    assert "+1 long-dead rows unchanged" in text
    assert "€17.00" in text
    assert "3 reported, 2 verified" in text

    # new sections — verdict up front, deltas, humanized failure, recovery
    assert "BOTTOM LINE" in text.upper()
    assert "ACTION" in report.subject
    assert "context: 2 in last 3h · 9 in 7d" in text
    assert "48 leads in 7d" in text
    assert "inbox-draft cap" in text or "sessions healed" in text
    assert "RECOVERY" in text.upper()

    # subject carries the true counts
    assert "3 published" in report.subject and "2 failed" in report.subject and "18 leads" in report.subject


@pytest.mark.asyncio
async def test_build_exec_digest_clean_window(monkeypatch):
    _patch_db(
        monkeypatch,
        [
            _Result(rows=[]),  # no publishes
            _Result(rows=[(0, 0)]),  # publish rollup
            _Result(rows=[]),  # no failed/skipped
            _Result(rows=[]),  # no failed posts
            _Result(scalar=0),  # no stale locks
            _Result(rows=[]),  # empty queue
            # session 2b — pipeline/snapshot/nurture/brain/signals all empty
            _Result(rows=[]),  # stage counts
            _Result(rows=[]),  # prior-day snapshots
            _Result(one=(0, 0, 0, 0, 0)),  # nurture queue
            _Result(rows=[]),  # brain decisions 24h
            _Result(rows=[]),  # datalake signals
            _Result(rows=[]),  # consult
            _Result(rows=[]),  # bookings
            _Result(rows=[]),  # team ids → inbox loop never runs
            _Result(rows=[]),  # draft proposals
            _Result(rows=[]),  # pending funnel decisions
            _Result(rows=[]),  # dead accounts
            _Result(rows=[]),  # healed sessions
            _Result(one=(None, None, None)),  # ad spend
        ],
    )
    monkeypatch.setattr(EX, "_social_leads_by_source", AsyncMock(return_value={}))
    monkeypatch.setattr(EX, "_espo_count", AsyncMock(return_value={}))
    import app.services.inbox_snapshot as ibx

    monkeypatch.setattr(ibx, "whatsapp_frt_stats", AsyncMock(return_value={}))

    report = await EX.build_exec_digest()
    text = report.to_text()
    assert "none in window" in text
    assert "clean window" in text
    assert "0 published" in report.subject
    assert "AWAITING YOUR REVIEW" not in text.upper()
    assert "BOTTOM LINE" in text.upper() and "· OK" in report.subject


@pytest.mark.asyncio
async def test_build_exec_digest_inbox_failures_nonfatal(monkeypatch):
    """A dead inbox_snapshot/whatsapp_frt_stats must not kill the digest —
    the except guards degrade to an empty inbox section."""
    tid = uuid.uuid4()
    _patch_db(
        monkeypatch,
        [
            _Result(rows=[]),  # no publishes
            _Result(rows=[(0, 0)]),  # publish rollup
            _Result(rows=[]),  # no failed/skipped
            _Result(rows=[]),  # no failed posts
            _Result(scalar=0),  # no stale locks
            _Result(rows=[]),  # empty queue
            # session 2b — pipeline/snapshot/nurture/brain/signals all empty
            _Result(rows=[]),  # stage counts
            _Result(rows=[]),  # prior-day snapshots
            _Result(one=(0, 0, 0, 0, 0)),  # nurture queue
            _Result(rows=[]),  # brain decisions 24h
            _Result(rows=[]),  # datalake signals
            _Result(rows=[]),  # consult
            _Result(rows=[]),  # bookings
            _Result(rows=[tid]),  # team ids → inbox loop runs
            _Result(rows=[]),  # draft proposals
            _Result(rows=[]),  # pending funnel decisions
            _Result(rows=[]),  # dead accounts
            _Result(rows=[]),  # healed sessions
            _Result(one=(None, None, None)),  # ad spend
        ],
    )
    monkeypatch.setattr(EX, "_social_leads_by_source", AsyncMock(return_value={}))
    monkeypatch.setattr(EX, "_espo_count", AsyncMock(return_value={}))
    monkeypatch.setattr(IBX, "latest_summary", AsyncMock(side_effect=RuntimeError("snapshot store down")))
    monkeypatch.setattr(IBX, "whatsapp_frt_stats", AsyncMock(side_effect=RuntimeError("frt down")))

    report = await EX.build_exec_digest()
    assert "0 published" in report.subject


@pytest.mark.asyncio
async def test_build_exec_digest_review_queue(monkeypatch):
    """Draft proposals + proposed funnel decisions surface in the brief."""
    _patch_db(
        monkeypatch,
        [
            _Result(rows=[]),  # no publishes
            _Result(rows=[(0, 0)]),  # publish rollup
            _Result(rows=[]),  # no failed/skipped
            _Result(rows=[]),  # no failed posts
            _Result(scalar=0),  # no stale locks
            _Result(rows=[]),  # empty queue
            # session 2b — pipeline/snapshot/nurture/brain/signals all empty
            _Result(rows=[]),  # stage counts
            _Result(rows=[]),  # prior-day snapshots
            _Result(one=(0, 0, 0, 0, 0)),  # nurture queue
            _Result(rows=[]),  # brain decisions 24h
            _Result(rows=[]),  # datalake signals
            _Result(rows=[]),  # consult
            _Result(rows=[]),  # bookings
            _Result(rows=[]),  # team ids → inbox loop never runs
            # review queue — one draft proposal (name, email, lo, hi, created_at)
            _Result(
                rows=[
                    (
                        "Alex Christopoulos-Panoutsos",
                        "achristopoulos@me.com",
                        2800,
                        5600,
                        datetime(2026, 11, 25, tzinfo=UTC),
                    )
                ]
            ),
            _Result(rows=[("human_gate", "proposal_stuck", 2)]),  # pending decisions
            _Result(rows=[]),  # dead accounts
            _Result(rows=[]),  # healed sessions
            _Result(one=(None, None, None)),  # ad spend
        ],
    )
    monkeypatch.setattr(EX, "_social_leads_by_source", AsyncMock(return_value={}))
    monkeypatch.setattr(EX, "_espo_count", AsyncMock(return_value={}))
    monkeypatch.setattr(IBX, "whatsapp_frt_stats", AsyncMock(return_value={}))

    report = await EX.build_exec_digest()
    text = report.to_text()
    assert "AWAITING YOUR REVIEW" in text.upper()
    assert "1 proposal(s) in draft" in text
    assert "Alex Christopoulos-Panoutsos (€2800–5600)" in text
    assert "1 funnel decision(s) awaiting approval: human_gate (proposal_stuck×2)" in text


@pytest.mark.asyncio
async def test_build_exec_digest_failures_no_recent_publishes(monkeypatch):
    """Failures + zero publishes + nothing in last 3h → ACTION verdict,
    recovery warning, and the humanized-failure fallback path."""
    _patch_db(
        monkeypatch,
        [
            _Result(rows=[]),  # no publishes
            _Result(rows=[(0, 0)]),  # publish rollup — nothing in 3h or 7d
            _Result(
                rows=[
                    ("failed", "instagram", "video render failed: comfyui 400"),
                    ("failed", "tiktok", "spam_risk_too_many_pending_share"),
                ]
            ),
            _Result(rows=[]),  # no failed posts
            _Result(scalar=0),  # no stale locks
            _Result(rows=[]),  # empty queue
            # session 2b — pipeline/snapshot/nurture/brain/signals all empty
            _Result(rows=[]),  # stage counts
            _Result(rows=[]),  # prior-day snapshots
            _Result(one=(0, 0, 0, 0, 0)),  # nurture queue
            _Result(rows=[]),  # brain decisions 24h
            _Result(rows=[]),  # datalake signals
            _Result(rows=[]),  # consult
            _Result(rows=[]),  # bookings
            _Result(rows=[]),  # team ids
            _Result(rows=[]),  # draft proposals
            _Result(rows=[]),  # pending funnel decisions
            _Result(rows=[]),  # dead accounts
            _Result(rows=[]),  # healed sessions
            _Result(one=(None, None, None)),  # ad spend
        ],
    )
    monkeypatch.setattr(EX, "_social_leads_by_source", AsyncMock(return_value={}))
    monkeypatch.setattr(EX, "_espo_count", AsyncMock(return_value={}))
    monkeypatch.setattr(IBX, "whatsapp_frt_stats", AsyncMock(return_value={}))

    report = await EX.build_exec_digest()
    text = report.to_text()
    assert "ACTION" in report.subject
    assert "NO POSTS PUBLISHED" in text.upper()
    assert "nothing published in the last 3h" in text
    assert "comfyui 400" in text  # unmatched error falls through to raw sig
    assert "inbox-draft cap" in text  # known signature maps to human cause + action
