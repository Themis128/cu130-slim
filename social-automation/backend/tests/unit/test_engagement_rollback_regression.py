"""Regression: dispatch_engagements crashed every pass in production with
MissingGreenlet (2026-12-12). Root cause: the per-row httpx/InterfaceError
handlers called ``db.rollback()`` — which expires EVERY ORM attribute
unconditionally, regardless of ``expire_on_commit=False`` — and then read
``r.meta_data`` / ``r.target_author`` off the expired object. An attribute
read that needs a lazy refresh cannot bridge the greenlet in an async
session, so the whole task died and no other row dispatched.

These tests run the real ``_run`` against a real aiosqlite-backed
AsyncSession so rollback genuinely expires ORM state — the fake-DB fixtures
in test_engagement_tasks.py cannot reproduce the failure mode.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.worker._async as WA
from app.worker.tasks import engagement as ENG


@compiles(JSONB, "sqlite")
def _jsonb_as_json_sqlite(type_, compiler, **kw):  # noqa: ARG001
    return "JSON"


class _ACM:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *a):
        return False


async def _make_db():
    from app.models.engagement import EngagementAction, EngagementCandidate

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(EngagementAction.__table__.create)
        await conn.run_sync(EngagementCandidate.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    session = factory()
    row = EngagementAction(
        id=uuid.uuid4(),
        platform="linkedin",
        target_post_id="urn:li:activity:1",
        target_author="someone",
        action="like",
        score=8.0,
        jitter_seconds=0,
        comment_draft=None,
        status="pending",
        created_at=datetime.now(UTC),
        acted_at=None,
        meta_data={},
    )
    session.add(row)
    await session.commit()
    return engine, session, row


def _patch_common(monkeypatch, session):
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(session))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "0")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "0")
    monkeypatch.setenv("ENGAGE_MIN_SCORE", "0")
    monkeypatch.setenv("DRAFT_MIN_SCORE", "0")


@pytest.mark.asyncio
async def test_rollback_expires_attributes_root_cause():
    """Root-cause proof: after rollback() an async-session attribute read is
    implicit IO outside the greenlet bridge — MissingGreenlet."""
    from sqlalchemy import select
    from sqlalchemy.exc import MissingGreenlet

    engine, session, row = await _make_db()
    # Open a transaction first — rollback() on an idle session is a no-op;
    # the production path always had in-flight reads when the rollback hit.
    from app.models.engagement import EngagementAction

    await session.execute(select(EngagementAction))
    await session.rollback()
    with pytest.raises((MissingGreenlet, Exception)) as excinfo:
        _ = row.meta_data
    assert "greenlet" in str(excinfo.value).lower() or isinstance(excinfo.value, MissingGreenlet)
    await engine.dispose()


@pytest.mark.asyncio
async def test_dispatch_survives_sidecar_connect_error(monkeypatch):
    """Actor raises httpx.ConnectError (dead sidecar DNS) — the sweep must
    roll back, record last_error, and still complete instead of dying with
    MissingGreenlet. Fails pre-fix, passes post-fix."""
    from app.services.engagement_actors import linkedin_actor

    engine, session, row = await _make_db()
    _patch_common(monkeypatch, session)

    async def _boom(r, db):
        raise httpx.ConnectError("Name or service not known")

    monkeypatch.setattr(linkedin_actor, "act", _boom)

    result = await ENG._run(5)

    assert result["dispatched"] == []
    assert any("ConnectError" in f for f in result["failed"]), result
    # The error must be persisted on the row — visible after expiry resolution.
    await session.refresh(row)
    assert "ConnectError" in (row.meta_data or {}).get("last_error", "") or "service not known" in (row.meta_data or {}).get("last_error", "")
    await engine.dispose()


@pytest.mark.asyncio
async def test_dispatch_survives_interface_error(monkeypatch):
    """Same regression lane for the InterfaceError handler — the post-rollback
    target_author read was equally broken."""
    from sqlalchemy.exc import InterfaceError as SAInterfaceError

    from app.services.engagement_actors import linkedin_actor

    engine, session, row = await _make_db()
    _patch_common(monkeypatch, session)

    async def _boom(r, db):
        raise SAInterfaceError("select 1", {}, Exception("conn reaped"))

    monkeypatch.setattr(linkedin_actor, "act", _boom)

    result = await ENG._run(5)
    assert any("db-conn-lost" in f for f in result["failed"]), result
    await engine.dispose()
