"""Engagement worker tasks — dispatch sweep, feed ingestors, tiers, ledger.

Real task code; fakes only at the boundaries: async_session_maker, the
browser/sidecar HTTP (httpx.MockTransport), DMR, Slack/Telegram and actors.
"""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import app.db.session as SESSION
import app.worker._async as WA
from app.worker.tasks import engagement as ENG
from app.worker.tasks import engagement_archive as ARCH
from app.worker.tasks import engagement_ingest as ING_X
from app.worker.tasks import engagement_ingest_fb as ING_FB
from app.worker.tasks import engagement_ingest_ig as ING_IG
from app.worker.tasks import engagement_ingest_li as ING_LI
from app.worker.tasks import engagement_ingest_tt as ING_TT
from app.worker.tasks import engagement_tiers as TIERS

_RealClient = httpx.AsyncClient


@pytest.fixture(autouse=True)
def _engage_quality_gate_off(monkeypatch):
    """Default: disable the SEO/NLP floor so fixture drafts/posts pass."""
    monkeypatch.setenv("ENGAGE_MIN_SCORE", "0")
    monkeypatch.setenv("DRAFT_MIN_SCORE", "0")


class _Res:
    def __init__(self, rows=None, rowcount=0):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalars(self):
        return SimpleNamespace(
            all=lambda: list(self._rows),
            first=lambda: self._rows[0] if self._rows else None,
        )

    def scalar(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _DB:
    def __init__(self, results=(), counts=()):
        self.results = list(results)
        self.counts = list(counts)
        self.added = []
        self.commits = 0

    async def execute(self, stmt):
        # COUNT selects (e.g. the unmarked-approved probe ahead of dispatch)
        # are served from a separate queue so their result never shifts the
        # positional row results the tests queue.
        if "count(" in str(stmt) and "group by" not in str(stmt).lower():
            return _Res([self.counts.pop(0) if self.counts else 0])
        r = self.results.pop(0) if self.results else []
        return r if isinstance(r, _Res) else _Res(r)

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


class _ACM:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


def _use_db(monkeypatch, db):
    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _ACM(db))
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    # serena_review runs an extra gated-comments select the legacy fixtures
    # never queued a slot for — off by default; tests opt back in per-test.
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "0")
    # serena repost review runs an extra gated-reposts select the legacy
    # fixtures never queued a slot for — off by default, opt in per-test.
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "0")
    return db


@pytest.fixture(autouse=True)
def _li_surface_sidecar(monkeypatch):
    # _LISurface is bridge-first; every test in this file exercises the
    # sidecar lane through httpx mocks. Pinning the surface keeps tests
    # off the real bridge — in CI `browser-novnc` can resolve/proxy to a
    # live host and the bridge eval then returns non-JSON garbage.
    monkeypatch.setenv("LI_SCOUT_SURFACE", "sidecar")


def _mock_http(monkeypatch, mod, handler):
    calls: list[httpx.Request] = []

    def _h(req):
        calls.append(req)
        return handler(req)

    def _factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(_h)
        return _RealClient(*a, **kw)

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    return calls


async def _nosleep(*_a, **_k):
    return None


def _bridge(result, start_fails=False):
    def h(req):
        if req.url.path == "/session/start" and start_fails:
            raise httpx.ConnectError("busy", request=req)
        if req.url.path == "/session/evaluate":
            return httpx.Response(200, json={"result": result})
        return httpx.Response(200, json={})

    return h


# ── Celery wrappers ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "task,args",
    [
        (ENG.dispatch_engagements, (3,)),
        (ARCH.compact_ledger, (7,)),
        (ING_X.ingest_x_feed, ()),
        (ING_FB.ingest_fb_groups, ()),
        (ING_IG.ingest_ig_feed, ()),
        (ING_LI.ingest_linkedin_feed, ()),
        (ING_TT.ingest_tiktok_tags, ()),
        (TIERS.update_connection_tiers, ()),
    ],
)
def test_task_wrappers_submit_coroutine(monkeypatch, task, args):
    seen = []

    def _fake_run_async(coro):
        seen.append(coro.cr_code.co_name)
        coro.close()
        return {"ran": True}

    monkeypatch.setattr(WA, "run_async", _fake_run_async)
    assert task(*args) == {"ran": True}
    assert seen and seen[0] in ("_run", "_x")


# ── dispatch_engagements._run ──────────────────────────────────────────


def _row_cand(**kw):
    now = dt.datetime(2026, 10, 1, 12, tzinfo=dt.UTC)
    base = dict(
        platform="twitter",
        author_handle="h",
        author_name="N",
        post_id="p1",
        post_text="serverless edge",
        posted_at=now - dt.timedelta(minutes=5),
        ingested_at=now,
        connection_tier="medium",
        is_followed=True,
        is_connection=False,
        in_crm=False,
        scored=False,
        meta_data={"viral": False},
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _row_action(**kw):
    base = dict(
        platform="twitter",
        action="like",
        target_post_id="p1",
        target_author="h",
        score=9.0,
        comment_draft=None,
        status="pending",
        acted_at=None,
        meta_data=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _patch_actors(monkeypatch, result_by_platform):
    from app.services.engagement_actors import (
        fb_actor,
        ig_actor,
        linkedin_actor,
        threads_actor,
        tiktok_actor,
        x_actor,
    )

    mods = {"twitter": x_actor, "threads": threads_actor, "linkedin": linkedin_actor, "instagram": ig_actor, "facebook": fb_actor, "tiktok": tiktok_actor}
    for plat, mod in mods.items():
        monkeypatch.setattr(mod, "act", AsyncMock(return_value=result_by_platform.get(plat, {"ok": True})))


@pytest.mark.asyncio
async def test_dispatch_full_sweep(monkeypatch):
    import app.services.dmr as DMR
    import app.services.engagement as SVC
    import app.services.slack_notifications as SN
    import app.services.telegram_notify as TN

    fresh = _row_cand(posted_at=dt.datetime(2026, 10, 1, 13, tzinfo=dt.UTC))  # future → age clamps to 0
    drafted = _row_action(platform="linkedin", action="comment", status="pending_human_gate", target_post_id="p1")
    long_draft = _row_action(platform="mastodon", action="comment", status="pending_human_gate", target_post_id="p2")
    no_cand = _row_action(platform="linkedin", action="comment", status="pending_human_gate", target_post_id="gone")
    empty = _row_action(platform="tiktok", action="comment", status="pending_human_gate", target_post_id="p3")
    cand_li = _row_cand(platform="linkedin", post_id="p1", author_name="")
    cand_m = _row_cand(platform="mastodon", post_id="p2")
    cand_t = _row_cand(platform="tiktok", post_id="p3")

    ok_like = _row_action(platform="twitter")
    skip_like = _row_action(platform="instagram", target_author="ig")
    fail_like = _row_action(platform="facebook", target_author="fb")
    no_actor = _row_action(platform="mastodon")

    db = _use_db(
        monkeypatch,
        _DB(
            [
                [fresh],
                [],  # stale human-gate expiry query (none in this fixture)
                [],  # hi-score repost query (none in this fixture)
                [drafted, long_draft, no_cand, empty],
                [cand_li, cand_m, cand_t],  # single cand_by_post prefetch
                [ok_like, skip_like, fail_like, no_actor],
            ]
        ),
    )
    queued = []
    monkeypatch.setattr(SVC, "queue_engagement", AsyncMock(side_effect=lambda c, d: queued.append(c) or {}))
    replies = iter([{"text": '"Sharp take. What about D1?"'}, {"text": "y" * 200}, {"text": "  "}])
    dmr = AsyncMock(side_effect=lambda *a, **k: next(replies))
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    slack = AsyncMock(return_value=(True, None, None))
    monkeypatch.setattr(SN, "_post_slack_text", slack)
    tg = AsyncMock(side_effect=[True, RuntimeError("tg down")])
    monkeypatch.setattr(TN, "send_telegram", tg)
    monkeypatch.setenv("SLACK_ENGAGEMENT_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setenv("SLACK_ENGAGEMENT_CHANNEL_ID", "C1")
    _patch_actors(
        monkeypatch,
        {
            "instagram": {"error": "busy", "skip": True},
            "facebook": {"error": "x" * 100},
        },
    )

    out = await ENG._run(5)

    # 1. scoring
    assert fresh.scored is True
    assert queued[0].posted_seconds_ago == 0
    assert queued[0].meta_data == {"viral": False}  # dispatch forwards stored metadata
    # 2. drafts — quotes stripped, long draft kept, blank → None
    assert drafted.comment_draft == "Sharp take. What about D1?"
    assert long_draft.comment_draft == "y" * 200
    assert empty.comment_draft is None
    assert no_cand.comment_draft is None
    assert dmr.await_count == 3
    prompt = dmr.await_args_list[0].args[0]
    assert "h's post" in prompt  # author_name empty → handle
    # gate pings: one per recent gated row; deep link only for known platforms
    assert slack.await_count == 2
    t0 = slack.await_args_list[0].kwargs
    assert t0["webhook_url"] == "https://hooks.example/x"
    assert t0["channel_id"] == "C1"
    assert "linkedin://feed" in t0["text"]
    t1 = slack.await_args_list[1].kwargs["text"]
    assert "y" * 140 in t1 and "y" * 141 not in t1  # draft truncated to 140 chars
    assert "Open source post" not in t1
    assert tg.await_count == 2
    # 3. dispatch
    assert ok_like.status == "acted" and ok_like.acted_at is not None
    assert skip_like.status == "pending_actor"
    assert fail_like.status == "failed"
    assert no_actor.status == "pending_actor"
    assert out["scored"] == 1
    assert out["drafted"] == 4
    assert out["dispatched"] == ["twitter:like@h"]
    assert out["failed"] == ["ig:busy", "fb:" + "x" * 60, "mastodon:no-actor"]
    assert db.commits == 3


@pytest.mark.asyncio
async def test_dispatch_viral_tiktok_becomes_gated_duet_flag(monkeypatch):
    """Ingest → dispatch path: stored viral meta_data reaches queue_engagement
    and produces a gated duet_flag instead of an auto-like."""
    now = dt.datetime(2026, 10, 1, 12, tzinfo=dt.UTC)
    fresh = _row_cand(platform="tiktok", post_id="tt-viral-1", posted_at=now - dt.timedelta(seconds=7200), meta_data={"views": 12000, "viral": True})
    db = _use_db(monkeypatch, _DB([[fresh], [], [], [], []]))

    out = await ENG._run(5)

    assert fresh.scored is True
    rows = [r for r in db.added if getattr(r, "target_post_id", None) == "tt-viral-1"]
    assert rows and rows[0].action == "duet_flag"
    assert rows[0].status == "pending_human_gate"
    assert out["scored"] == 1


@pytest.mark.asyncio
async def test_cap_skipped_candidate_stays_unscored(monkeypatch):
    """Daily-cap skip is retryable — queued_for_tomorrow must NOT mark the
    candidate scored, or it is consumed permanently without ever acting."""
    import app.services.engagement as SVC

    fresh = _row_cand(platform="linkedin", post_id="li-capped-1")
    _use_db(monkeypatch, _DB([[fresh], [], [], [], []]))
    monkeypatch.setattr(
        SVC,
        "queue_engagement",
        AsyncMock(return_value={"skipped": "daily cap 30 reached", "queued_for_tomorrow": True}),
    )
    _patch_actors(monkeypatch, {})
    out = await ENG._run(2)
    assert fresh.scored is False
    assert out["scored"] == 1  # processed, but left unscored for retry


@pytest.mark.asyncio
async def test_dispatch_alert_failure_is_swallowed(monkeypatch):
    import app.services.dmr as DMR
    import app.services.slack_notifications as SN

    a = _row_action(platform="linkedin", action="comment", status="pending_human_gate")
    _use_db(monkeypatch, _DB([[], [], [], [a], [_row_cand(platform="linkedin")], []]))
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "draft"}))
    monkeypatch.setattr(SN, "_post_slack_text", AsyncMock(side_effect=RuntimeError("slack down")))
    monkeypatch.delenv("SLACK_ENGAGEMENT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SLACK_ENGAGEMENT_CHANNEL_ID", raising=False)
    _patch_actors(monkeypatch, {})
    out = await ENG._run(2)
    assert a.comment_draft == "draft"
    assert out == {"scored": 0, "drafted": 1, "dispatched": [], "failed": []}


class _CountingDB(_DB):
    def __init__(self, results=()):
        super().__init__(results)
        self.queries = 0

    async def execute(self, stmt):
        self.queries += 1
        return await super().execute(stmt)


def _patch_alerts(monkeypatch):
    import app.services.slack_notifications as SN
    import app.services.telegram_notify as TN

    slack = AsyncMock(return_value=(True, None, None))
    monkeypatch.setattr(SN, "_post_slack_text", slack)
    monkeypatch.setattr(TN, "send_telegram", AsyncMock(return_value=True))
    monkeypatch.setenv("SLACK_ENGAGEMENT_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setenv("SLACK_ENGAGEMENT_CHANNEL_ID", "C1")
    return slack


@pytest.mark.asyncio
async def test_gate_ping_sent_once_not_on_every_sweep(monkeypatch):
    """A gated comment is announced in the sweep that drafts it; the next
    sweep (row now has a draft, so it is no longer in drafts_needed) must
    not re-ping <!channel> for it or run any extra gate query."""
    import app.services.dmr as DMR

    slack = _patch_alerts(monkeypatch)
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "nice"}))
    _patch_actors(monkeypatch, {})
    a = _row_action(platform="linkedin", action="comment", status="pending_human_gate")

    _use_db(monkeypatch, _DB([[], [], [], [a], [_row_cand(platform="linkedin")], []]))
    await ENG._run(5)
    assert slack.await_count == 1
    assert "<!channel>" in slack.await_args.kwargs["text"]

    # next beat tick: same row still pending_human_gate, but already drafted
    db2 = _use_db(monkeypatch, _CountingDB([[], [], [], [], []]))
    out = await ENG._run(5)
    assert slack.await_count == 1  # no re-ping
    assert db2.queries == 6  # score, expiry, drafts_needed, gate count, approved-count, dispatch — no 2h gate re-query
    assert out == {"scored": 0, "drafted": 0, "dispatched": [], "failed": []}


@pytest.mark.asyncio
async def test_gate_ping_skips_undrafted_and_truncates(monkeypatch):
    import app.services.dmr as DMR

    slack = _patch_alerts(monkeypatch)
    _patch_actors(monkeypatch, {})
    exact = _row_action(platform="linkedin", action="comment", status="pending_human_gate", target_post_id="p1")
    blank = _row_action(platform="linkedin", action="comment", status="pending_human_gate", target_post_id="p2")
    replies = iter([{"text": "z" * 140}, {"text": ""}])
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(side_effect=lambda *a, **k: next(replies)))
    _use_db(
        monkeypatch,
        _DB(
            [
                [],
                [],  # stale human-gate expiry query
                [],  # hi-score repost query
                [exact, blank],
                [
                    _row_cand(platform="linkedin", post_id="p1"),
                    _row_cand(platform="linkedin", post_id="p2"),
                ],  # single cand_by_post prefetch
                [],
            ]
        ),
    )
    await ENG._run(5)
    assert blank.comment_draft is None
    assert slack.await_count == 1  # blank draft → no ping
    text = slack.await_args.kwargs["text"]
    assert "z" * 140 in text and "…" not in text  # exactly 140 → not truncated


@pytest.mark.asyncio
async def test_stale_human_gate_items_expire(monkeypatch):
    """pending_human_gate rows older than 7d are marked expired each sweep so
    the review queue doesn't accumulate dead drafts."""
    _patch_actors(monkeypatch, {})
    stale = _row_action(platform="linkedin", action="comment", status="pending_human_gate")
    fresh_gate = _row_action(platform="linkedin", action="comment", status="pending_human_gate", target_post_id="p9")
    db = _use_db(monkeypatch, _DB([[], [stale], [], [fresh_gate], [_row_cand(platform="linkedin", post_id="p9")], []]))
    monkeypatch.setattr("app.services.dmr.call_dmr_chat", AsyncMock(return_value={"text": "draft"}))
    await ENG._run(5)
    assert stale.status == "expired"
    assert fresh_gate.status == "pending_human_gate"
    assert db.commits >= 1


@pytest.mark.asyncio
async def test_stale_gated_repost_expires_faster(monkeypatch):
    """Gated reposts carry no draft, so nobody is ever pinged and they
    silently clog the queue for a week. They expire after
    ENGAGE_REPOST_GATE_TTL_H (default 48h) — the paired like already
    delivered the engagement signal at queue time."""
    _patch_actors(monkeypatch, {})
    repost = _row_action(
        platform="linkedin",
        action="repost",
        status="pending_human_gate",
        created_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=72),
    )
    # same stale query, wider predicate — the fixture just returns the row
    db = _use_db(monkeypatch, _DB([[], [repost], [], [], [], [], []]))
    out = await ENG._run(5)
    assert repost.status == "expired"
    assert out["scored"] == 0
    assert db.commits >= 1


@pytest.mark.asyncio
async def test_gated_repost_pinged_once(monkeypatch):
    """A gated repost is announced once (Slack + Telegram) via the
    gate_notified marker — it can then be approved while still fresh."""
    slack = _patch_alerts(monkeypatch)
    _patch_actors(monkeypatch, {})
    repost = _row_action(platform="linkedin", action="repost", status="pending_human_gate")
    notified = _row_action(platform="linkedin", action="repost", status="pending_human_gate", target_author="n", meta_data={"gate_notified": "1"})
    _use_db(monkeypatch, _DB([[], [], [], [repost, notified], [], [], []]))
    await ENG._run(5)
    assert slack.await_count == 1  # only the un-notified repost pings
    assert repost.meta_data["gate_notified"] == "1"
    assert "repost" in slack.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_dispatch_nothing_to_do(monkeypatch):
    _use_db(monkeypatch, _DB([[], [], [], []]))
    _patch_actors(monkeypatch, {})
    out = await ENG._run(1)
    assert out == {"scored": 0, "drafted": 0, "dispatched": [], "failed": []}


# ── X ingest ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ingest_x_no_account_and_empty_token(monkeypatch):
    import app.core.security as sec

    _use_db(monkeypatch, _DB([[]]))
    assert await ING_X._x() == {"error": "no active twitter account"}
    monkeypatch.setattr(sec, "decrypt_token", lambda v: "")
    _use_db(monkeypatch, _DB([[SimpleNamespace(access_token_enc="e", meta_data=None)]]))
    assert await ING_X._x() == {"error": "empty token"}


@pytest.mark.asyncio
async def test_ingest_x_timeline(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    acct = SimpleNamespace(access_token_enc="e", account_id="9", meta_data={"user_id": "9"})
    tweets = [
        {"id": "t1", "author_id": "a1", "text": "hello", "created_at": "2026-10-01T10:00:00Z"},
        {"id": "t2", "created_at": "2026-10-01T11:00:00Z"},
    ]
    calls = _mock_http(monkeypatch, ING_X, lambda r: httpx.Response(200, json={"data": tweets}))
    db = _use_db(monkeypatch, _DB([[acct], [], [SimpleNamespace()]]))
    assert await ING_X._x() == {"new_candidates": 1}
    assert calls[0].url.path == "/2/users/9/timelines/reverse_chronological"
    row = db.added[0]
    assert (row.platform, row.author_handle, row.post_id, row.post_text) == ("twitter", "a1", "t1", "hello")
    assert row.posted_at == dt.datetime(2026, 10, 1, 10, tzinfo=dt.UTC)

    _mock_http(monkeypatch, ING_X, lambda r: httpx.Response(429))
    _use_db(monkeypatch, _DB([[acct]]))
    assert await ING_X._x() == {"error": "x timeline 429"}


@pytest.mark.asyncio
async def test_ingest_x_user_id_fallback_chain(monkeypatch):
    """meta_data.user_id missing → numeric account_id resolves + persists."""
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    acct = SimpleNamespace(access_token_enc="e", account_id="4242", meta_data={})
    calls = _mock_http(monkeypatch, ING_X, lambda r: httpx.Response(200, json={"data": []}))
    db = _use_db(monkeypatch, _DB([[acct]]))
    assert await ING_X._x() == {"new_candidates": 0}
    assert calls[0].url.path == "/2/users/4242/timelines/reverse_chronological"
    assert acct.meta_data["user_id"] == "4242"  # persisted — resolved once
    assert db.commits >= 1

    # /2/users/me fallback when nothing else resolves, also persisted
    acct2 = SimpleNamespace(access_token_enc="e", account_id="not-numeric", meta_data=None)

    def h(req):
        if req.url.path == "/2/users/me":
            return httpx.Response(200, json={"data": {"id": "77"}})
        return httpx.Response(200, json={"data": []})

    calls = _mock_http(monkeypatch, ING_X, h)
    _use_db(monkeypatch, _DB([[acct2]]))
    assert await ING_X._x() == {"new_candidates": 0}
    assert calls[0].url.path == "/2/users/me"
    assert calls[1].url.path == "/2/users/77/timelines/reverse_chronological"
    assert acct2.meta_data["user_id"] == "77"


@pytest.mark.asyncio
async def test_ingest_x_no_user_id(monkeypatch):
    """Nothing resolvable → clear error, no /users/None/ request."""
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    acct = SimpleNamespace(access_token_enc="e", account_id="not-numeric", meta_data={})
    calls = _mock_http(monkeypatch, ING_X, lambda r: httpx.Response(401))
    _use_db(monkeypatch, _DB([[acct]]))
    assert await ING_X._x() == {"error": "no x user id — set meta_data.user_id or a numeric account_id"}
    assert all("users/None" not in c.url.path for c in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_ingest_x_forbidden_records_last_error(monkeypatch, status):
    """401/403 → graceful error + last_error recorded on the account."""
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    acct = SimpleNamespace(access_token_enc="e", account_id="9", meta_data={})
    _mock_http(monkeypatch, ING_X, lambda r: httpx.Response(status))
    db = _use_db(monkeypatch, _DB([[acct]]))
    out = await ING_X._x()
    assert out == {"error": f"x timeline {status} (token lacks access — re-auth needed)"}
    assert acct.meta_data["last_error"] == out["error"]
    assert db.commits == 2  # user_id persist + last_error persist


# ── Facebook groups ingest ─────────────────────────────────────────────


def _fb_bridge(posts, logged_out=False, gate="", start_status=200, nav_status=200):
    # logged_out / gate may be lists consumed in eval order; the last
    # value repeats once the sequence is exhausted.
    out_seq = list(logged_out) if isinstance(logged_out, list | tuple) else None
    gate_seq = list(gate) if isinstance(gate, list | tuple) else None

    def _next(seq, fallback):
        if seq is None:
            return fallback
        return seq.pop(0) if len(seq) > 1 else seq[-1]

    def h(req):
        if req.url.path == "/session/start":
            return httpx.Response(start_status, json={})
        if req.url.path == "/session/navigate":
            return httpx.Response(nav_status, json={})
        if req.url.path == "/session/cookies":
            return httpx.Response(200, json={"added": 1})
        if req.url.path == "/session/evaluate":
            expr = json.loads(req.content)["expression"]
            if expr == ING_FB.LOGGED_OUT_JS:
                return httpx.Response(200, json={"result": _next(out_seq, logged_out)})
            if expr == ING_FB.GROUP_GATE_JS:
                return httpx.Response(200, json={"result": _next(gate_seq, gate)})
            return httpx.Response(200, json={"result": posts})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_ingest_fb_no_groups(monkeypatch):
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", " , ")
    assert await ING_FB._run() == {"skipped": "no FACEBOOK_GROUP_URLS configured"}


@pytest.mark.asyncio
async def test_ingest_fb_browser_busy(monkeypatch):
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    _mock_http(monkeypatch, ING_FB, _bridge("[]", start_fails=True))
    assert await ING_FB._run() == {"skipped": "browser busy"}


@pytest.mark.asyncio
async def test_ingest_fb_bridge_refuses_start(monkeypatch):
    # 409 "Browser busy with twitter session" used to be ignored → silent zero rows
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    calls = _mock_http(monkeypatch, ING_FB, _fb_bridge("[]", start_status=409))
    assert await ING_FB._run() == {"skipped": "browser busy: HTTP 409"}
    assert calls[0].headers["x-platform"] == "facebook"
    assert json.loads(calls[0].content) == {"platform": "facebook"}  # no force=True tear-down


@pytest.mark.asyncio
async def test_ingest_fb_navigate_refused(monkeypatch):
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    _mock_http(monkeypatch, ING_FB, _fb_bridge("[]", nav_status=409))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"skipped": "browser busy: HTTP 409", "new_candidates": 0}


@pytest.mark.asyncio
async def test_ingest_fb_recovers_dead_browser(monkeypatch):
    # login-wait timeout closed the browser: navigate 400 → forced restart → retry
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    seen = {"nav": 0}
    base = _fb_bridge("[]")

    def h(req):
        if req.url.path == "/session/navigate":
            seen["nav"] += 1
            if seen["nav"] == 1:
                return httpx.Response(400, json={})
        return base(req)

    calls = _mock_http(monkeypatch, ING_FB, h)
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"new_candidates": 0, "groups": 1, "no_permalink": 0, "groups_unavailable": []}
    starts = [json.loads(c.content) for c in calls if c.url.path == "/session/start"]
    assert starts == [{"platform": "facebook"}, {"platform": "facebook", "force": True}]


@pytest.mark.asyncio
async def test_ingest_fb_logged_out(monkeypatch):
    import app.services.session_healer as sh

    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    _mock_http(monkeypatch, ING_FB, _fb_bridge("[]", logged_out=True))
    monkeypatch.setattr(sh, "_load_storage_state", AsyncMock(return_value=None))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"skipped": "facebook session logged out", "new_candidates": 0}


@pytest.mark.asyncio
async def test_ingest_fb_groups(monkeypatch):
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a,https://fb.com/groups/b?x=1")
    posts = [
        {"href": "/groups/a/posts/111/?__cft__[0]=AZtoken", "author": "Ana", "txt": "t" * 50},
        {"href": "/permalink.php?story_fbid=222&id=1", "author": "Bo", "txt": "u"},
        {"href": "/groups/a/posts/333", "author": "Dup", "txt": "dup"},
        {"href": "/groups/a/?multi_permalinks=444&x=1", "author": "Di", "txt": "d"},
        {"href": "/cloudless.gr/posts/pfbid0abc", "author": "Page", "txt": "p"},
        {"href": "/permalink.php?story_fbid=555", "author": "Ed", "txt": "e"},
        {"href": "", "author": "", "txt": ""},
        {"href": "https://x/other-link", "author": "Cy"},
        {"href": "/profile.php?__cft__[0]=tok", "author": "Profile"},
    ]
    calls = _mock_http(monkeypatch, ING_FB, _fb_bridge(json.dumps(posts)))
    # group a: 111,222 new, 333 dup, 444, pfbid, 555 new; group b: every lookup dups
    db = _use_db(monkeypatch, _DB([[], [], [object()], [], [], []] + [[object()]] * 6))
    out = await ING_FB._run()
    assert out == {"new_candidates": 5, "groups": 2, "no_permalink": 4, "groups_unavailable": []}
    assert [r.post_id for r in db.added] == [
        "https://www.facebook.com/groups/a/posts/111/",
        "https://www.facebook.com/permalink.php?story_fbid=222&id=1",
        "https://www.facebook.com/groups/a/posts/444/",
        "https://www.facebook.com/cloudless.gr/posts/pfbid0abc/",
        "https://www.facebook.com/permalink.php?story_fbid=555",
    ]
    assert db.added[0].author_name == "Ana" and db.added[0].platform == "facebook"
    navs = [json.loads(c.content)["url"] for c in calls if c.url.path == "/session/navigate"]
    assert navs == [
        "https://fb.com/groups/a?sorting_setting=CHRONOLOGICAL",
        "https://fb.com/groups/b?x=1&sorting_setting=CHRONOLOGICAL",
    ]


@pytest.mark.asyncio
async def test_ingest_fb_empty_eval(monkeypatch):
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    _mock_http(monkeypatch, ING_FB, _fb_bridge(None))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"new_candidates": 0, "groups": 1, "no_permalink": 0, "groups_unavailable": []}


def test_fb_canonical_permalink_and_legacy_ids():
    cp = ING_FB.canonical_permalink
    assert cp("") is None
    assert cp("/groups/g.1/permalink/99/") == "https://www.facebook.com/groups/g.1/posts/99/"
    assert cp("/groups/g/?sorting=x&multi_permalinks=7") == "https://www.facebook.com/groups/g/posts/7/"
    assert cp("https://www.facebook.com/someone/posts/pfbid1?comment_id=3") == "https://www.facebook.com/someone/posts/pfbid1/"
    assert cp("/groups/" + "x" * 130 + "/posts/1") is None
    assert cp("/photo.php?fbid=1") is None
    assert ING_FB.legacy_post_id("/groups/a/posts/111/?x=1") == "111"
    assert ING_FB.legacy_post_id("https://x/other-link") == "https://x/other-link"


def test_fb_posted_at_parsing():
    now = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)
    f = ING_FB._fb_posted_at
    assert f("just now", now) == now
    assert f("2h", now) == now - dt.timedelta(hours=2)
    assert f("3d", now) == now - dt.timedelta(days=3)
    assert f("5 min", now) == now - dt.timedelta(minutes=5)
    assert f("yesterday", now) == now - dt.timedelta(days=1)
    assert f("about an hour", now) == now - dt.timedelta(hours=1)
    assert f("about a day", now) == now - dt.timedelta(days=1)
    assert f("a few minutes", now) == now - dt.timedelta(minutes=3)
    assert f("2 w", now) == now - dt.timedelta(weeks=2)
    assert f("", now) is None
    assert f("sponsored", now) is None
    assert f(None, now) is None


@pytest.mark.asyncio
async def test_ingest_fb_honest_timestamps_and_flags(monkeypatch):
    # Real relative timestamps become real posted_at; missing/unparseable
    # stamps fall back to "definitely stale" and flags stay conservative
    # (no fake connection/followed boosts).
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    before = dt.datetime.now(dt.UTC)
    posts = [
        {"href": "/groups/a/posts/1", "author": "Ana", "txt": "t" * 60, "ts": "2h"},
        {"href": "/groups/a/posts/2", "author": "Bo", "txt": "u" * 60, "ts": "sponsored"},
        {"href": "/groups/a/posts/3", "author": "Cy", "txt": "v" * 60},
    ]
    _mock_http(monkeypatch, ING_FB, _fb_bridge(json.dumps(posts)))
    db = _use_db(monkeypatch, _DB([[], [], []]))
    out = await ING_FB._run()
    assert out["new_candidates"] == 3
    by_id = {r.post_id.rsplit("/", 2)[-2]: r for r in db.added}
    fresh = by_id["1"]
    assert abs((before - fresh.posted_at).total_seconds() - 2 * 3600) < 60
    assert fresh.is_connection is False and fresh.is_followed is False
    for stale_id in ("2", "3"):
        stale = by_id[stale_id]
        assert stale.posted_at < before - dt.timedelta(hours=24)
        assert stale.is_connection is False and stale.is_followed is False


@pytest.mark.asyncio
async def test_ingest_fb_group_unavailable(monkeypatch):
    # Membership-pending / join-wall groups are reported per sweep,
    # not silently counted as zero posts and never treated as an error.
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    g1, g2 = "https://fb.com/groups/pending", "https://fb.com/groups/ok"
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", f"{g1},{g2}")
    posts = [{"href": "/groups/ok/posts/777", "author": "Ana", "txt": "t" * 60}]
    _mock_http(monkeypatch, ING_FB, _fb_bridge(json.dumps(posts), gate=["membership pending", ""]))
    db = _use_db(monkeypatch, _DB([[]]))
    out = await ING_FB._run()
    assert out == {"new_candidates": 1, "groups": 2, "no_permalink": 0, "groups_unavailable": [g1]}
    assert db.added[0].post_id == "https://www.facebook.com/groups/ok/posts/777/"


@pytest.mark.asyncio
async def test_ingest_fb_logged_out_restore(monkeypatch):
    # Logged-out → ONE storage_state cookie transplant into the FB bridge
    # → re-navigate → scrape continues in the same sweep.
    import app.services.session_healer as sh

    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    posts = [{"href": "/groups/a/posts/42", "author": "Ana", "txt": "t" * 60}]
    calls = _mock_http(monkeypatch, ING_FB, _fb_bridge(json.dumps(posts), logged_out=[True, False]))
    monkeypatch.setattr(sh, "_load_storage_state", AsyncMock(return_value={"cookies": [{"name": "c_user", "value": "x"}]}))
    db = _use_db(monkeypatch, _DB([[]]))
    out = await ING_FB._run()
    assert out == {"new_candidates": 1, "groups": 1, "no_permalink": 0, "groups_unavailable": []}
    assert db.added[0].post_id == "https://www.facebook.com/groups/a/posts/42/"
    cookie_calls = [json.loads(c.content) for c in calls if c.url.path == "/session/cookies"]
    assert cookie_calls == [{"cookies": [{"name": "c_user", "value": "x"}]}]
    navs = [json.loads(c.content)["url"] for c in calls if c.url.path == "/session/navigate"]
    assert navs[-1] == "https://fb.com/groups/a?sorting_setting=CHRONOLOGICAL"


@pytest.mark.asyncio
async def test_ingest_fb_logged_out_restore_no_state(monkeypatch):
    # No stored storage_state → nothing injected, existing skip reason.
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    calls = _mock_http(monkeypatch, ING_FB, _fb_bridge("[]", logged_out=True))
    import app.services.session_healer as sh

    monkeypatch.setattr(sh, "_load_storage_state", AsyncMock(return_value=None))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"skipped": "facebook session logged out", "new_candidates": 0}
    assert not any(c.url.path == "/session/cookies" for c in calls)


@pytest.mark.asyncio
async def test_ingest_fb_logged_out_inject_fails(monkeypatch):
    import app.services.session_healer as sh

    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    base = _fb_bridge("[]", logged_out=True)

    def h(req):
        if req.url.path == "/session/cookies":
            return httpx.Response(500, json={})
        return base(req)

    _mock_http(monkeypatch, ING_FB, h)
    monkeypatch.setattr(sh, "_load_storage_state", AsyncMock(return_value={"cookies": [{"name": "c", "value": "v"}]}))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"skipped": "facebook session logged out", "new_candidates": 0}


@pytest.mark.asyncio
async def test_ingest_fb_logged_out_second_group_after_restore(monkeypatch):
    # Restore succeeds for group 1, but group 2 lands on a logged-out page
    # again → only ONE restore per sweep, then the skip reason.
    import app.services.session_healer as sh

    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    g1, g2 = "https://fb.com/groups/a", "https://fb.com/groups/b"
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", f"{g1},{g2}")
    calls = _mock_http(monkeypatch, ING_FB, _fb_bridge("[]", logged_out=[True, False, True]))
    monkeypatch.setattr(sh, "_load_storage_state", AsyncMock(return_value={"cookies": [{"name": "c", "value": "v"}]}))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"skipped": "facebook session logged out", "new_candidates": 0}
    assert [c.url.path for c in calls].count("/session/cookies") == 1


@pytest.mark.asyncio
async def test_ingest_fb_logged_out_persists_after_restore(monkeypatch):
    # Only ONE restore attempt per sweep — still logged out afterwards
    # returns the skip reason (the restore re-check already failed).
    import app.services.session_healer as sh

    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    calls = _mock_http(monkeypatch, ING_FB, _fb_bridge("[]", logged_out=True))
    monkeypatch.setattr(sh, "_load_storage_state", AsyncMock(return_value={"cookies": [{"name": "c", "value": "v"}]}))
    _use_db(monkeypatch, _DB())
    assert await ING_FB._run() == {"skipped": "facebook session logged out", "new_candidates": 0}
    assert [c.url.path for c in calls].count("/session/cookies") == 1


@pytest.mark.asyncio
async def test_restore_fb_session_branches(monkeypatch):
    import app.services.session_healer as sh

    async def _boom(_):
        raise RuntimeError("db down")

    monkeypatch.setattr(sh, "_load_storage_state", _boom)
    assert await ING_FB._restore_fb_session(object(), "u") is False

    async def _none(_):
        return None

    monkeypatch.setattr(sh, "_load_storage_state", _none)
    assert await ING_FB._restore_fb_session(object(), "u") is False

    async def _state(_):
        return {"cookies": [{"name": "c", "value": "v"}]}

    monkeypatch.setattr(sh, "_load_storage_state", _state)

    async def _inj_fail(*a, **k):
        return False

    monkeypatch.setattr(sh, "_bridge_inject_cookies", _inj_fail)
    assert await ING_FB._restore_fb_session(object(), "u") is False

    async def _inj_ok(*a, **k):
        return True

    monkeypatch.setattr(sh, "_bridge_inject_cookies", _inj_ok)
    monkeypatch.setattr(ING_FB, "navigate", AsyncMock(return_value=500))
    assert await ING_FB._restore_fb_session(object(), "u") is False

    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(ING_FB, "navigate", AsyncMock(return_value=200))
    monkeypatch.setattr(ING_FB, "_ev", AsyncMock(return_value=True))
    assert await ING_FB._restore_fb_session(object(), "u") is False
    monkeypatch.setattr(ING_FB, "_ev", AsyncMock(return_value=False))
    assert await ING_FB._restore_fb_session(object(), "u") is True


@pytest.mark.asyncio
async def test_ingest_fb_chat_noise_dropped(monkeypatch):
    # Messenger chat-dock bubbles can't reach EXTRACT_JS (it only scans
    # the feed container), but any that leak through are dropped here.
    monkeypatch.setattr(ING_FB.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("FACEBOOK_GROUP_URLS", "https://fb.com/groups/a")
    posts = [
        {"href": "/groups/a/posts/9", "author": "Bot", "txt": "Hi! Thanks for reaching out. I'm the Cloudless bot"},
        {"href": "/groups/a/posts/8", "author": "Ana", "txt": "real post " + "t" * 50},
    ]
    _mock_http(monkeypatch, ING_FB, _fb_bridge(json.dumps(posts)))
    db = _use_db(monkeypatch, _DB([[]]))
    out = await ING_FB._run()
    assert out == {"new_candidates": 1, "groups": 1, "no_permalink": 0, "groups_unavailable": []}
    assert db.added[0].post_id.endswith("/posts/8/")


# ── Instagram feed ingest ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ingest_ig_busy(monkeypatch):
    _mock_http(monkeypatch, ING_IG, _bridge("[]", start_fails=True))
    assert await ING_IG._run() == {"skipped": "browser busy: ConnectError"}


def _ig_bridge(posts, logged_out=False):
    """IG bridge mock — answers the logged-out probe, then extraction."""

    def h(req):
        if req.url.path == "/session/evaluate":
            expr = json.loads(req.content)["expression"]
            if expr == ING_IG.LOGGED_OUT_JS:
                return httpx.Response(200, json={"result": logged_out})
            return httpx.Response(200, json={"result": posts})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_ingest_ig_logged_out(monkeypatch):
    # A logged-out shared browser used to silently yield zero rows — now
    # an explicit skip so the missing session gets noticed and re-logged.
    monkeypatch.setattr(ING_IG.asyncio, "sleep", _nosleep)
    calls = _mock_http(monkeypatch, ING_IG, _ig_bridge("[]", logged_out=True))
    assert await ING_IG._run() == {"skipped": "instagram session logged out", "new_candidates": 0}
    assert sum(1 for c in calls if c.url.path == "/session/evaluate") == 1  # stops before EXTRACT_JS


@pytest.mark.asyncio
async def test_ingest_ig_feed(monkeypatch):
    monkeypatch.setattr(ING_IG.asyncio, "sleep", _nosleep)
    posts = [
        {"href": "/p/ABCDEF/", "author": "ana", "txt": "hi", "time": "2026-10-01T09:00:00Z"},
        {"href": "/reel/QWERTY/", "author": "bo", "txt": "yo", "time": "garbage"},
        {"href": "/p/XYZ12/", "author": "dup"},
        {"href": "/p/abc/", "author": "short"},
    ]
    _mock_http(monkeypatch, ING_IG, _ig_bridge(json.dumps(posts)))
    db = _use_db(monkeypatch, _DB([[], [], [object()]]))
    assert await ING_IG._run() == {"new_candidates": 2}
    a, b = db.added
    assert (a.post_id, a.author_handle) == ("ABCDEF", "ana")
    assert a.posted_at == dt.datetime(2026, 10, 1, 9, tzinfo=dt.UTC)
    assert b.post_id == "QWERTY"
    assert b.posted_at.tzinfo is not None  # parse failure → now()


# ── LinkedIn feed ingest ───────────────────────────────────────────────


def _li(health, posts_payload):
    def h(req):
        if req.url.path == "/health":
            return httpx.Response(200, json=health)
        body = json.loads(req.content or b"{}")
        if req.url.path == "/debug/eval" and "updatesV2" in (body.get("script") or ""):
            return httpx.Response(200, json=posts_payload)
        return httpx.Response(200, json={"result": "ok"})

    return h


@pytest.mark.asyncio
async def test_ingest_li_wakes_sleeping_sidecar(monkeypatch):
    """Idle-sleep stops the sidecar → connect fails; wake it and retry once."""
    from app.services import stack_ops

    woke = []

    async def fake_wake(name):
        woke.append(name)
        return True

    monkeypatch.setattr(stack_ops, "wake", fake_wake)
    first = {"done": False}

    def h(req):
        if req.url.path == "/health":
            if not first["done"]:
                first["done"] = True
                raise httpx.ConnectError("Name or service not known", request=req)
            return httpx.Response(200, json={"has_session": True})
        body = json.loads(req.content or b"{}")
        if req.url.path == "/debug/eval" and "updatesV2" in (body.get("script") or ""):
            return httpx.Response(200, json={"value": "[]"})
        return httpx.Response(200, json={})

    _mock_http(monkeypatch, ING_LI, h)
    _use_db(monkeypatch, _DB([]))
    assert await ING_LI._run() == {"new_candidates": 0, "person": 0, "skipped": 0}
    assert woke == ["linkedin-browser-sidecar"]


@pytest.mark.asyncio
async def test_ingest_li_sidecar_unreachable(monkeypatch):
    from app.services import stack_ops

    async def fake_wake(name):
        return True

    monkeypatch.setattr(stack_ops, "wake", fake_wake)
    monkeypatch.setenv("LI_SCOUT_SURFACE", "sidecar")

    def h(req):
        raise httpx.ConnectError("Name or service not known", request=req)

    _mock_http(monkeypatch, ING_LI, h)
    assert await ING_LI._run() == {"skipped": "sidecar:unreachable:ConnectError"}


@pytest.mark.asyncio
async def test_ingest_li_sidecar_wake_fails(monkeypatch):
    from app.services import stack_ops

    async def fake_wake(name):
        return False

    monkeypatch.setattr(stack_ops, "wake", fake_wake)
    monkeypatch.setenv("LI_SCOUT_SURFACE", "sidecar")

    def h(req):
        raise httpx.ConnectError("Name or service not known", request=req)

    _mock_http(monkeypatch, ING_LI, h)
    assert await ING_LI._run() == {"skipped": "sidecar:unreachable"}


@pytest.mark.asyncio
async def test_ingest_li_rate_limited_and_no_session(monkeypatch):
    monkeypatch.setenv("LI_SCOUT_SURFACE", "sidecar")
    _mock_http(monkeypatch, ING_LI, _li({"rate_limited": True, "rate_limit_until": "soon"}, {}))
    assert await ING_LI._run() == {"skipped": "sidecar:rate_limited"}
    _mock_http(monkeypatch, ING_LI, _li({"has_session": False}, {}))
    assert await ING_LI._run() == {"skipped": "sidecar:no_session"}


@pytest.mark.asyncio
async def test_ingest_li_feed(monkeypatch):
    posts = [
        # person post via profile nav — qualifies
        {
            "urn": "urn:li:fs_updateV2:(urn:li:activity:7530,MAIN)",
            "share": "urn:li:share:7530",
            "actor": "Ana",
            "who": "Ana • 2nd",
            "nav": "View Ana's profile",
            "age": "3h •  ",
            "text": "a" * 40,
        },
        # person post inside a group — qualifies via the "Name • 2nd" signal
        {
            "urn": "urn:li:fs_updateV2:(urn:li:activity:1,MAIN)",
            "share": "",
            "actor": "Bo",
            "who": "Bo • 3rd",
            "nav": "View group: G",
            "age": "1d •  ",
            "text": "b" * 40,
        },
        # sponsored — skip
        {
            "urn": "urn:li:fs_updateV2:(urn:li:sponsoredContentV2:(urn:li:activity:9,MAIN),X)",
            "share": "urn:li:share:9",
            "actor": "Ad Co",
            "who": "5,000 followers",
            "nav": "View company: Ad Co",
            "age": "Promoted",
            "text": "c" * 80,
        },
        # company post — skip (no person author resolvable)
        {
            "urn": "urn:li:fs_updateV2:(urn:li:activity:2,MAIN)",
            "share": "urn:li:share:2",
            "actor": "BigCo",
            "who": "9,999 followers",
            "nav": "View company: BigCo",
            "age": "2h •  ",
            "text": "d" * 60,
        },
        # own post — skip
        {
            "urn": "urn:li:fs_updateV2:(urn:li:activity:3,MAIN)",
            "share": "urn:li:share:3",
            "actor": "Themistoklis Baltzakis",
            "who": "Themistoklis Baltzakis • 1st",
            "nav": "View Themistoklis Baltzakis's profile",
            "age": "1h •  ",
            "text": "e" * 50,
        },
        # no post id — skip
        {"urn": "", "share": "", "actor": "", "who": "", "nav": "", "age": "", "text": "f" * 60},
    ]
    calls = _mock_http(monkeypatch, ING_LI, _li({"has_session": True}, {"value": json.dumps(posts)}))
    db = _use_db(monkeypatch, _DB([[], []]))
    assert await ING_LI._run() == {"new_candidates": 2, "person": 2, "skipped": 4}
    after = dt.datetime.now(dt.UTC)
    a, b = (r for r in db.added if getattr(r, "post_id", None))  # candidates (prospect rows share db.added)
    assert a.post_id == "urn:li:share:7530" and a.author_name == "Ana"
    assert a.platform == "linkedin" and a.is_followed is True
    assert after - a.posted_at >= dt.timedelta(hours=3)
    assert b.post_id == "urn:li:activity:1" and b.author_name == "Bo"
    assert after - b.posted_at >= dt.timedelta(days=1)
    assert sum(1 for r in calls if r.url.path == "/debug/eval") == 1


@pytest.mark.asyncio
async def test_ingest_li_dedup(monkeypatch):
    posts = [{"share": "urn:li:share:9", "who": "Zed • 2nd", "nav": "View Zed's profile", "age": "5m •  ", "text": "x" * 40}]
    _mock_http(monkeypatch, ING_LI, _li({"has_session": True}, {"value": json.dumps(posts)}))
    db = _use_db(monkeypatch, _DB([[object()]]))  # post_id already ingested
    assert await ING_LI._run() == {"new_candidates": 0, "person": 0, "skipped": 0}
    assert db.added == []


@pytest.mark.asyncio
async def test_ingest_li_result_list_payload(monkeypatch):
    posts_payload = {"result": [{"share": "urn:li:share:9", "who": "Zed • 2nd", "nav": "View Zed's profile", "age": "5m •  ", "text": "x" * 40}]}
    _mock_http(monkeypatch, ING_LI, _li({"has_session": True}, posts_payload))
    db = _use_db(monkeypatch, _DB([[]]))
    assert await ING_LI._run() == {"new_candidates": 1, "person": 1, "skipped": 0}
    cands = [r for r in db.added if getattr(r, "post_id", None)]
    assert cands[0].post_id == "urn:li:share:9"


# ── _LISurface bridge lane ──────────────────────────────────────────────


class _FakeBridge:
    """Stand-in for the bridge client _LISurface drives — queued
    location.href probes, one canned eval payload, records navs/evals."""

    def __init__(self, urls, payload):
        self._urls = list(urls)
        self._payload = payload
        self.evals: list[str] = []
        self.navs: list[str] = []

    async def evaluate(self, expr, **_kw):
        self.evals.append(expr)
        if "location.href" in expr:
            return {"result": self._urls.pop(0) if self._urls else "https://www.linkedin.com/feed/"}
        return {"result": self._payload}

    async def navigate(self, url):
        self.navs.append(url)


class _FakeBrowserSession:
    """Stand-in for BrowserSession — async CM yielding the fake bridge
    (or raising on acquire to model contention/outage)."""

    def __init__(self, bridge=None, exc=None):
        self._bridge = bridge
        self._exc = exc
        self.exited = False

    async def __aenter__(self):
        if self._exc:
            raise self._exc
        return self._bridge

    async def __aexit__(self, *_a):
        self.exited = True


def _pin_bridge(monkeypatch, session):
    """Point _try_bridge's lazy imports at the fakes."""
    monkeypatch.setattr(
        "app.services.browser_orchestrator.BrowserSession",
        lambda *a, **kw: session,
    )
    monkeypatch.setattr(
        "app.services.browser_bridge.BrowserBridgeClient",
        lambda *a, **kw: object(),
    )
    monkeypatch.setattr(
        "app.core.config.get_settings",
        lambda: SimpleNamespace(BROWSER_BRIDGE_URL="http://bridge"),
    )


@pytest.mark.asyncio
async def test_ingest_li_bridge_lane(monkeypatch):
    """Default bridge-first order: feed ingest evaluates on the minting
    browser, navigating to /feed when the page isn't on LinkedIn."""
    monkeypatch.setenv("LI_SCOUT_SURFACE", "bridge")
    monkeypatch.setattr(ING_LI.asyncio, "sleep", _nosleep)
    bridge = _FakeBridge(
        ["about:blank", "https://www.linkedin.com/feed/"],
        [{"share": "urn:li:share:9", "who": "Zed • 2nd", "nav": "View Zed's profile", "age": "5m •  ", "text": "x" * 40}],
    )
    bs = _FakeBrowserSession(bridge)
    _pin_bridge(monkeypatch, bs)
    _use_db(monkeypatch, _DB([[]]))
    assert await ING_LI._run() == {"new_candidates": 1, "person": 1, "skipped": 0}
    assert bridge.navs == ["https://www.linkedin.com/feed/"]
    assert "updatesV2" in bridge.evals[-1]
    assert bs.exited is True


@pytest.mark.asyncio
async def test_ingest_li_bridge_fail_falls_back(monkeypatch):
    """Bridge acquire failure drops to the sidecar surface."""
    monkeypatch.delenv("LI_SCOUT_SURFACE", raising=False)
    _pin_bridge(monkeypatch, _FakeBrowserSession(exc=ConnectionError("busy")))
    posts_payload = {"result": [{"share": "urn:li:share:9", "who": "Zed • 2nd", "nav": "View Zed's profile", "age": "5m •  ", "text": "x" * 40}]}
    _mock_http(monkeypatch, ING_LI, _li({"has_session": True}, posts_payload))
    _use_db(monkeypatch, _DB([[]]))
    assert await ING_LI._run() == {"new_candidates": 1, "person": 1, "skipped": 0}


@pytest.mark.asyncio
async def test_ingest_li_bridge_login_wall_and_dead_sidecar(monkeypatch):
    """Login wall on the bridge + dead sidecar surfaces both reasons."""
    monkeypatch.delenv("LI_SCOUT_SURFACE", raising=False)
    wall = _FakeBridge(["https://www.linkedin.com/login?session_redirect=x"], None)
    _pin_bridge(monkeypatch, _FakeBrowserSession(wall))
    _mock_http(monkeypatch, ING_LI, _li({"has_session": False}, {}))
    assert await ING_LI._run() == {"skipped": "bridge:login_wall+sidecar:no_session"}


# ── TikTok tag ingest ──────────────────────────────────────────────────


def test_tt_views_parser():
    assert ING_TT._views("1.5M") == 1_500_000
    assert ING_TT._views("12K") == 12_000
    assert ING_TT._views("2B") == 2_000_000_000
    assert ING_TT._views("812") == 812
    assert ING_TT._views("") == 0
    assert ING_TT._views(None) == 0


def _tt_sidecar(posts_result=None, has_session=True, blocked=False, state_result=None, extract_result=None, browse_fails=None):
    """Mock the dedicated tiktok-browser-sidecar API (/health + /browse + /evaluate).

    ``posts_result`` is a shortcut for ``extract_result``; ``state_result``
    feeds the SIGI/UNIVERSAL fallback eval. ``browse_fails`` is an optional
    predicate on the browse URL — truthy → the POST raises.
    """

    if extract_result is None:
        extract_result = posts_result

    def h(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"has_session": has_session})
        if req.url.path == "/browse":
            url = json.loads(req.content)["url"]
            if browse_fails and browse_fails(url):
                raise httpx.ConnectError("refused", request=req)
            return httpx.Response(200, json={"url": url, "logged_in": True})
        if req.url.path == "/evaluate":
            expr = json.loads(req.content)["expression"]
            if expr == ING_TT.BLOCKED_JS:
                return httpx.Response(200, json={"result": blocked})
            if expr == ING_TT.STATE_JS:
                return httpx.Response(200, json={"result": state_result})
            return httpx.Response(200, json={"result": extract_result})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_ingest_tt_no_session(monkeypatch):
    _mock_http(monkeypatch, ING_TT, _tt_sidecar(has_session=False))
    assert await ING_TT._run() == {"skipped": "no-session"}


@pytest.mark.asyncio
async def test_ingest_tt_sidecar_unreachable(monkeypatch):
    def h(req):
        raise httpx.ConnectError("refused", request=req)

    _mock_http(monkeypatch, ING_TT, h)
    assert await ING_TT._run() == {"skipped": "sidecar unreachable"}


@pytest.mark.asyncio
async def test_ingest_tt_tags(monkeypatch):
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "#serverless, ,ai")
    posts = [
        {"href": "/@a/video/111", "author": "a", "txt": "hot", "views": "12K"},
        # absolute href with tracking params — the old regex dropped these
        {"href": "https://www.tiktok.com/@b/video/222?_r=1&_t=zzz", "author": "b", "views": "900"},
        {"href": "/@c/photo/9"},  # not a video
        {"href": "/@d/video/333"},
        {"href": "/tag/serverless"},  # tag link, no video id
    ]
    calls = _mock_http(monkeypatch, ING_TT, _tt_sidecar(json.dumps(posts)))
    # tag1: 111 new, 222 new, 333 dup; tag2: all dup
    db = _use_db(monkeypatch, _DB([[], [], [object()], [object()], [object()], [object()]]))
    assert await ING_TT._run() == {"new_candidates": 2}
    a, b = db.added
    assert a.post_id == "https://www.tiktok.com/@a/video/111"
    assert a.author_handle == "a"
    assert a.meta_data == {"views": 12000, "viral": True, "source_tag": "serverless"}
    assert b.post_id == "https://www.tiktok.com/@b/video/222"
    assert b.meta_data["viral"] is False
    browses = [json.loads(c.content)["url"] for c in calls if c.url.path == "/browse"]
    assert browses == ["https://www.tiktok.com/tag/serverless", "https://www.tiktok.com/tag/ai"]


@pytest.mark.asyncio
async def test_ingest_tt_legacy_dedup(monkeypatch):
    """A row stored pre-permalink (/@u/video/<id>) is not re-ingested."""
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "one")
    posts = [{"href": "/@a/video/111", "author": "a"}]
    _mock_http(monkeypatch, ING_TT, _tt_sidecar(json.dumps(posts)))
    db = _use_db(monkeypatch, _DB([[object()]]))  # legacy-form row already exists
    assert await ING_TT._run() == {"new_candidates": 0}
    assert db.added == []


@pytest.mark.asyncio
async def test_ingest_tt_blocked_wall(monkeypatch):
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "one,two")
    _mock_http(monkeypatch, ING_TT, _tt_sidecar(blocked=True))
    _use_db(monkeypatch, _DB())
    assert await ING_TT._run() == {"skipped": "tiktok session blocked: login-or-captcha wall", "new_candidates": 0}


@pytest.mark.asyncio
async def test_ingest_tt_state_fallback(monkeypatch):
    """Empty DOM pass → items recovered from SIGI_STATE JSON blob."""
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "one")
    sigi = {
        "ItemModule": {
            "444": {"id": "444", "desc": "state vid", "author": "carol", "stats": {"playCount": 7700}},
            "555": {"id": "555", "desc": "obj author", "author": {"uniqueId": "dan"}},
            "x": {"id": "notanid", "author": "no"},
        }
    }
    universal = {
        "__DEFAULT_SCOPE__": {
            "webapp.tag-detail": {
                "itemList": [{"id": "666", "authorName": "erin", "statsV2": {"playCount": 12}}],
            }
        }
    }
    state = json.dumps([json.dumps(sigi), json.dumps(universal)])
    _mock_http(monkeypatch, ING_TT, _tt_sidecar("[]", state_result=state))
    db = _use_db(monkeypatch, _DB([[], [], []]))
    assert await ING_TT._run() == {"new_candidates": 3}
    assert [r.post_id for r in db.added] == [
        "https://www.tiktok.com/@carol/video/444",
        "https://www.tiktok.com/@dan/video/555",
        "https://www.tiktok.com/@erin/video/666",
    ]
    assert db.added[0].meta_data["views"] == 7700 and db.added[0].meta_data["viral"] is True
    assert db.added[1].meta_data["views"] == 0


@pytest.mark.asyncio
async def test_ingest_tt_wrong_navigation_surface_is_not_scraped(monkeypatch):
    """A failed/refused tag navigation must not turn the browser's previous
    page into hashtag candidates — notification pages carry video links too."""
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "serverless")
    posts = [{"href": "/@someone/video/111", "author": "someone", "txt": "real tag post"}]
    base = _tt_sidecar(json.dumps(posts))

    def h(req):
        if req.url.path == "/browse":
            return httpx.Response(200, json={"url": "https://www.tiktok.com/notifications", "logged_in": True})
        return base(req)

    calls = _mock_http(monkeypatch, ING_TT, h)
    db = _use_db(monkeypatch, _DB())
    assert await ING_TT._run() == {"new_candidates": 0}
    assert db.added == []
    assert not any(c.url.path == "/evaluate" for c in calls)


@pytest.mark.asyncio
async def test_ingest_tt_drops_notification_card_noise(monkeypatch):
    """Notification-card activity text is not post copy even when the card
    links to a real video; it must never become an engagement candidate."""
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "serverless")
    posts = [
        {"href": "/@123456789/video/111", "author": "123456789", "txt": "Alice liked your video. · 13h"},
        {"href": "/@realcreator/video/222", "author": "realcreator", "txt": "serverless build notes"},
    ]
    _mock_http(monkeypatch, ING_TT, _tt_sidecar(json.dumps(posts)))
    db = _use_db(monkeypatch, _DB([[]]))
    assert await ING_TT._run() == {"new_candidates": 1}
    assert db.added[0].author_handle == "realcreator"


@pytest.mark.asyncio
async def test_ingest_tt_browse_failure_continues(monkeypatch):
    """A tag page that refuses to load is skipped, not fatal."""
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "dead,alive")
    posts = [{"href": "/@a/video/111", "author": "a"}]
    _mock_http(monkeypatch, ING_TT, _tt_sidecar(json.dumps(posts), browse_fails=lambda u: "dead" in u))
    db = _use_db(monkeypatch, _DB([[]]))
    assert await ING_TT._run() == {"new_candidates": 1}
    assert db.added[0].meta_data["source_tag"] == "alive"


@pytest.mark.asyncio
async def test_ingest_tt_unparseable_extract_falls_back(monkeypatch):
    """Broken EXTRACT_JS output drops to the state-blob lane."""
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.setenv("TIKTOK_TARGET_TAGS", "one")
    state = json.dumps([json.dumps({"ItemModule": {"7": {"id": "7", "author": "g"}}})])
    _mock_http(monkeypatch, ING_TT, _tt_sidecar("{broken", state_result=state))
    db = _use_db(monkeypatch, _DB([[]]))
    assert await ING_TT._run() == {"new_candidates": 1}
    assert db.added[0].post_id == "https://www.tiktok.com/@g/video/7"


@pytest.mark.asyncio
async def test_ingest_tt_default_tags_empty_eval(monkeypatch):
    monkeypatch.setattr(ING_TT.asyncio, "sleep", _nosleep)
    monkeypatch.delenv("TIKTOK_TARGET_TAGS", raising=False)
    calls = _mock_http(monkeypatch, ING_TT, _tt_sidecar(None))
    _use_db(monkeypatch, _DB())
    assert await ING_TT._run() == {"new_candidates": 0}
    assert sum(1 for c in calls if c.url.path == "/browse") == 3  # capped


def test_tt_canonical_video_url_and_legacy():
    cv = ING_TT.canonical_video_url
    assert cv("") is None
    assert cv("/@u.ser/video/123") == "https://www.tiktok.com/@u.ser/video/123"
    assert cv("https://www.tiktok.com/@u/video/123?_r=1&_t=x") == "https://www.tiktok.com/@u/video/123"
    assert cv("/@u/photo/1") is None
    assert cv("/tag/x") is None
    assert cv("/@u/video/abc") is None  # non-numeric id
    assert cv("/@" + "x" * 100 + "/video/1") is None  # permalink over the column cap
    assert ING_TT.legacy_post_id("/@u/video/123") == "/@u/video/123"
    assert ING_TT.legacy_post_id("https://www.tiktok.com/@u/video/123?x=1") == "/@u/video/123"
    assert ING_TT.legacy_post_id("/tag/x") == ""


def test_tt_posts_from_state_fixtures():
    assert ING_TT._posts_from_state(None) == []
    assert ING_TT._posts_from_state("not-json") == []
    assert ING_TT._posts_from_state(json.dumps({"o": 1})) == []  # not a list
    assert ING_TT._posts_from_state(json.dumps(["{broken"])) == []  # bad blob skipped
    items = ING_TT._posts_from_state(json.dumps([json.dumps({"ItemModule": {"1": {"id": "1", "author": "h", "stats": {"playCount": 5}}}})]))
    assert items == [{"href": "/@h/video/1", "author": "h", "pid": "1", "txt": "", "views": "5"}]


def test_tt_state_item_edge_cases():
    si = ING_TT._state_item
    assert si("not-a-dict") is None
    assert si({"id": "abc", "author": "h"}) is None  # non-numeric id
    assert si({"id": "1"}) is None  # no author at all
    assert si({"id": "1", "author": {"name": "no-uid"}}) is None  # author obj without uniqueId/id
    assert si({"id": "1", "author": 42}) is None  # non-str author survives
    assert si({"id": "1", "stats": "broken", "author": "h"})["views"] == "0"  # non-dict stats


def test_tt_walk_state_depth_guard():
    deep = cur = {}
    for _ in range(20):
        cur["n"] = {}
        cur = cur["n"]
    cur["id"] = "9"
    cur["author"] = "deep"
    assert ING_TT._posts_from_state(json.dumps([json.dumps(deep)])) == []


# ── tiers + ledger ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_connection_tiers(monkeypatch):
    def c(handle, tier, **kw):
        base = dict(author_handle=handle, connection_tier=tier, in_crm=False, is_connection=False, is_followed=False)
        base.update(kw)
        return SimpleNamespace(**base)

    crm = c("crm", "low", in_crm=True)
    reciprocal = c("rec", "medium")
    conn = c("conn", "low", is_connection=True)
    cold = c("cold", "medium")
    same = c("same", "low")
    _use_db(monkeypatch, _DB([[("rec", 2), ("conn", 1)], [], [crm, reciprocal, conn, cold, same]]))
    assert await TIERS._run() == {"high": 2, "medium": 1, "low": 1}
    assert [x.connection_tier for x in (crm, reciprocal, conn, cold, same)] == ["high", "high", "medium", "low", "low"]


@pytest.mark.asyncio
async def test_tiers_replied_author_becomes_high_and_marks_prospect(monkeypatch):
    """Inbound reciprocity: an author who commented on OUR posts
    (commenter_text reply rows) earns the 'high' tier even without our
    outbound volume, and their registry row records engaged_back."""

    def c(handle, tier, **kw):
        base = dict(author_handle=handle, connection_tier=tier, in_crm=False, is_connection=False, is_followed=False)
        base.update(kw)
        return SimpleNamespace(**base)

    fan = c("Fan Person", "low")
    cold = c("cold", "low")
    prospect = SimpleNamespace(handle="fan person", signals={"seen_posts": 3})
    # queries: outbound volume → replied-authors → candidates → prospect lookup
    _use_db(monkeypatch, _DB([[("rec", 2)], [("Fan Person",), ("   ",)], [fan, cold], [prospect]]))
    assert await TIERS._run() == {"high": 1, "medium": 0, "low": 0}
    assert fan.connection_tier == "high"
    assert cold.connection_tier == "low"
    assert prospect.signals["engaged_back"] is True


@pytest.mark.asyncio
async def test_compact_ledger(monkeypatch):
    db = _use_db(monkeypatch, _DB([_Res(rowcount=4), _Res(rowcount=7)]))
    assert await ARCH._run(30) == {"actions_pruned": 4, "candidates_pruned": 7}
    assert db.commits == 1


@pytest.mark.asyncio
async def test_dispatch_draft_fails_quality_gate(monkeypatch):
    """A comment draft scoring below the SEO/NLP floor is retried once, then
    parked as quality_failed instead of reaching the gate/dispatch."""
    import app.services.dmr as DMR

    monkeypatch.setenv("ENGAGE_MIN_SCORE", "80")
    monkeypatch.setenv("DRAFT_MIN_SCORE", "80")
    slack = _patch_alerts(monkeypatch)
    dmr = AsyncMock(return_value={"text": "word " * 40})
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    _patch_actors(monkeypatch, {})
    a = _row_action(platform="linkedin", action="comment", status="pending_human_gate")

    _use_db(monkeypatch, _DB([[], [], [], [a], [_row_cand(platform="linkedin")], []]))
    out = await ENG._run(5)

    assert a.status == "quality_failed"
    assert a.comment_draft is None
    assert dmr.await_count == 2  # one retry with score feedback
    assert "Previous draft scored" in dmr.await_args_list[1].args[0]
    assert slack.await_count == 0  # failed drafts are never announced
    assert out["drafted"] == 1


@pytest.mark.asyncio
async def test_dispatch_autoapproves_high_score_reposts(monkeypatch):
    """Repost actions at/above the gate score skip human review entirely —
    only when COMMENT_REQUIRE_APPROVAL=false restores the legacy dial.
    They re-enter dispatch as 'pending' with an autopilot marker — bare
    'approved' is reserved for explicit human approval."""
    monkeypatch.setenv("COMMENT_REQUIRE_APPROVAL", "false")
    hi = _row_action(platform="linkedin", action="repost", status="pending_human_gate", score=9.5)
    db = _use_db(monkeypatch, _DB([[], [], [hi], [], []]))
    await ENG._run(5)
    assert hi.status == "pending"
    assert hi.meta_data["approved_via"] == "autopilot"
    assert db.commits >= 1


@pytest.mark.asyncio
async def test_dispatch_repost_stays_gated_when_approval_required(monkeypatch):
    """Default COMMENT_REQUIRE_APPROVAL=true: even a 9.5-score repost keeps
    waiting for a human — AUTONOMY_LEVEL-style auto-approval is off."""
    monkeypatch.delenv("COMMENT_REQUIRE_APPROVAL", raising=False)
    hi = _row_action(platform="linkedin", action="repost", status="pending_human_gate", score=9.5)
    _use_db(monkeypatch, _DB([[], [], [hi], [], []]))
    await ENG._run(5)
    assert hi.status == "pending_human_gate"


# ── approved-status dispatch safety + last_error ───────────────────────


@pytest.mark.asyncio
async def test_dispatch_approved_needs_human_marker(monkeypatch):
    """status='approved' dispatches ONLY with meta_data.approved_via='human';
    a bare 'approved' row is never sent and stays untouched."""
    _patch_actors(monkeypatch, {"linkedin": {"ok": True}})
    human = _row_action(platform="linkedin", action="like", status="approved", meta_data={"approved_via": "human"})
    bare = _row_action(platform="linkedin", action="like", status="approved", target_author="stranded", meta_data={})
    _use_db(monkeypatch, _DB([[], [], [], [], [human, bare]]))
    out = await ENG._run(5)
    assert human.status == "acted"
    assert bare.status == "approved"  # inert — never reached the actor
    assert out["dispatched"] == ["linkedin:like@h"]


@pytest.mark.asyncio
async def test_dispatch_warns_once_on_unmarked_approved(monkeypatch, caplog):
    import logging

    _patch_actors(monkeypatch, {})
    _use_db(monkeypatch, _DB([[], [], [], [], []], counts=[8]))
    with caplog.at_level(logging.WARNING, logger="app.worker.tasks.engagement"):
        await ENG._run(5)
    hits = [r for r in caplog.records if "approved" in r.getMessage() and "human" in r.getMessage()]
    assert len(hits) == 1 and "8" in hits[0].getMessage()


@pytest.mark.asyncio
async def test_dispatch_records_redacted_last_error(monkeypatch):
    """Actor failures persist meta_data.last_error with URLs/tokens stripped
    and the text capped at 200 chars — on both skip and hard-fail paths."""
    _patch_actors(
        monkeypatch,
        {
            "facebook": {"error": "boom access_token=SECRETabc " + "y" * 300},
            "instagram": {"error": "see https://fb.com/x?token=zzz", "skip": True},
        },
    )
    fb = _row_action(platform="facebook", action="like", status="pending", target_author="fb")
    ig = _row_action(platform="instagram", action="like", status="pending", target_author="ig")
    _use_db(monkeypatch, _DB([[], [], [], [], [fb, ig]]))
    await ENG._run(5)
    assert fb.status == "failed"
    le = fb.meta_data["last_error"]
    assert "SECRETabc" not in le and "access_token=<redacted>" in le and len(le) <= 200
    assert ig.status == "pending_actor"  # skip_count 1 < 12
    assert ig.meta_data["last_error"] == "see <url>"
    assert ig.meta_data["skip_count"] == 1


# ── serena_review gate lane ────────────────────────────────────────────


def _gated_comment(**kw):
    base = dict(
        platform="linkedin",
        action="comment",
        status="pending_human_gate",
        comment_draft="nice take on the endpointing tweak",
        meta_data={},
        score=9.0,
    )
    base.update(kw)
    return _row_action(**base)


@pytest.mark.asyncio
async def test_serena_review_approve_promotes_and_dispatches(monkeypatch):
    """APPROVE + score>=7 promotes to 'pending' (approved_via='serena_review')
    and the dispatch gate accepts the lane — the comment acts the same sweep."""
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {"linkedin": {"ok": True}})
    a = _gated_comment()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="endpointing tweak notes")
    _use_db(monkeypatch, _DB([[], [], [], [a], [cand], [cand], [], [a], [cand]]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    dmr = AsyncMock(return_value={"text": "APPROVE"})
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    out = await ENG._run(5)
    assert a.status == "acted"
    assert a.meta_data["approved_via"] == "serena_review"
    assert "linkedin:comment@h" in out["dispatched"]


@pytest.mark.asyncio
async def test_serena_review_reject_parks_skipped(monkeypatch):
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_comment()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="endpointing tweak notes")
    _use_db(monkeypatch, _DB([[], [], [], [a], [cand], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "REJECT"}))
    await ENG._run(5)
    assert a.status == "skipped"
    assert a.meta_data["skip_reason"] == "serena_review: rejected by brand-voice rubric"


@pytest.mark.asyncio
async def test_serena_review_escalate_stays_gated(monkeypatch):
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_comment()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="endpointing tweak notes")
    _use_db(monkeypatch, _DB([[], [], [], [a], [cand], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "ESCALATE"}))
    await ENG._run(5)
    assert a.status == "pending_human_gate"


@pytest.mark.asyncio
async def test_serena_review_low_score_approve_stays_gated(monkeypatch):
    """APPROVE below ENGAGE_SERENA_APPROVE_MIN_SCORE keeps the row for a human."""
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_comment(score=5.0)
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="endpointing tweak notes")
    _use_db(monkeypatch, _DB([[], [], [], [a], [cand], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "APPROVE"}))
    await ENG._run(5)
    assert a.status == "pending_human_gate"


@pytest.mark.asyncio
async def test_serena_review_dmr_error_leaves_gated(monkeypatch, caplog):
    """DMR down → break out, everything stays gated for the next sweep."""
    import logging

    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_comment()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="endpointing tweak notes")
    _use_db(monkeypatch, _DB([[], [], [], [a], [cand], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(side_effect=RuntimeError("dmr down")))
    with caplog.at_level(logging.WARNING, logger="app.worker.tasks.engagement"):
        await ENG._run(5)
    assert a.status == "pending_human_gate"
    assert any("serena_review dmr error" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_serena_review_malformed_draft_preflight_skips(monkeypatch):
    """A stored draft that fails preflight parks as skipped without a DMR call."""
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_comment(comment_draft='{"broken":')
    _use_db(monkeypatch, _DB([[], [], [], [a], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    dmr = AsyncMock()
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    await ENG._run(5)
    assert a.status == "skipped"
    assert a.meta_data["skip_reason"].startswith("serena_review preflight:")
    assert dmr.await_count == 0


# ── serena repost review lane ──────────────────────────────────────────


def _gated_repost(**kw):
    base = dict(
        platform="linkedin",
        action="repost",
        status="pending_human_gate",
        comment_draft=None,
        meta_data={"gate_notified": "1"},
        score=9.0,
    )
    base.update(kw)
    return _row_action(**base)


@pytest.mark.asyncio
async def test_serena_repost_review_approve_promotes_and_dispatches(monkeypatch):
    """APPROVE promotes a gated repost to 'pending' (approved_via='serena_review')
    and the dispatch guard accepts the lane — the repost acts the same sweep."""
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {"linkedin": {"ok": True}})
    a = _gated_repost()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="cloud cost reduction notes")
    # slots: fresh, stale-expire, hi-autoapprove, gated_comments, gated_reposts,
    #        review-cand, gated_rows, dispatch rows
    _use_db(monkeypatch, _DB([[], [], [], [], [a], [cand], [], [a]]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "APPROVE"}))
    out = await ENG._run(5)
    assert a.status == "acted"
    assert a.meta_data["approved_via"] == "serena_review"
    assert "linkedin:repost@h" in out["dispatched"]


@pytest.mark.asyncio
async def test_serena_repost_review_reject_parks_skipped(monkeypatch):
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_repost()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="my cat did a funny")
    _use_db(monkeypatch, _DB([[], [], [], [], [a], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "REJECT"}))
    await ENG._run(5)
    assert a.status == "skipped"
    assert a.meta_data["skip_reason"] == "serena_review: repost rejected by amplification rubric"


@pytest.mark.asyncio
async def test_serena_repost_review_missing_candidate_skips_without_dmr(monkeypatch):
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_repost()
    _use_db(monkeypatch, _DB([[], [], [], [], [a], [], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "1")
    dmr = AsyncMock()
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    await ENG._run(5)
    assert a.status == "skipped"
    assert a.meta_data["skip_reason"] == "serena_review: repost source post unavailable"
    assert dmr.await_count == 0


@pytest.mark.asyncio
async def test_serena_repost_review_escalate_stays_gated(monkeypatch):
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_repost()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="cloud cost reduction notes")
    _use_db(monkeypatch, _DB([[], [], [], [], [a], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "1")
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": "ESCALATE"}))
    await ENG._run(5)
    assert a.status == "pending_human_gate"


@pytest.mark.asyncio
async def test_serena_repost_review_dmr_error_stays_gated(monkeypatch):
    """DMR failure leaves the repost gated for the next sweep — never rejected
    or approved on inference infrastructure noise."""
    import app.services.dmr as DMR

    _patch_actors(monkeypatch, {})
    a = _gated_repost()
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="cloud cost reduction notes")
    _use_db(monkeypatch, _DB([[], [], [], [], [a], [cand], [], []]))
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "1")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "1")
    dmr = AsyncMock(side_effect=RuntimeError("dmr down"))
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    await ENG._run(5)
    assert a.status == "pending_human_gate"
    assert dmr.await_count == 1


def test_redact_error_unit():
    assert ENG._redact_error(None) == ""
    assert ENG._redact_error("") == ""
    assert ENG._redact_error("see https://x.com/a?b=1 now") == "see <url> now"
    assert "tok123" not in ENG._redact_error("auth_token=tok123 failed")
    assert ENG._redact_error("auth_token=tok123 failed") == "auth_token=<redacted> failed"
    assert ENG._redact_error("password: hunter2 nope") == "password=<redacted> nope"
    assert ENG._redact_error("a\n\n   b\tc") == "a b c"
    assert len(ENG._redact_error("x" * 500)) == 200


# ── Instagram non-forcing session start ────────────────────────────────


@pytest.mark.asyncio
async def test_ingest_ig_bridge_refuses_start(monkeypatch):
    """409 busy = retry later — routine IG ingest must not force-restart the
    shared engagement-browser."""

    def h(req):
        if req.url.path == "/session/start":
            return httpx.Response(409, json={})
        return httpx.Response(200, json={})

    calls = _mock_http(monkeypatch, ING_IG, h)
    assert await ING_IG._run() == {"skipped": "browser busy: HTTP 409"}
    assert json.loads(calls[0].content) == {"platform": "instagram"}  # no force=True


@pytest.mark.asyncio
async def test_ingest_ig_start_has_no_force_flag(monkeypatch):
    monkeypatch.setattr(ING_IG.asyncio, "sleep", _nosleep)
    posts = [{"href": "/p/ABCDEF/", "author": "ana", "txt": "hi", "time": "2026-10-01T09:00:00Z"}]
    calls = _mock_http(monkeypatch, ING_IG, _bridge(json.dumps(posts)))
    _use_db(monkeypatch, _DB([[]]))
    assert await ING_IG._run() == {"new_candidates": 1}
    starts = [json.loads(c.content) for c in calls if c.url.path == "/session/start"]
    assert starts == [{"platform": "instagram"}]


@pytest.mark.asyncio
async def test_dispatch_transport_error_does_not_starve_other_platforms(monkeypatch):
    """One lane's dead sidecar socket must not abort the whole sweep.

    Regression: linkedin_actor._health() raised httpx.ReadError which escaped
    the per-row ``except InterfaceError`` and killed dispatch_engagements —
    every later platform's pending rows starved behind the LinkedIn lane.
    """
    li_row = _row_action(platform="linkedin", action="like", target_author="li-prospect")
    tt_row = _row_action(platform="tiktok", action="like", target_author="tt-fan")

    _use_db(monkeypatch, _DB([[], [], [], [], [li_row, tt_row]]))

    from app.services.engagement_actors import linkedin_actor, tiktok_actor

    monkeypatch.setattr(
        linkedin_actor,
        "act",
        AsyncMock(side_effect=httpx.ReadError("sidecar socket dropped")),
    )
    monkeypatch.setattr(tiktok_actor, "act", AsyncMock(return_value={"ok": True}))

    out = await ENG._run(5)

    # linkedin row stays pending for the next pass, error recorded
    assert li_row.status == "pending"
    assert "sidecar socket dropped" in (li_row.meta_data or {}).get("last_error", "")
    # tiktok row still dispatched — the sweep survived the transport error
    assert tt_row.status == "acted"
    assert out["dispatched"] == ["tiktok:like@tt-fan"]
    assert any("li-prospect:ReadError" in f for f in out["failed"])


@pytest.mark.asyncio
async def test_dispatch_reply_ctx_uses_platform_name(monkeypatch):
    """community_reply actions carry commenter_text — the draft prompt must
    name the owning platform, not hardcode the LinkedIn page."""
    import app.services.dmr as DMR
    import app.services.slack_notifications as SN
    import app.services.telegram_notify as TN

    reply_action = _row_action(
        platform="instagram",
        action="comment",
        status="pending_human_gate",
        target_post_id="p1",
        meta_data={"commenter_text": "is this self-hosted?"},
    )
    cand = _row_cand(platform="instagram", post_id="p1", author_name="Maria")
    _use_db(
        monkeypatch,
        _DB(
            [
                [],  # unscored candidates
                [],  # stale human-gate expiry
                [],  # hi-score reposts
                [reply_action],
                [cand],
                [],  # dispatchable actions
            ]
        ),
    )
    dmr = AsyncMock(return_value={"text": "yes, fully self-hosted"})
    monkeypatch.setattr(DMR, "call_dmr_chat", dmr)
    monkeypatch.setattr(SN, "_post_slack_text", AsyncMock(return_value=(True, None, None)))
    monkeypatch.setattr(TN, "send_telegram", AsyncMock(return_value=True))

    await ENG._run(5)

    prompt = dmr.await_args_list[0].args[0]
    assert "cloudless.gr Instagram replying to a comment" in prompt
    assert "is this self-hosted?" in prompt
    assert reply_action.comment_draft == "yes, fully self-hosted"
