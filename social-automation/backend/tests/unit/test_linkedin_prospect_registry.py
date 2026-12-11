"""LinkedIn ICP prospect registry — classifier, upsert, warm-invite, scout/warmup.

Covers the engage-then-connect lane: feed ingest enriches a person-level
registry (handle + headline + degree + icp_score + slug), member acts bump
signals.engaged, and the invite lane drains registry prospects who earned a
warm invite before falling back to cold keyword scraping.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import app.db.session as SESSION
import app.services.engagement as SE
import app.services.linkedin_invite_outreach as SIO
import app.worker._async as WA
from app.worker.tasks import engagement_ingest_li as LI

_RealClient = httpx.AsyncClient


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


class _ACM:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


async def _nosleep(*_a, **_k):
    return None


def _prospect(**kw):
    base = dict(
        handle="jane doe",
        name="Jane Doe",
        headline="Coffee shop owner",
        degree="2nd",
        profile_slug="jane-doe-1",
        icp_score=4.0,
        signals={"seen_posts": 3, "engaged": 2},
        first_seen_at=None,
        last_seen_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ── icp_score ──────────────────────────────────────────────────────────


def test_icp_score_buyer_title():
    assert SE.icp_score("Coffee shop owner") == 3.0


def test_icp_score_buyer_plus_geo():
    assert SE.icp_score("Founder", name="Nikos in Athens, Greece") == 4.0


def test_icp_score_negative_economy_zeroes():
    assert SE.icp_score("Keynote speaker and bestselling author") == 0.0


def test_icp_score_buyer_plus_influencer_clamps_zero():
    assert SE.icp_score("Business owner | keynote speaker | coach") == 0.0


def test_icp_score_empty_inputs():
    assert SE.icp_score("") == 0.0
    assert SE.icp_score("", "") == 0.0


def test_icp_score_greek_title():
    assert SE.icp_score("Ιδιοκτήτης επιχείρησης στην Αθήνα") >= 3.0


def test_icp_score_industry_phrase_is_not_a_title():
    assert SE.icp_score("Posts about retail trends and ecommerce") == 0.0


def test_icp_score_clamps_high():
    assert SE.icp_score("CEO and founder and owner in Greece") <= 5.0


def test_prospect_handle_normalizes():
    assert SE.prospect_handle("  Jane   DOE ") == "jane doe"
    assert len(SE.prospect_handle("x" * 300)) == 160
    assert SE.prospect_handle("") == ""


# ── upsert_linkedin_prospect ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_upsert_new_prospect_inserts_row():
    db = _DB([[]])
    out = await SE.upsert_linkedin_prospect("Jane Doe", "Coffee shop owner", "2nd", db, profile_slug="jane-1")
    assert out == {
        "handle": "jane doe",
        "icp_score": 3.0,
        "degree": "2nd",
        "is_new": True,
    }
    row = db.added[0]
    assert row.signals["seen_posts"] == 1
    assert row.profile_slug == "jane-1"
    assert row.icp_score == 3.0


@pytest.mark.asyncio
async def test_upsert_existing_refreshes_and_counts():
    row = _prospect(signals={"seen_posts": 4})
    db = _DB([[row]])
    out = await SE.upsert_linkedin_prospect("Jane Doe", "New headline", "3rd", db, profile_slug="other-slug")
    assert out["is_new"] is False
    assert row.signals["seen_posts"] == 5
    assert row.headline == "New headline"
    assert row.degree == "3rd"
    # slug only fills an empty slot — never overwrites
    assert row.profile_slug == "jane-doe-1"


@pytest.mark.asyncio
async def test_upsert_existing_fills_empty_slug_and_extra_signals():
    row = _prospect(profile_slug="", headline="Coffee shop owner")
    db = _DB([[row]])
    await SE.upsert_linkedin_prospect(
        "Jane Doe",
        "Coffee shop owner",
        "",
        db,
        profile_slug="new-slug",
        extra_signals={"source": "search", "kw": "owner greece", "empty": ""},
    )
    assert row.profile_slug == "new-slug"
    assert row.signals["source"] == "search"
    assert row.signals["kw"] == "owner greece"
    assert "empty" not in row.signals


@pytest.mark.asyncio
async def test_upsert_empty_name_returns_none():
    db = _DB()
    assert await SE.upsert_linkedin_prospect("  ", "hl", "2nd", db) is None
    assert db.added == []


@pytest.mark.asyncio
async def test_upsert_geo_feeds_score():
    db = _DB([[]])
    out = await SE.upsert_linkedin_prospect("Maria P", "Boutique hotelier", "2nd", db, geo="Santorini, Greece")
    assert out["icp_score"] == 4.0


# ── bump_prospect_engaged ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bump_engaged_increments():
    row = _prospect(signals={"engaged": 1})
    db = _DB([[row]])
    await SE.bump_prospect_engaged("Jane Doe", db)
    assert row.signals["engaged"] == 2
    assert "last_engaged_at" in row.signals


@pytest.mark.asyncio
async def test_bump_engaged_missing_row_noop():
    db = _DB([[]])
    await SE.bump_prospect_engaged("Jane Doe", db)


@pytest.mark.asyncio
async def test_bump_engaged_empty_name_returns():
    db = _DB()
    await SE.bump_prospect_engaged("   ", db)


# ── _warm_targets / _mark_invited ──────────────────────────────────────


def _session_ctx(db):
    return lambda: _ACM(db)


@pytest.mark.asyncio
async def test_warm_targets_filters_and_sorts(monkeypatch):
    ready = _prospect(icp_score=4.5, profile_slug="ready")
    low_engage = _prospect(signals={"engaged": 1}, profile_slug="low")
    already = _prospect(signals={"engaged": 5, "invited_at": "2026-01-01"}, profile_slug="inv")
    in_sent = _prospect(signals={"engaged": 3}, profile_slug="seen")
    db = _DB([[ready, low_engage, already, in_sent]])
    monkeypatch.setattr(SESSION, "async_session_maker", _session_ctx(db))
    out = await SIO._warm_targets({"seen"}, limit=10)
    assert [p.profile_slug for p in out] == ["ready"]


@pytest.mark.asyncio
async def test_warm_targets_limit_and_order(monkeypatch):
    a = _prospect(icp_score=3.0, profile_slug="a")
    b = _prospect(icp_score=5.0, profile_slug="b")
    db = _DB([[a, b]])
    monkeypatch.setattr(SESSION, "async_session_maker", _session_ctx(db))
    out = await SIO._warm_targets(set(), limit=1)
    assert [p.profile_slug for p in out] == ["b"]


@pytest.mark.asyncio
async def test_warm_targets_failure_returns_empty(monkeypatch):
    def _boom():
        raise RuntimeError("no db")

    monkeypatch.setattr(SESSION, "async_session_maker", _boom)
    assert await SIO._warm_targets(set(), 5) == []


@pytest.mark.asyncio
async def test_mark_invited_stamps_and_commits(monkeypatch):
    row = _prospect(signals={"engaged": 2})
    db = _DB([[row]])
    monkeypatch.setattr(SESSION, "async_session_maker", _session_ctx(db))
    await SIO._mark_invited("jane doe")
    assert "invited_at" in row.signals
    assert db.commits == 1


@pytest.mark.asyncio
async def test_mark_invited_failure_swallowed(monkeypatch):
    def _boom():
        raise RuntimeError("no db")

    monkeypatch.setattr(SESSION, "async_session_maker", _boom)
    await SIO._mark_invited("x")


# ── send_profile_invites warm drain ────────────────────────────────────


class _FakeRedis:
    def __init__(self, sent=None, cursor=None):
        self._sent = set(sent or [])
        self._cursor = cursor
        self.sadded = []
        self.set_values = {}

    async def smembers(self, key):
        return set(self._sent)

    async def get(self, key):
        return self._cursor

    async def sadd(self, key, *members):
        self.sadded.extend(members)

    async def expire(self, key, ttl):
        return True

    async def set(self, key, value):
        self.set_values[key] = value

    async def aclose(self):
        return None


def _patch_invites(monkeypatch, *, warm=None, scrape=None, connect=None, redis=None):
    calls = {"connect": [], "scrape": [], "marked": []}
    redis = redis if redis is not None else _FakeRedis()

    async def _session_ok():
        return True

    async def _warm(sent_set, limit):
        return list(warm or [])

    async def _scrape(keyword, limit=25):
        calls["scrape"].append(keyword)
        return list(scrape or [])

    async def _post(path, payload, timeout=90.0, allow_error=False):
        if path == "/connect":
            calls["connect"].append(payload)
            if isinstance(connect, Exception):
                raise connect
            return connect(payload) if callable(connect) else (connect or {})
        return {}

    async def _mark(handle, plain=False):
        calls["marked"].append(handle)
        if plain:
            calls.setdefault("plain", []).append(handle)

    async def _mark_slug(slug, plain="", degree=""):
        calls.setdefault("marked_slug", []).append(slug)

    async def _kw_order():
        return list(SIO.SEARCH_KEYWORDS)

    async def _note(p):
        calls.setdefault("notes", []).append(p.handle)
        return SIO._WARM_INVITE_NOTE

    async def _accepted():
        return []

    async def _funnel():
        return {"ok": True}

    async def _redis_factory():
        return redis

    monkeypatch.setattr(SIO, "_session_ok", _session_ok)
    monkeypatch.setattr(SIO, "_warm_targets", _warm)
    monkeypatch.setattr(SIO, "_mark_invited", _mark)
    monkeypatch.setattr(SIO, "_mark_invited_slug", _mark_slug)
    monkeypatch.setattr(SIO, "_keyword_order", _kw_order)
    monkeypatch.setattr(SIO, "_warm_note", _note)
    monkeypatch.setattr(SIO, "_check_accepted", _accepted)
    monkeypatch.setattr(SIO, "funnel_stats", _funnel)
    monkeypatch.setattr(SIO, "_scrape_slugs", _scrape)
    monkeypatch.setattr(SIO, "_post", _post)
    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    monkeypatch.setattr(SIO.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(SIO.random, "uniform", lambda a, b: 0.0)
    return calls, redis


@pytest.mark.asyncio
async def test_warm_invite_sends_warm_note_and_marks(monkeypatch):
    p = _prospect(profile_slug="warm-1")
    calls, redis = _patch_invites(monkeypatch, warm=[p], connect={"invited": True})
    res = await SIO.send_profile_invites(5)
    assert res["sent"] == ["warm-1"]
    assert calls["connect"][0]["vanity"] == "warm-1"
    assert calls["connect"][0]["note"] == SIO._WARM_INVITE_NOTE
    assert calls["marked"] == ["jane doe"]
    assert redis.sadded == ["warm-1"]


@pytest.mark.asyncio
async def test_warm_rate_limited_stops_early(monkeypatch):
    p = _prospect(profile_slug="warm-1")
    _patch_invites(monkeypatch, warm=[p], connect={"code": "RATE_LIMITED"})
    res = await SIO.send_profile_invites(5)
    assert res["status"] == "rate_limited"
    assert res["sent"] == []


@pytest.mark.asyncio
async def test_warm_pending_marks_terminal_no_retry(monkeypatch):
    p = _prospect(profile_slug="warm-1")

    def _connect(payload):
        return {"code": "PENDING"} if payload["vanity"] == "warm-1" else {"invited": True}

    calls, _ = _patch_invites(
        monkeypatch,
        warm=[p],
        connect=_connect,
        scrape=["cold-1"],
    )
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["cold-1"]
    assert calls["marked"] == ["jane doe"]
    # pending slugs join sent_set → the cold path can't re-touch them
    assert calls["connect"][0]["vanity"] == "warm-1"


@pytest.mark.asyncio
async def test_warm_transport_error_falls_through_to_cold(monkeypatch):
    p = _prospect(profile_slug="warm-1")
    n = {"calls": 0}

    def _connect(payload):
        n["calls"] += 1
        if payload["vanity"] == "warm-1":
            raise RuntimeError("boom")
        return {"invited": True}

    _patch_invites(monkeypatch, warm=[p], connect=_connect, scrape=["cold-1"])
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["cold-1"]


@pytest.mark.asyncio
async def test_warm_unexpected_response_logs_and_continues(monkeypatch):
    p = _prospect(profile_slug="warm-1")

    def _connect(payload):
        return {"weird": True} if payload["vanity"] == "warm-1" else {"invited": True}

    _patch_invites(monkeypatch, warm=[p], connect=_connect, scrape=["cold-1"])
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["cold-1"]


# ── ingest helpers ─────────────────────────────────────────────────────


def test_author_nav_profile():
    assert LI._author({"nav": "View Jane Smith's profile"}) == "Jane Smith"


def test_author_who_degree():
    assert LI._author({"who": "Kostas Papas • 2nd"}) == "Kostas Papas"


def test_author_who_bare_ordinal():
    # bare ordinal still counts as a person signal — but only "•" splits
    assert LI._author({"who": "Maria K 3rd"}) == "Maria K 3rd"


def test_author_org_or_sponsored_returns_none():
    assert LI._author({"who": "CEO at Acme", "nav": "View company: Acme"}) is None
    assert LI._author({}) is None


def test_post_id_share_and_activity():
    assert LI._post_id({"share": "urn:li:share:123"}) == "urn:li:share:123"
    assert LI._post_id({"share": "urn:li:ugcPost:9"}) == "urn:li:ugcPost:9"
    assert LI._post_id({"urn": "x urn:li:activity:77 y"}) == "urn:li:activity:77"
    assert LI._post_id({"urn": "none"}) is None


def test_age_seconds():
    assert LI._age_seconds("2h") == 7200
    assert LI._age_seconds("3d") == 259200
    assert LI._age_seconds("45m") == 2700
    assert LI._age_seconds("1w") == 604800
    assert LI._age_seconds("Promoted") == 0.0


def test_badge_degree_re():
    assert LI._BADGE_DEGREE_RE.search("• 2nd").group(1) == "2nd"
    assert LI._BADGE_DEGREE_RE.search("1st").group(1) == "1st"
    assert LI._BADGE_DEGREE_RE.search("Out of network") is None


# ── ingest _run ────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _li_surface_sidecar(monkeypatch):
    # _LISurface is bridge-first; every test here exercises the sidecar
    # lane through httpx/function mocks. Pinning the surface keeps tests
    # off the real bridge (CI has no browser-novnc — a resolved name
    # returns non-JSON garbage through evaluate).
    monkeypatch.setenv("LI_SCOUT_SURFACE", "sidecar")
    # serena_review runs an extra gated-comments select the legacy fixtures
    # never queued a slot for — off by default; tests opt back in per-test.
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "0")


def _li_http(monkeypatch, handler):
    calls: list[httpx.Request] = []

    def _h(req):
        calls.append(req)
        return handler(req)

    def _factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(_h)
        return _RealClient(*a, **kw)

    monkeypatch.setattr(LI.httpx, "AsyncClient", _factory)
    return calls


def _feed_handler(posts, health=None):
    def h(req):
        if req.url.path == "/health":
            return httpx.Response(200, json=health or {"has_session": True})
        if req.url.path == "/debug/eval":
            return httpx.Response(200, json={"value": json.dumps(posts)})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_ingest_skips_without_session(monkeypatch):
    _li_http(monkeypatch, _feed_handler([], health={"has_session": False}))
    out = await LI._run()
    assert out == {"skipped": "sidecar:no_session"}


@pytest.mark.asyncio
async def test_ingest_skips_when_rate_limited(monkeypatch):
    _li_http(
        monkeypatch,
        _feed_handler([], health={"has_session": True, "rate_limited": True, "rate_limit_until": "x"}),
    )
    out = await LI._run()
    assert out["skipped"] == "sidecar:rate_limited"


@pytest.mark.asyncio
async def test_ingest_unreachable_and_wake_fails(monkeypatch):
    def h(req):
        if req.url.path == "/health":
            raise httpx.ConnectError("down", request=req)
        return httpx.Response(200, json={})

    _li_http(monkeypatch, h)

    async def _wake(name):
        return False

    import app.services.stack_ops as SO

    monkeypatch.setattr(SO, "wake", _wake)
    out = await LI._run()
    assert out == {"skipped": "sidecar:unreachable"}


@pytest.mark.asyncio
async def test_ingest_unreachable_wake_recovers(monkeypatch):
    state = {"n": 0}

    def h(req):
        if req.url.path == "/health":
            state["n"] += 1
            if state["n"] == 1:
                raise httpx.ConnectError("down", request=req)
            return httpx.Response(200, json={"has_session": False})
        return httpx.Response(200, json={})

    _li_http(monkeypatch, h)

    async def _wake(name):
        return True

    import app.services.stack_ops as SO

    monkeypatch.setattr(SO, "wake", _wake)
    out = await LI._run()
    assert out == {"skipped": "sidecar:no_session"}


def _post(**kw):
    base = dict(
        urn="urn:li:activity:1",
        share="",
        actor="Jane Doe",
        who="Jane Doe • 2nd",
        nav="View Jane Doe's profile",
        slug="jane-doe-1",
        age="2h",
        text="a real post about small business automation in greece today",
    )
    base.update(kw)
    return base


@pytest.mark.asyncio
async def test_ingest_happy_path_stamps_prospect_meta(monkeypatch):
    posts = [_post()]
    _li_http(monkeypatch, _feed_handler(posts))
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(_DB([[]])))
    db = _DB([[]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    seen = []

    async def _upsert(name, headline, degree, db_, profile_slug=""):
        seen.append((name, headline, degree, profile_slug))
        return {"handle": "jane doe", "icp_score": 3.0, "degree": degree, "is_new": True}

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    out = await LI._run()
    assert out["new_candidates"] == 1
    # who="Name • 2nd" is the bare name — headline clears when it equals author
    assert seen == [("Jane Doe", "", "2nd", "jane-doe-1")]
    cand = db.added[0]
    assert cand.is_connection is False
    assert cand.meta_data["profile_slug"] == "jane-doe-1"
    assert cand.meta_data["icp_score"] == 3.0
    assert cand.meta_data["prospect_handle"] == "jane doe"


@pytest.mark.asyncio
async def test_ingest_first_degree_marks_connection(monkeypatch):
    posts = [_post(who="Jane Doe • 1st")]
    _li_http(monkeypatch, _feed_handler(posts))
    db = _DB([[]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))

    async def _upsert(name, headline, degree, db_, profile_slug=""):
        return {"handle": "x", "icp_score": 0.0, "degree": degree, "is_new": True}

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    await LI._run()
    assert db.added[0].is_connection is True


@pytest.mark.asyncio
async def test_ingest_skips_sponsored_short_own_and_dupes(monkeypatch):
    posts = [
        _post(urn="urn:li:sponsoredContentV2:1"),  # ad
        _post(text="short"),  # too short
        _post(who="Themistoklis Baltzakis • 1st", nav="View Themistoklis Baltzakis's profile", actor="x"),  # own
        _post(),  # dup — db reports existing
    ]
    _li_http(monkeypatch, _feed_handler(posts))
    db = _DB([[["existing-cand"]]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))

    async def _upsert(name, headline, degree, db_, profile_slug=""):
        return None

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    out = await LI._run()
    assert out["new_candidates"] == 0
    # dup post_ids skip silently — they aren't counted in the skipped tally
    assert out["skipped"] == 3
    assert db.added == []


@pytest.mark.asyncio
async def test_ingest_prospect_failure_still_adds_candidate(monkeypatch):
    posts = [_post(slug="")]
    _li_http(monkeypatch, _feed_handler(posts))
    db = _DB([[]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))

    async def _boom(*a, **k):
        raise RuntimeError("registry down")

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _boom)
    out = await LI._run()
    assert out["new_candidates"] == 1
    assert db.added[0].meta_data["prospect_handle"] == ""


@pytest.mark.asyncio
async def test_ingest_headline_fallback_to_actor(monkeypatch):
    # who carries just "Jane Doe" (no degree) → headline falls back to actor
    posts = [_post(who="Jane Doe", actor="Owner at Kafe", slug="")]
    _li_http(monkeypatch, _feed_handler(posts))
    db = _DB([[]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    seen = []

    async def _upsert(name, headline, degree, db_, profile_slug=""):
        seen.append(headline)
        return {"handle": "x", "icp_score": 0.0, "degree": degree, "is_new": True}

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    out = await LI._run()
    assert out["new_candidates"] == 1
    assert seen == ["Owner at Kafe"]


# ── sidecar client gate ────────────────────────────────────────────────


class _FakeClient:
    def __init__(self, get_result=None, post_result=None, raises=None):
        self._get = get_result
        self._post = post_result
        self._raises = raises
        self.closed = False

    async def get(self, path, **kw):
        if self._raises:
            raise self._raises
        return self._get

    async def post(self, path, **kw):
        return self._post

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_sidecar_client_ok(monkeypatch):
    resp = SimpleNamespace(json=lambda: {"has_session": True})
    fake = _FakeClient(get_result=resp)
    monkeypatch.setattr(LI.httpx, "AsyncClient", lambda *a, **k: fake)
    c, why = await LI._sidecar_client()
    assert c is fake and why == ""


@pytest.mark.asyncio
async def test_sidecar_client_rate_limited_and_no_session(monkeypatch):
    for body, want in (
        ({"has_session": True, "rate_limited": True}, "rate_limited"),
        ({"has_session": False}, "no_session"),
    ):
        fake = _FakeClient(get_result=SimpleNamespace(json=lambda b=body: b))
        monkeypatch.setattr(LI.httpx, "AsyncClient", lambda *a, **k: fake)
        c, why = await LI._sidecar_client()
        assert c is None and why == want
        assert fake.closed is True


@pytest.mark.asyncio
async def test_sidecar_client_unreachable_wake_paths(monkeypatch):
    import app.services.stack_ops as SO

    fake = _FakeClient(raises=httpx.ConnectError("down", request=None))
    monkeypatch.setattr(LI.httpx, "AsyncClient", lambda *a, **k: fake)

    async def _wake_off(name):
        return False

    monkeypatch.setattr(SO, "wake", _wake_off)
    c, why = await LI._sidecar_client()
    assert c is None and why == "sidecar unreachable"

    async def _wake_on(name):
        return True

    monkeypatch.setattr(SO, "wake", _wake_on)
    c, why = await LI._sidecar_client()
    assert c is None and why.startswith("sidecar unreachable:")


# ── scout task ─────────────────────────────────────────────────────────


def test_scout_wrapper_submits_coroutine(monkeypatch):
    seen = []

    def _fake_run_async(coro):
        seen.append(coro.cr_code.co_name)
        coro.close()
        return {"ran": True}

    monkeypatch.setattr(WA, "run_async", _fake_run_async)
    assert LI.scout_linkedin_prospects() == {"ran": True}
    assert seen == ["_scout"]


def test_warmup_wrapper_submits_coroutine(monkeypatch):
    seen = []

    def _fake_run_async(coro):
        seen.append(coro.cr_code.co_name)
        coro.close()
        return {"ran": True}

    monkeypatch.setattr(WA, "run_async", _fake_run_async)
    assert LI.warm_linkedin_prospects() == {"ran": True}
    assert seen == ["_warmup"]


@pytest.mark.asyncio
async def test_scout_skips_on_dead_sidecar(monkeypatch):
    async def _dead():
        return None, "no_session"

    monkeypatch.setattr(LI, "_sidecar_client", _dead)
    assert await LI._scout() == {"skipped": "sidecar:no_session"}


@pytest.mark.asyncio
async def test_scout_seeds_prospects(monkeypatch):
    rows = [
        {"slug": "m-a", "name": "Michael A", "headline": "Shop owner", "location": "Greece", "badge": "• 2nd"},
        {"slug": "%CE%B1", "name": "Alex", "headline": "GM", "location": "Athens", "badge": "3rd"},
    ]
    client = _FakeClient(post_result=SimpleNamespace(json=lambda: {"value": json.dumps(rows)}))

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    class _R:
        async def get(self, k):
            return "0"

        async def set(self, k, v):
            self.v = v

        async def aclose(self):
            return None

    async def _redis_factory():
        return _R()

    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(_DB()))
    upserted = []

    async def _upsert(name, headline, degree, db, profile_slug="", geo="", extra_signals=None):
        upserted.append((profile_slug, degree, extra_signals))
        return {"handle": "x", "icp_score": 4.0, "degree": degree, "is_new": len(upserted) == 1}

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    out = await LI._scout(count=1)
    assert out == {"new": 1, "refreshed": 1, "surface": "sidecar"}
    # percent-encoded slugs are decoded before storing
    assert upserted[0][0] == "m-a" and upserted[0][1] == "2nd"
    assert upserted[1][0] == "α"
    assert upserted[0][2]["source"] == "search"
    assert client.closed is True


@pytest.mark.asyncio
async def test_scout_bridge_lane(monkeypatch):
    """_LISurface bridge surface: the voyager search evaluates on the
    minting browser — eval_body goes through bridge.evaluate."""
    monkeypatch.setenv("LI_SCOUT_SURFACE", "bridge")
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)
    rows = [{"name": "M A", "headline": "CEO", "badge": "2nd", "slug": "m-a", "location": "GR"}]

    class _Bridge:
        def __init__(self):
            self.evals = []

        async def evaluate(self, expr, **_kw):
            self.evals.append(expr)
            if "location.href" in expr:
                return {"result": "https://www.linkedin.com/search/results/people/"}
            return {"result": json.dumps(rows)}

        async def navigate(self, _u):
            return None

    bridge = _Bridge()

    class _BS:
        async def __aenter__(self):
            return bridge

        async def __aexit__(self, *_a):
            return None

    bs = _BS()
    monkeypatch.setattr("app.services.browser_orchestrator.BrowserSession", lambda *a, **kw: bs)
    monkeypatch.setattr("app.services.browser_bridge.BrowserBridgeClient", lambda *a, **kw: object())
    monkeypatch.setattr("app.core.config.get_settings", lambda: SimpleNamespace(BROWSER_BRIDGE_URL="http://bridge"))

    class _R:
        async def get(self, k):
            return "0"

        async def set(self, k, v):
            self.v = v

        async def aclose(self):
            return None

    async def _redis_factory():
        return _R()

    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(_DB()))
    upserted = []

    async def _upsert(name, headline, degree, db, profile_slug="", geo="", extra_signals=None):
        upserted.append((profile_slug, degree))
        return {"handle": "x", "icp_score": 4.0, "degree": degree, "is_new": True}

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    out = await LI._scout(count=1)
    assert out == {"new": 1, "refreshed": 0, "surface": "bridge"}
    assert upserted[0][0] == "m-a"
    # the search body went through bridge.evaluate, not the sidecar /debug/eval
    assert len(bridge.evals) == 2


@pytest.mark.asyncio
async def test_scout_handles_error_dict_and_transport_failure(monkeypatch):
    state = {"n": 0}

    async def _post(path, **kw):
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ConnectError("down", request=None)
        return SimpleNamespace(json=lambda: {"value": '{"error":"search_400"}'})

    client = _FakeClient(post_result=None)
    client.post = _post

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    class _R:
        async def get(self, k):
            return None

        async def set(self, k, v):
            return None

        async def aclose(self):
            return None

    async def _redis_factory():
        return _R()

    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    db = _DB()
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    out = await LI._scout(count=2)
    assert out == {"new": 0, "refreshed": 0, "surface": "sidecar"}
    assert db.commits == 1


@pytest.mark.asyncio
async def test_scout_upsert_failure_skips_row(monkeypatch):
    rows = [{"slug": "s", "name": "N", "headline": "h", "location": "", "badge": ""}]
    client = _FakeClient(post_result=SimpleNamespace(json=lambda: {"value": json.dumps(rows)}))

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    class _R:
        async def get(self, k):
            return None

        async def set(self, k, v):
            return None

        async def aclose(self):
            return None

    async def _redis_factory():
        return _R()

    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(_DB()))

    async def _boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _boom)
    out = await LI._scout(count=1)
    assert out == {"new": 0, "refreshed": 0, "surface": "sidecar"}


# ── warmup task ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_warmup_skips_on_dead_sidecar(monkeypatch):
    async def _dead():
        return None, "rate_limited"

    monkeypatch.setattr(LI, "_sidecar_client", _dead)
    assert await LI._warmup() == {"skipped": "rate_limited"}


@pytest.mark.asyncio
async def test_warmup_seeds_like_candidates(monkeypatch):
    urns = ["urn:li:activity:111", "urn:li:activity:222"]
    client = _FakeClient(post_result=SimpleNamespace(json=lambda: {"value": json.dumps(urns)}))

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    ready = _prospect(signals={"engaged": 0}, profile_slug="warm-1")
    skip_engaged = _prospect(signals={"engaged": 5}, profile_slug="done")
    skip_invited = _prospect(signals={"engaged": 0, "invited_at": "x"}, profile_slug="inv")
    # query → prospects; then per-urn dedupe check → none exist
    db = _DB([[ready, skip_engaged, skip_invited], [], []])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    out = await LI._warmup(count=3, posts_per=3)
    assert out == {"seeded": 2, "prospects": 1}
    cand = db.added[0]
    assert cand.platform == "linkedin"
    assert cand.post_id == "urn:li:activity:111"
    assert cand.meta_data["source"] == "prospect-warmup"
    assert cand.meta_data["profile_slug"] == "warm-1"


@pytest.mark.asyncio
async def test_warmup_dedupes_existing_and_handles_scrape_error(monkeypatch):
    # first prospect scrape dies; second returns one urn already in DB
    state = {"n": 0}
    client = _FakeClient()

    async def _post(path, **kw):
        state["n"] += 1
        if path == "/debug/navigate" and state["n"] == 1:
            raise httpx.ConnectError("down", request=None)
        return SimpleNamespace(json=lambda: {"value": json.dumps(["urn:li:activity:9"])})

    client.post = _post

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    p1 = _prospect(profile_slug="p1", handle="p1", signals={"engaged": 0})
    p2 = _prospect(profile_slug="p2", handle="p2", signals={"engaged": 0})
    db = _DB([[p1, p2], [["exists"]]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    out = await LI._warmup(count=2)
    assert out == {"seeded": 0, "prospects": 2}
    assert db.added == []


@pytest.mark.asyncio
async def test_ingest_headline_kept_when_who_differs_from_author(monkeypatch):
    posts = [_post(who="Jane Doe • 2nd at Acme", slug="")]
    _li_http(monkeypatch, _feed_handler(posts))
    db = _DB([[]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    seen = []

    async def _upsert(name, headline, degree, db_, profile_slug=""):
        seen.append(headline)
        return {"handle": "x", "icp_score": 0.0, "degree": degree, "is_new": True}

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _upsert)
    await LI._run()
    assert seen == ["Jane Doe  at Acme"]


@pytest.mark.asyncio
async def test_scout_upsert_none_skips_row(monkeypatch):
    rows = [{"slug": "s", "name": "", "headline": "h", "location": "", "badge": ""}]
    client = _FakeClient(post_result=SimpleNamespace(json=lambda: {"value": json.dumps(rows)}))

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    class _R:
        async def get(self, k):
            return None

        async def set(self, k, v):
            return None

        async def aclose(self):
            return None

    async def _redis_factory():
        return _R()

    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(_DB()))

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(SE, "upsert_linkedin_prospect", _none)
    out = await LI._scout(count=1)
    assert out == {"new": 0, "refreshed": 0, "surface": "sidecar"}


@pytest.mark.asyncio
async def test_dispatch_linkedin_act_bumps_prospect(monkeypatch):
    import app.services.engagement_actors.linkedin_actor as LA
    from app.worker.tasks import engagement as ENG

    a = SimpleNamespace(
        platform="linkedin",
        action="like",
        target_post_id="p1",
        target_author="Jane Doe",
        score=9.0,
        status="pending_actor",
        meta_data={},
        acted_at=None,
        id=1,
    )
    bumped = []

    async def _bump(name, db):
        bumped.append(name)

    monkeypatch.setattr(SE, "bump_prospect_engaged", _bump)
    # These legacy positional fixtures predate the serena review lanes;
    # disable both so the acted row stays in the dispatch slot.
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "0")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "0")
    # empty drafts_needed → no cand prefetch query → acted rows are the dispatch slot
    db = _DB([[], [], [], [], [a]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _ACM(db))
    monkeypatch.setattr(LA, "act", AsyncMock(return_value={"ok": True}))
    out = await ENG._run(5)
    assert a.status == "acted"
    assert bumped == ["Jane Doe"]
    assert "linkedin:like@Jane Doe" in out["dispatched"]


@pytest.mark.asyncio
async def test_upsert_new_row_merges_extra_signals():
    db = _DB([[]])
    await SE.upsert_linkedin_prospect(
        "Jane Doe",
        "Owner",
        "2nd",
        db,
        extra_signals={"source": "search", "kw": "owner greece", "blank": ""},
    )
    sig = db.added[0].signals
    assert sig["seen_posts"] == 1
    assert sig["source"] == "search" and sig["kw"] == "owner greece"
    assert "blank" not in sig


@pytest.mark.asyncio
async def test_mark_invited_missing_row_no_commit(monkeypatch):
    db = _DB([[]])
    monkeypatch.setattr(SESSION, "async_session_maker", _session_ctx(db))
    await SIO._mark_invited("nobody")
    assert db.commits == 0


@pytest.mark.asyncio
async def test_warm_count_cap_breaks_loop(monkeypatch):
    ps = [_prospect(profile_slug=f"w{i}", handle=f"h{i}") for i in range(3)]
    calls, _ = _patch_invites(monkeypatch, warm=ps, connect={"invited": True})
    res = await SIO.send_profile_invites(1)
    # cap hit after the first warm send — the rest never attempted
    assert res["sent"] == ["w0"]
    assert len([c for c in calls["connect"] if c["vanity"].startswith("w")]) == 1


@pytest.mark.asyncio
async def test_dispatch_linkedin_act_bump_exception_swallowed(monkeypatch):
    import app.services.engagement_actors.linkedin_actor as LA
    from app.worker.tasks import engagement as ENG

    a = SimpleNamespace(
        platform="linkedin",
        action="like",
        target_post_id="p1",
        target_author="Jane Doe",
        score=9.0,
        status="pending_actor",
        meta_data={},
        acted_at=None,
        id=1,
        comment_draft=None,
    )

    async def _boom(name, db):
        raise RuntimeError("registry gone")

    monkeypatch.setattr(SE, "bump_prospect_engaged", _boom)
    monkeypatch.setenv("ENGAGE_SERENA_REVIEW", "0")
    monkeypatch.setenv("ENGAGE_SERENA_REPOST_REVIEW", "0")
    db = _DB([[], [], [], [], [a]])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _ACM(db))
    monkeypatch.setattr(LA, "act", AsyncMock(return_value={"ok": True}))
    out = await ENG._run(5)
    # registry bookkeeping is advisory — a failure never fails the act
    assert a.status == "acted"
    assert "linkedin:like@Jane Doe" in out["dispatched"]


@pytest.mark.asyncio
async def test_warmup_captures_post_text_and_freshness(monkeypatch):
    """{urn,text} items from the activity page seed candidates WITH text
    (comments need grounding material); the freshest post keeps a mild
    freshness window, the rest are backdated into like range."""
    import datetime as _dt

    items = [
        {"urn": "urn:li:activity:111", "text": "just opened a second shop in town"},
        {"urn": "", "text": "no urn — skipped"},
        {"urn": "urn:li:activity:222", "text": "older thoughts"},
    ]
    client = _FakeClient(post_result=SimpleNamespace(json=lambda: {"value": json.dumps(items)}))

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    ready = _prospect(signals={"engaged": 0}, profile_slug="warm-1")
    db = _DB([[ready], [], []])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    out = await LI._warmup(count=1, posts_per=3)
    assert out == {"seeded": 2, "prospects": 1}
    first, second = db.added
    assert first.post_text == "just opened a second shop in town"
    now = _dt.datetime.now(_dt.UTC)
    age_first = (now - first.posted_at).total_seconds()
    age_second = (now - second.posted_at).total_seconds()
    assert 4 * 3600 < age_first < 6 * 3600  # ~5h — inside the +2 freshness band
    assert 25 * 3600 < age_second < 27 * 3600  # backdated → like range


@pytest.mark.asyncio
async def test_warmup_env_sizing(monkeypatch):
    """ENGAGE_WARMUP_PROSPECTS caps how many top-ICP prospects are visited."""
    monkeypatch.setenv("ENGAGE_WARMUP_PROSPECTS", "1")
    client = _FakeClient(post_result=SimpleNamespace(json=lambda: {"value": json.dumps(["urn:li:activity:1"])}))

    async def _ok():
        return client, ""

    monkeypatch.setattr(LI, "_sidecar_client", _ok)
    monkeypatch.setattr(LI.asyncio, "sleep", _nosleep)
    monkeypatch.setattr(LI.random, "uniform", lambda a, b: 0.0)

    p1 = _prospect(signals={"engaged": 0}, profile_slug="top", icp_score=5.0)
    p2 = _prospect(signals={"engaged": 0}, profile_slug="next", icp_score=3.5)
    db = _DB([[p1, p2], []])
    monkeypatch.setattr(WA, "task_session", lambda: _ACM(db))
    out = await LI._warmup()
    assert out == {"seeded": 1, "prospects": 1}
    assert db.added[0].meta_data["profile_slug"] == "top"
