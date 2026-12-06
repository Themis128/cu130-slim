"""Approvals-index renderer — open drafts + Recent decisions."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from app.models import AgencyProposalStatus
from app.services.approvals_index import DECIDED_LIMIT, render_index


def _p(status, name="Lead Name", email="lead@example.gr", lo=800, hi=1600, subject="Audit + plan"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        recipient_name=name,
        recipient_email=email,
        subject=subject,
        price_low_eur=lo,
        price_high_eur=hi,
        sent_at=datetime(2026, 12, 6, 14, 47, tzinfo=UTC) if status == AgencyProposalStatus.sent else None,
        approved_at=None,
        updated_at=datetime(2026, 12, 6, 16, 22, tzinfo=UTC),
    )


def test_render_open_and_decided_sections():
    rows = [
        _p(AgencyProposalStatus.draft, name="New Lead"),
        _p(AgencyProposalStatus.sent, name="Dimitrios Iordanakis"),
        _p(AgencyProposalStatus.rejected, name="Spam Lead"),
    ]
    out = render_index(rows)
    assert "## Proposal approvals" in out
    assert "**New Lead** — €800–€1600 · draft · Audit + plan" in out
    assert "## Recent decisions" in out
    assert "**Dimitrios Iordanakis** — €800–€1600 · **SENT** 2026-12-06 14:47:00 UTC" in out
    assert "**Spam Lead** — €800–€1600 · **REJECTED** 2026-12-06 16:22:00 UTC" in out


def test_render_empty_states():
    assert "_No open drafts — everything decided._" in render_index([])
    assert "_No decisions yet._" in render_index([])


def test_render_caps_decided_history():
    rows = [_p(AgencyProposalStatus.rejected, name=f"Lead {i}") for i in range(DECIDED_LIMIT + 5)]
    out = render_index(rows)
    assert out.count("**REJECTED**") == DECIDED_LIMIT


def test_render_decided_at_falls_back_to_updated_at():
    out = render_index([_p(AgencyProposalStatus.rejected)])
    assert "**REJECTED** 2026-12-06 16:22:00 UTC" in out


def test_render_unknown_recipient_falls_back():
    p = _p(AgencyProposalStatus.draft, name=None, email=None)
    assert "**lead**" in render_index([p])
