"""Unit tests for app.services.linkedin_invite_outreach + worker task."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import app.services.linkedin_invite_outreach as SIO
import app.worker.tasks.linkedin_invite_outreach as W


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
        self._sent.update(members)

    async def expire(self, key, ttl):
        return True

    async def set(self, key, value):
        self.set_values[key] = value

    async def aclose(self):
        return None


def _patch_common(monkeypatch, *, session=True, scrape=None, connect=None, redis=None):
    """Wire module-level seams; returns dict of recorded calls."""
    calls = {"connect": [], "scrape": []}
    redis = redis if redis is not None else _FakeRedis()

    async def _session_ok():
        return session

    async def _scrape(keyword, limit=25):
        calls["scrape"].append(keyword)
        if isinstance(scrape, Exception):
            raise scrape
        return list(scrape or [])

    async def _post(path, payload, timeout=90.0, allow_error=False):
        if path == "/connect":
            calls["connect"].append(payload)
            if isinstance(connect, Exception):
                raise connect
            return connect(payload) if callable(connect) else (connect or {})
        return {}

    async def _redis_factory():
        return redis

    async def _accepted():
        return []

    async def _funnel():
        return {"ok": True}

    async def _mark_slug(slug, plain=False, degree=""):
        calls.setdefault("mark_slug", []).append({"slug": slug, "plain": plain, "degree": degree})

    async def _kw_order():
        return list(SIO.SEARCH_KEYWORDS)

    async def _cohort(sent_set, limit):
        return []

    monkeypatch.setattr(SIO, "_session_ok", _session_ok)
    monkeypatch.setattr(SIO, "_check_accepted", _accepted)
    monkeypatch.setattr(SIO, "funnel_stats", _funnel)
    monkeypatch.setattr(SIO, "_scrape_slugs", _scrape)
    monkeypatch.setattr(SIO, "_post", _post)
    monkeypatch.setattr(SIO, "_redis", _redis_factory)
    monkeypatch.setattr(SIO, "_mark_invited_slug", _mark_slug)
    monkeypatch.setattr(SIO, "_keyword_order", _kw_order)
    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    # keep pacing deterministic
    monkeypatch.setattr(SIO.asyncio, "sleep", _noop_sleep)
    monkeypatch.setattr(SIO.random, "uniform", lambda a, b: 0.0)
    return calls, redis


async def _noop_sleep(*a, **k):
    return None


@pytest.mark.asyncio
async def test_skips_when_sidecar_session_inactive(monkeypatch):
    _patch_common(monkeypatch, session=False)
    res = await SIO.send_profile_invites(5)
    assert res == {"status": "skipped", "reason": "sidecar session not active"}


@pytest.mark.asyncio
async def test_sends_invites_and_records_sent(monkeypatch):
    seq = iter([["slug-a", "slug-b"], ["slug-c"]])

    def _scrape_list():
        try:
            return next(seq)
        except StopIteration:
            return []

    calls, redis = _patch_common(
        monkeypatch,
        scrape=None,
        connect={"invited": True},
    )

    # override scrape to rotate slug lists
    async def _scrape2(keyword, limit=25):
        calls["scrape"].append(keyword)
        return _scrape_list()

    monkeypatch.setattr(SIO, "_scrape_slugs", _scrape2)

    res = await SIO.send_profile_invites(2)
    assert res["status"] == "sent"
    assert res["sent"] == ["slug-a", "slug-c"]
    assert len(calls["connect"]) == 2
    assert set(redis.sadded) == {"slug-a", "slug-c"}
    assert len(calls["scrape"]) >= 2  # consumed multiple keywords until count filled


@pytest.mark.asyncio
async def test_dedupes_against_redis_sent_set(monkeypatch):
    calls, redis = _patch_common(
        monkeypatch,
        scrape=["slug-a", "slug-b"],
        connect={"invited": True},
        redis=_FakeRedis(sent=["slug-a"]),
    )
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["slug-b"]
    assert calls["connect"][0]["vanity"] == "slug-b"


@pytest.mark.asyncio
async def test_already_connected_and_pending_are_not_resent(monkeypatch):
    results = iter([{"already_connected": True}, {"code": "PENDING"}, {"invited": True}])

    def _connect(payload):
        return next(results)

    _patch_common(
        monkeypatch,
        scrape=["s1", "s2", "s3"],
        connect=_connect,
    )
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["s3"]


@pytest.mark.asyncio
async def test_rate_limited_stops_early(monkeypatch):
    _patch_common(
        monkeypatch,
        scrape=["s1", "s2"],
        connect={"code": "RATE_LIMITED"},
    )
    res = await SIO.send_profile_invites(5)
    assert res["status"] == "rate_limited"
    assert res["sent"] == []


@pytest.mark.asyncio
async def test_scrape_failure_continues_to_next_keyword(monkeypatch):
    attempts = {"n": 0}

    async def _scrape(keyword, limit=25):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("sidecar down")
        return ["ok-slug"]

    calls, _ = _patch_common(monkeypatch, connect={"invited": True})
    monkeypatch.setattr(SIO, "_scrape_slugs", _scrape)
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["ok-slug"]
    assert attempts["n"] >= 2


@pytest.mark.asyncio
async def test_connect_transport_error_skips_slug(monkeypatch):
    results = iter([RuntimeError("boom"), {"invited": True}])

    def _connect(payload):
        r = next(results)
        if isinstance(r, Exception):
            raise r
        return r

    _patch_common(
        monkeypatch,
        scrape=["bad", "good"],
        connect=_connect,
    )
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["good"]


@pytest.mark.asyncio
async def test_no_candidates_returns_none(monkeypatch):
    _patch_common(monkeypatch, scrape=[], connect={"invited": True})
    res = await SIO.send_profile_invites(3)
    assert res["status"] == "none"
    assert res["sent"] == []


@pytest.mark.asyncio
async def test_post_raises_on_http_error(monkeypatch):
    class _Resp:
        status_code = 500
        text = "err"

        def json(self):
            return {"err": True}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(SIO.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(SIO, "_base_url", lambda: "http://x")
    with pytest.raises(RuntimeError, match="sidecar"):
        await SIO._post("/connect", {})
    # allow_error suppresses the raise
    body = await SIO._post("/connect", {}, allow_error=True)
    assert body == {"err": True}


@pytest.mark.asyncio
async def test_session_ok_helpers(monkeypatch):
    class _Resp:
        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return _Resp({"has_session": True})

    monkeypatch.setattr(SIO.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(SIO, "_base_url", lambda: "http://x")
    assert await SIO._session_ok() is True
    assert await SIO._get("/session") == {"has_session": True}


@pytest.mark.asyncio
async def test_session_ok_false_on_exception(monkeypatch):
    async def _boom(path, timeout=30.0):
        raise RuntimeError("sidecar down")

    monkeypatch.setattr(SIO, "_get", _boom)
    assert await SIO._session_ok() is False


@pytest.mark.asyncio
async def test_scrape_slugs_extracts_and_dedupes(monkeypatch):
    posts = []

    async def _post(path, payload, timeout=90.0, allow_error=False):
        posts.append((path, payload))
        if path == "/debug/eval":
            return {"value": '["a-slug", "b-slug", 42, ""]'}
        return {}

    monkeypatch.setattr(SIO, "_post", _post)
    slugs = await SIO._scrape_slugs("social media manager", limit=10)
    assert slugs == ["a-slug", "b-slug"]
    assert posts[0][0] == "/debug/navigate"
    assert "keywords=social+media+manager" in posts[0][1]["url"]
    assert posts[1][0] == "/debug/eval"


@pytest.mark.asyncio
async def test_scrape_slugs_non_list_value_returns_empty(monkeypatch):
    async def _post(path, payload, timeout=90.0, allow_error=False):
        if path == "/debug/eval":
            return {"value": "not-json{{{"}
        return {}

    monkeypatch.setattr(SIO, "_post", _post)
    assert await SIO._scrape_slugs("kw") == []


def test_worker_task_delegates(monkeypatch):
    captured = {}

    async def _fake_send(count):
        captured["count"] = count
        return {"status": "sent", "sent": ["x"]}

    monkeypatch.setattr("app.services.linkedin_invite_outreach.send_profile_invites", _fake_send)
    # run_async executes the coroutine — call the underlying service path
    res = W.send_profile_invites(count=3)
    assert res == {"status": "sent", "sent": ["x"]}
    assert captured["count"] == 3


# ── warm note / acceptance loop / funnel stats ─────────────────────────


class _R:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def scalars(self):
        return SimpleNamespace(
            all=lambda: list(self._rows),
            first=lambda: self._rows[0] if self._rows else None,
        )

    def scalar(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _TDB:
    def __init__(self, results=()):
        self.results = list(results)
        self.added = []
        self.commits = 0

    async def execute(self, stmt):
        r = self.results.pop(0) if self.results else []
        return r if isinstance(r, _R) else _R(r)

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


class _TACM:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


def _session(monkeypatch, db):
    import app.db.session as SESSION

    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _TACM(db))


def _p(**kw):
    base = dict(handle="jane doe", name="Jane Doe", profile_slug="jane-doe-1", icp_score=4.0, degree="2nd", signals={"engaged": 3})
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_warm_note_personalised_with_post_snippet(monkeypatch):
    """The note quotes the real post we acted on — recognition grounded in
    the engagement ledger, and stays under LinkedIn's note cap."""
    db = _TDB([["We just opened a second bakery in Thessaloniki and hired two people"]])
    _session(monkeypatch, db)
    note = await SIO._warm_note(_p())
    assert note.startswith("Hi Jane")
    assert "second bakery" in note
    assert len(note) <= SIO._NOTE_MAX


@pytest.mark.asyncio
async def test_warm_note_named_fallback_and_anonymous(monkeypatch):
    db = _TDB([[None]])  # no acted post with text
    _session(monkeypatch, db)
    note = await SIO._warm_note(_p())
    assert note.startswith("Hi Jane —")
    assert "enjoying your posts" in note
    db2 = _TDB([[None]])
    _session(monkeypatch, db2)
    anon = await SIO._warm_note(_p(name=""))
    assert anon == SIO._WARM_INVITE_NOTE


@pytest.mark.asyncio
async def test_check_accepted_stamps_and_dms(monkeypatch):
    """invited_at + degree flipped to 1st → accepted_at stamped + thank-you
    DM via the sidecar profile-message endpoint."""
    p = _p(degree="1st", signals={"invited_at": "2026-11-30"})
    db = _TDB([[p]])
    _session(monkeypatch, db)
    dms = []

    async def _post(path, payload, **kw):
        if path == "/messages/profile/send":
            dms.append(payload)
        return {"ok": True}

    monkeypatch.setattr(SIO, "_post", _post)
    out = await SIO._check_accepted()
    assert out == [p]
    assert p.signals["accepted_at"]
    assert dms == [{"vanity": "jane-doe-1", "text": SIO._THANK_YOU_DM}]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_check_accepted_ignores_uninvited_and_still_2nd(monkeypatch):
    """Only invited+flipped prospects count: no invite → no stamp, no DM."""
    not_invited = _p(degree="1st", signals={})
    invited = _p(degree="1st", signals={"invited_at": "x", "accepted_at": "y"})
    db = _TDB([[not_invited, invited]])
    _session(monkeypatch, db)
    monkeypatch.setattr(SIO, "_post", lambda *a, **k: pytest.fail("no DM expected"))
    assert await SIO._check_accepted() == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_funnel_stats_rollup(monkeypatch):
    prospects = [
        _p(signals={"engaged": 3, "source": "search", "invited_at": "x", "accepted_at": "y"}),
        _p(signals={"engaged": 1}),
    ]
    actions = [
        ("like", "acted", 90),
        ("repost", "pending_human_gate", 96),
    ]
    # queries: prospects, warmup count, action rollup, acted_24h, fails
    db = _TDB([prospects, _R([2]), _R(actions), _R([5]), _R([])])
    _session(monkeypatch, db)
    stats = await SIO.funnel_stats()
    assert stats["prospects_total"] == 2
    assert stats["prospects_icp3plus"] == 2
    assert stats["prospects_from_search"] == 1
    assert stats["engaged_ready"] == 1
    assert stats["invited"] == 1
    assert stats["accepted"] == 1
    assert stats["warmup_candidates"] == 2
    assert stats["actions.like.acted"] == 90
    assert stats["acted_24h"] == 5


@pytest.mark.asyncio
async def test_warm_note_db_error_falls_back(monkeypatch):
    """A dead DB never breaks invite sends — the static note is used."""

    class _Boom:
        async def execute(self, s):
            raise RuntimeError("db gone")

        async def commit(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    import app.db.session as SESSION

    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _Boom())
    note = await SIO._warm_note(_p())
    assert note.startswith("Hi Jane —")


@pytest.mark.asyncio
async def test_check_accepted_no_slug_skips_dm(monkeypatch):
    """Accepted prospect without a slug still stamps accepted_at — no DM."""
    p = _p(degree="1st", profile_slug="", signals={"invited_at": "x"})
    db = _TDB([[p]])
    _session(monkeypatch, db)
    sent = []
    monkeypatch.setattr(SIO, "_post", lambda *a, **k: sent.append(1) or {})
    out = await SIO._check_accepted()
    assert out == [p]
    assert p.signals["accepted_at"]
    assert sent == []


@pytest.mark.asyncio
async def test_check_accepted_db_error_returns_empty(monkeypatch):
    class _Boom:
        async def execute(self, s):
            raise RuntimeError("db gone")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    import app.db.session as SESSION

    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _Boom())
    assert await SIO._check_accepted() == []


@pytest.mark.asyncio
async def test_funnel_stats_db_error_returns_error(monkeypatch):
    class _Boom:
        async def execute(self, s):
            raise RuntimeError("db gone")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    import app.db.session as SESSION

    monkeypatch.setattr(SESSION, "async_session_maker", lambda: _Boom())
    stats = await SIO.funnel_stats()
    assert "error" in stats


# ── _send_invite custom-note quota fallback ─────────────────────────────


@pytest.mark.asyncio
async def test_send_invite_plain_fallback_on_custom_limit(monkeypatch):
    calls = []

    async def _post(path, payload, timeout=90.0, allow_error=False):
        calls.append(payload)
        if payload.get("note"):
            return {"error": 'LinkedIn invite API 429: {"data":{"code":"CUSTOM_INVITE_LIMIT_REACHED"}}', "code": "RATE_LIMITED"}
        return {"status": "ok", "invited": True}

    monkeypatch.setattr(SIO, "_post", _post)
    res = await SIO._send_invite("some-slug", "hi there")
    assert res["invited"] is True
    assert res["note_dropped"] is True
    assert len(calls) == 2 and "note" not in calls[1]


@pytest.mark.asyncio
async def test_send_invite_no_fallback_on_other_429(monkeypatch):
    calls = []

    async def _post(path, payload, timeout=90.0, allow_error=False):
        calls.append(payload)
        return {"error": "LinkedIn invite API 429: rate limited", "code": "RATE_LIMITED"}

    monkeypatch.setattr(SIO, "_post", _post)
    res = await SIO._send_invite("some-slug", "hi")
    assert res["code"] == "RATE_LIMITED"
    assert len(calls) == 1  # no retry — real rate limit


@pytest.mark.asyncio
async def test_send_invite_success_first_try(monkeypatch):
    async def _post(path, payload, timeout=90.0, allow_error=False):
        return {"status": "ok", "invited": True}

    monkeypatch.setattr(SIO, "_post", _post)
    res = await SIO._send_invite("some-slug", "hi")
    assert res["invited"] is True
    assert "note_dropped" not in res


@pytest.mark.asyncio
async def test_scrape_slugs_populates_slug_meta(monkeypatch):
    """Dict items from the eval populate _SLUG_META; plain strings still work."""
    posts = []

    async def _post(path, payload, timeout=90.0, allow_error=False):
        posts.append(path)
        if path == "/debug/eval":
            return {"value": [{"s": "jane-doe-1", "n": "Jane Doe", "d": "2nd", "h": "Owner at Cafe X"}, "plain-slug"]}
        return {}

    monkeypatch.setattr(SIO, "_post", _post)
    monkeypatch.setattr(SIO.asyncio, "sleep", _noop_sleep)
    SIO._SLUG_META.clear()
    slugs = await SIO._scrape_slugs("my keyword")
    assert slugs == ["jane-doe-1", "plain-slug"]
    assert SIO._SLUG_META["jane-doe-1"] == {
        "name": "Jane Doe",
        "degree": "2nd",
        "headline": "Owner at Cafe X",
        "kw": "my keyword",
    }


@pytest.mark.asyncio
async def test_cold_invite_registers_prospect(monkeypatch):
    calls, _ = _patch_common(monkeypatch, scrape=["cold-slug"], connect={"invited": True})
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["cold-slug"]
    assert calls["mark_slug"] == [{"slug": "cold-slug", "plain": False, "degree": ""}]


@pytest.mark.asyncio
async def test_cold_pending_and_connected_registered(monkeypatch):
    results = iter([{"code": "PENDING"}, {"already_connected": True}])

    def _connect(payload):
        return next(results)

    calls, _ = _patch_common(monkeypatch, scrape=["s1", "s2"], connect=_connect)
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == []
    assert calls["mark_slug"] == [
        {"slug": "s1", "plain": False, "degree": ""},
        {"slug": "s2", "plain": False, "degree": "1st"},
    ]


@pytest.mark.asyncio
async def test_mark_invited_slug_upserts_and_stamps(monkeypatch):
    """The cold invitee becomes a real-name prospect row + invited_at,
    carrying the captured headline and source keyword for attribution."""
    marked = []
    upserted = {}

    async def _upsert(name, headline, degree, db, profile_slug="", geo="", extra_signals=None):
        upserted.update({"name": name, "headline": headline, "degree": degree, "extra_signals": extra_signals})
        return {"handle": "stamatis yperifanos", "icp_score": 3.0, "degree": degree, "is_new": True}

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def commit(self):
            return None

    async def _mark(handle, plain=False):
        marked.append((handle, plain))

    import app.db.session as DBS
    import app.services.engagement as ENG

    SIO._SLUG_META.clear()
    SIO._SLUG_META["stamatis-yperifanos-797bb939"] = {
        "name": "Stamatis Yperifanos",
        "degree": "2nd",
        "headline": "Owner at Stamatis Hotels",
        "kw": "hotelier owner Greece",
    }
    monkeypatch.setattr(ENG, "upsert_linkedin_prospect", _upsert)
    monkeypatch.setattr(DBS, "async_session_maker", lambda: _Sess())
    monkeypatch.setattr(SIO, "_mark_invited", _mark)
    await SIO._mark_invited_slug("stamatis-yperifanos-797bb939", plain=True)
    assert marked == [("stamatis yperifanos", True)]
    assert upserted["headline"] == "Owner at Stamatis Hotels"
    assert upserted["extra_signals"] == {
        "source": "search",
        "invite_keyword": "hotelier owner Greece",
    }


@pytest.mark.asyncio
async def test_check_accepted_probes_cold_invitees(monkeypatch):
    """Invited rows that aren't degree-1st get a dry_run degree probe;
    already_connected stamps accepted_at and queues the thank-you DM."""
    import app.db.session as DBS

    row = SimpleNamespace(
        id=7,
        degree="2nd",
        profile_slug="cold-slug",
        signals={"invited_at": "2026-01-01T00:00:00+00:00"},
    )
    state = {"committed": [], "row": row}

    class _Scalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return _Scalars(self._rows)

    class _Sess:
        def __init__(self, rows):
            self._rows = rows

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, q):
            # first execute → degree==1st sweep (empty); second → pending
            if not getattr(self, "_n", 0):
                self._n = 1
                return _Result([])
            return _Result(self._rows)

        async def get(self, model, pid):
            return row if pid == 7 else None

        async def commit(self):
            state["committed"].append(dict(row.signals))

    posts = []

    async def _post(path, payload, timeout=90.0, allow_error=False):
        posts.append(payload)
        if path == "/connect":
            return {"already_connected": True}
        return {}

    sessions = iter([_Sess([row]), _Sess([row]), _Sess([row])])
    monkeypatch.setattr(DBS, "async_session_maker", lambda: next(sessions, _Sess([row])))
    monkeypatch.setattr(SIO, "_post", _post)
    accepted = await SIO._check_accepted()
    assert len(accepted) == 1
    assert accepted[0].profile_slug == "cold-slug"
    assert row.signals.get("accepted_at")
    assert row.degree == "1st"
    dm = [p for p in posts if p.get("vanity") == "cold-slug" and p.get("text")]
    assert dm and "Thanks for connecting" in dm[0]["text"]


class _ProbeSess:
    """Session double for _check_accepted probe tests — first execute
    returns the degree-1st sweep, second returns the pending rows."""

    def __init__(self, rows, row=None):
        self._rows = rows
        self._row = row
        self._n = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, q):
        self._n += 1
        return _R(self._rows if self._n > 1 else [])

    async def get(self, model, pid):
        return self._row

    async def commit(self):
        return None


def _probe_row(**kw):
    base = dict(
        id=7,
        degree="2nd",
        profile_slug="cold-slug",
        signals={"invited_at": "2026-01-01T00:00:00+00:00"},
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_check_accepted_probe_non_1st_skips(monkeypatch):
    """A probe that still reports 2nd-degree leaves the row untouched."""
    import app.db.session as DBS

    row = _probe_row()
    sess = _ProbeSess([row], row)
    monkeypatch.setattr(DBS, "async_session_maker", lambda: sess)
    monkeypatch.setattr(SIO, "_post", lambda *a, **k: _coro({"distance": "DISTANCE_2"}))
    accepted = await SIO._check_accepted()
    assert accepted == []
    assert "accepted_at" not in row.signals
    assert row.degree == "2nd"


async def _coro(v):
    return v


@pytest.mark.asyncio
async def test_check_accepted_probe_error_swallowed(monkeypatch):
    """A probe transport error is logged and skipped, not raised."""
    import app.db.session as DBS

    row = _probe_row()
    sess = _ProbeSess([row], row)
    monkeypatch.setattr(DBS, "async_session_maker", lambda: sess)

    async def _post(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(SIO, "_post", _post)
    assert await SIO._check_accepted() == []
    assert "accepted_at" not in row.signals


@pytest.mark.asyncio
async def test_check_accepted_dm_error_still_returns_accepted(monkeypatch):
    """A failed thank-you DM doesn't swallow the acceptance itself."""
    import app.db.session as DBS

    row = _probe_row()
    sessions = iter([_ProbeSess([row], row), _ProbeSess([row], row)])
    monkeypatch.setattr(DBS, "async_session_maker", lambda: next(sessions, _ProbeSess([row], row)))

    async def _post(path, payload, **kw):
        if path == "/connect":
            return {"already_connected": True}
        raise RuntimeError("dm boom")

    monkeypatch.setattr(SIO, "_post", _post)
    accepted = await SIO._check_accepted()
    assert len(accepted) == 1
    assert row.signals.get("accepted_at")


@pytest.mark.asyncio
async def test_mark_invited_slug_upsert_failure_swallowed(monkeypatch):
    """A DB failure registering the cold invitee never breaks the loop."""
    import app.db.session as DBS
    import app.services.engagement as ENG

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(ENG, "upsert_linkedin_prospect", _boom)
    monkeypatch.setattr(DBS, "async_session_maker", lambda: _TACM(_TDB()))
    SIO._SLUG_META.clear()
    await SIO._mark_invited_slug("ghost-slug")  # must not raise


@pytest.mark.asyncio
async def test_cold_already_connected_marks_slug_degree_1st(monkeypatch):
    """already_connected cold probes register the prospect as 1st-degree."""
    calls, _ = _patch_common(
        monkeypatch,
        scrape=["cold-x"],
        connect=lambda p: {"already_connected": True},
    )
    await SIO.send_profile_invites(1)
    assert calls["mark_slug"] == [{"slug": "cold-x", "plain": False, "degree": "1st"}]


@pytest.mark.asyncio
async def test_cold_unhandled_response_logs_not_sent(monkeypatch):
    """An unrecognised /connect response is logged, not raised."""
    calls, _ = _patch_common(monkeypatch, scrape=["cold-y"], connect=lambda p: {"code": "WEIRD"})
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == []
    assert "mark_slug" not in calls


@pytest.mark.asyncio
async def test_cold_fit_skips_low_icp_candidate(monkeypatch):
    """A captured non-buyer headline gates the cold invite — the next
    candidate on the card gets it instead."""
    calls, _ = _patch_common(monkeypatch, scrape=["low-icp", "high-icp"], connect={"invited": True})
    SIO._SLUG_META.clear()
    SIO._SLUG_META["low-icp"] = {
        "name": "Low Icp",
        "headline": "Keynote speaker | bestselling author",
        "kw": "kw",
    }
    SIO._SLUG_META["high-icp"] = {
        "name": "High Icp",
        "headline": "Owner at Athens Hotel Group",
        "kw": "kw",
    }
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["high-icp"]
    assert [c["vanity"] for c in calls["connect"]] == ["high-icp"]


@pytest.mark.asyncio
async def test_cold_fit_passes_metaless_candidate(monkeypatch):
    """No captured headline → the keyword pre-filter already scoped the
    result; the gate abstains rather than reject blindly."""
    calls, _ = _patch_common(monkeypatch, scrape=["meta-less"], connect={"invited": True})
    SIO._SLUG_META.clear()
    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["meta-less"]


@pytest.mark.asyncio
async def test_keyword_order_ranks_by_conversion(monkeypatch):
    """Proven-converting keywords lead; untested beat proven-zero; the
    least-invited among ties goes first (exploration bonus)."""
    kws = list(SIO.SEARCH_KEYWORDS)
    winner, loser = kws[1], kws[0]
    rows = [
        {"invite_keyword": winner, "invited_at": "x", "accepted_at": "y"},
        {"invite_keyword": loser, "invited_at": "x"},
        {"invite_keyword": loser, "invited_at": "x"},
        {"invite_keyword": loser, "invited_at": "x"},
        {"no_kw": True, "invited_at": "x"},
    ]
    _session(monkeypatch, _TDB([rows]))
    order = await SIO._keyword_order()
    assert order[0] == winner
    assert order[-1] == loser
    assert len(order) == len(kws)


@pytest.mark.asyncio
async def test_keyword_order_db_error_static(monkeypatch):
    """Unreadable registry → static keyword order, no raise."""
    import app.db.session as DBS

    class _Boom:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(DBS, "async_session_maker", lambda: _Boom())
    assert await SIO._keyword_order() == list(SIO.SEARCH_KEYWORDS)


@pytest.mark.asyncio
async def test_funnel_by_keyword_breakdown(monkeypatch):
    """funnel_stats attributes invites/acceptances to the source keyword."""
    prospects = [
        _p(signals={"invite_keyword": "kw-a", "invited_at": "x", "accepted_at": "y"}),
        _p(signals={"invite_keyword": "kw-a", "invited_at": "x"}),
        _p(signals={"invited_at": "x"}),
        _p(signals={}),
    ]
    db = _TDB([prospects, [0], [], [0], []])
    _session(monkeypatch, db)
    stats = await SIO.funnel_stats()
    assert stats["by_keyword"] == {"kw-a": {"invited": 2, "accepted": 1}}
    assert stats["invited"] == 3
    assert stats["accepted"] == 1


# ── funnel cohort lane (linkedin_only human_gate cohort) ────────────


def test_slug_from_espo_extracts_profile_url():
    lead = {
        "description": "LinkedIn newsletter subscriber\nHeadline text\n"
        "https://www.linkedin.com/in/jane-doe/\nLI-URN:urn:li:in:janedoe"
    }
    assert SIO._slug_from_espo(lead) == "jane-doe"
    assert SIO._slug_from_espo({"description": "subscriber, no link"}) == ""
    assert SIO._slug_from_espo({}) == ""


def test_cohort_note_personalises_and_caps():
    note = SIO._cohort_note("Maria Papadopoulou")
    assert note.startswith("Hi Maria")
    assert len(note) <= SIO._NOTE_MAX
    assert "there" in SIO._cohort_note("")


@pytest.mark.asyncio
async def test_cohort_targets_scans_and_stamps(monkeypatch):
    rows = [
        ("p1", "e1", "Ann Lee"),  # resolves → target
        ("p2", "e2", "Bob Ray"),  # slug in sent_set → prior_invite stamp
        ("p3", "e3", "Cat Nil"),  # no URL → url_missing stamp
        ("p4", None, "Dan Fox"),  # no espo id → url_missing stamp
    ]
    _session(monkeypatch, _TDB([rows]))

    import app.services.espocrm_client as espo

    async def _espo_get(path):
        return {
            "e1": {"description": "sub\nhttps://www.linkedin.com/in/ann-lee/"},
            "e2": {"description": "sub\nhttps://www.linkedin.com/in/bob-ray/"},
            "e3": {"description": "subscriber, no link"},
        }[path.rsplit("/", 1)[-1]]

    monkeypatch.setattr(espo, "espo_get", _espo_get)

    stamps = []

    async def _stamp(person_id, patch, *, touch=False):
        stamps.append((person_id, patch))

    monkeypatch.setattr(SIO, "_stamp_cohort", _stamp)

    targets = await SIO._cohort_targets({"bob-ray"}, 5)
    assert targets == [{"person_id": "p1", "slug": "ann-lee", "name": "Ann Lee"}]
    by_pid = {pid: patch for pid, patch in stamps}
    assert "linkedin_invite_at" in by_pid["p2"]
    assert by_pid["p2"]["linkedin_invite_via"] == "prior_invite"
    assert by_pid["p3"] == {"linkedin_url_missing": True}
    assert by_pid["p4"] == {"linkedin_url_missing": True}


@pytest.mark.asyncio
async def test_cohort_targets_espo_failure_not_stamped(monkeypatch):
    rows = [("p1", "e1", "Ann Lee")]
    _session(monkeypatch, _TDB([rows]))

    import app.services.espocrm_client as espo

    async def _espo_get(path):
        raise RuntimeError("espo down")

    monkeypatch.setattr(espo, "espo_get", _espo_get)

    stamps = []

    async def _stamp(person_id, patch, *, touch=False):
        stamps.append((person_id, patch))

    monkeypatch.setattr(SIO, "_stamp_cohort", _stamp)

    assert await SIO._cohort_targets(set(), 5) == []
    assert stamps == []


@pytest.mark.asyncio
async def test_cohort_invite_sent_registered_and_stamped(monkeypatch):
    calls, redis = _patch_common(monkeypatch, connect={"invited": True})
    stamps, regs = [], []

    async def _cohort(sent_set, limit):
        return [{"person_id": "p1", "slug": "jane-doe", "name": "Jane Doe"}]

    async def _stamp(pid, patch, *, touch=False):
        stamps.append({"pid": pid, "patch": patch, "touch": touch})

    async def _reg(t, **kw):
        regs.append({"t": t, **kw})

    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    monkeypatch.setattr(SIO, "_stamp_cohort", _stamp)
    monkeypatch.setattr(SIO, "_register_cohort_invite", _reg)

    res = await SIO.send_profile_invites(3)
    assert res["sent"] == ["jane-doe"]
    assert res["cohort_targets"] == 1
    assert calls["connect"][0]["vanity"] == "jane-doe"
    assert "Jane" in calls["connect"][0]["note"]
    assert stamps and stamps[0]["touch"] is True
    assert stamps[0]["patch"]["linkedin_invite_via"] == "connect"
    assert regs and regs[0]["t"]["slug"] == "jane-doe"
    assert set(redis.sadded) == {"jane-doe"}


@pytest.mark.asyncio
async def test_cohort_rate_limited_returns_early(monkeypatch):
    _patch_common(monkeypatch, connect={"code": "RATE_LIMITED"})

    async def _cohort(sent_set, limit):
        return [{"person_id": "p1", "slug": "jane-doe", "name": "Jane Doe"}]

    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    res = await SIO.send_profile_invites(3)
    assert res["status"] == "rate_limited"
    assert res["sent"] == []


@pytest.mark.asyncio
async def test_cohort_pending_and_connected_stamped_terminal(monkeypatch):
    results = iter([{"code": "PENDING"}, {"already_connected": True}])

    def _connect(payload):
        return next(results)

    calls, _ = _patch_common(monkeypatch, connect=_connect)
    stamps, regs = [], []

    async def _cohort(sent_set, limit):
        return [
            {"person_id": "p1", "slug": "s-one", "name": "One"},
            {"person_id": "p2", "slug": "s-two", "name": "Two"},
        ]

    async def _stamp(pid, patch, *, touch=False):
        stamps.append({"pid": pid, "patch": patch})

    async def _reg(t, **kw):
        regs.append({"t": t, **kw})

    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    monkeypatch.setattr(SIO, "_stamp_cohort", _stamp)
    monkeypatch.setattr(SIO, "_register_cohort_invite", _reg)

    res = await SIO.send_profile_invites(2)
    assert res["sent"] == []
    vias = {s["pid"]: s["patch"]["linkedin_invite_via"] for s in stamps}
    assert vias == {"p1": "pending", "p2": "already_connected"}
    assert regs[1]["degree"] == "1st"
    assert regs[1]["mark_invited"] is False


# ── cohort lane edge branches ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_cohort_targets_zero_limit_short_circuits():
    """Zero/negative budget → no scan, no Espo calls, empty list."""
    assert await SIO._cohort_targets(set(), 0) == []
    assert await SIO._cohort_targets({"x"}, -1) == []


@pytest.mark.asyncio
async def test_cohort_targets_respects_limit(monkeypatch):
    """The limit cap breaks the scan — later resolvable leads wait for
    the next run instead of over-spending the daily budget."""
    rows = [
        ("p1", "e1", "Ann Lee"),
        ("p2", "e2", "Bob Ray"),
    ]
    _session(monkeypatch, _TDB([rows]))

    import app.services.espocrm_client as espo

    async def _espo_get(path):
        lead_id = path.rsplit("/", 1)[-1]
        return {"description": f"sub\nhttps://www.linkedin.com/in/{lead_id}/"}

    monkeypatch.setattr(espo, "espo_get", _espo_get)
    monkeypatch.setattr(SIO, "_stamp_cohort", lambda *a, **k: _coro(None))

    targets = await SIO._cohort_targets(set(), 1)
    assert targets == [{"person_id": "p1", "slug": "e1", "name": "Ann Lee"}]


@pytest.mark.asyncio
async def test_stamp_cohort_merges_metadata_and_touch(monkeypatch):
    """Real stamp: the meta_data patch merges in place, and touch=True
    records the connect request as the person's latest LinkedIn touch."""
    row = SimpleNamespace(
        meta_data={"keep": 1},
        touch_count=2,
        last_touch_at=None,
        last_touch_channel=None,
    )
    commits = []

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, model, pid):
            return row if pid == "p1" else None

        async def commit(self):
            commits.append(1)

    import app.db.session as DBS

    monkeypatch.setattr(DBS, "async_session_maker", lambda: _Sess())
    await SIO._stamp_cohort("p1", {"linkedin_invite_at": "x"}, touch=True)
    assert row.meta_data == {"keep": 1, "linkedin_invite_at": "x"}
    assert row.touch_count == 3
    assert row.last_touch_channel == "linkedin"
    assert row.last_touch_at is not None
    assert commits == [1]


@pytest.mark.asyncio
async def test_stamp_cohort_missing_row_and_db_error(monkeypatch):
    """A vanished person is a silent no-op; a dead DB is a warning, never
    a crash — the send loop must not die on stamp bookkeeping."""
    import app.db.session as DBS

    class _NoneSess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, model, pid):
            return None

        async def commit(self):
            pass

    monkeypatch.setattr(DBS, "async_session_maker", lambda: _NoneSess())
    await SIO._stamp_cohort("ghost", {"a": 1})

    class _Boom:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(DBS, "async_session_maker", lambda: _Boom())
    await SIO._stamp_cohort("p1", {"a": 1}, touch=True)


@pytest.mark.asyncio
async def test_register_cohort_invite_upserts_and_marks(monkeypatch):
    """Real registration: the cohort invitee becomes a LinkedinProspect
    tagged newsletter_cohort, then invited_at is stamped by handle."""
    import app.db.session as DBS
    import app.services.engagement as ENG

    upserted = {}
    marked = []

    async def _upsert(name, headline, degree, db, profile_slug="", geo="", extra_signals=None):
        upserted.update(
            {
                "name": name,
                "degree": degree,
                "profile_slug": profile_slug,
                "extra_signals": extra_signals,
            }
        )
        return {"handle": "jane doe"}

    async def _mark(handle, plain=False):
        marked.append((handle, plain))

    monkeypatch.setattr(ENG, "upsert_linkedin_prospect", _upsert)
    monkeypatch.setattr(DBS, "async_session_maker", lambda: _TACM(_TDB()))
    monkeypatch.setattr(SIO, "_mark_invited", _mark)

    await SIO._register_cohort_invite(
        {"person_id": "p1", "slug": "jane-doe", "name": "Jane Doe"}, degree="1st"
    )
    assert upserted["profile_slug"] == "jane-doe"
    assert upserted["extra_signals"] == {
        "source": "newsletter_cohort",
        "cohort": "linkedin_only",
    }
    assert marked == [("jane doe", False)]


@pytest.mark.asyncio
async def test_register_cohort_invite_failure_swallowed(monkeypatch):
    """A registration DB failure is logged, not raised — the invite
    already went out; losing bookkeeping must not break the lane."""
    import app.db.session as DBS
    import app.services.engagement as ENG

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(ENG, "upsert_linkedin_prospect", _boom)
    monkeypatch.setattr(DBS, "async_session_maker", lambda: _TACM(_TDB()))
    await SIO._register_cohort_invite({"person_id": "p1", "slug": "ghost", "name": ""})


@pytest.mark.asyncio
async def test_cohort_transport_error_and_budget_break(monkeypatch):
    """A transport error on /connect is logged and skipped; when the
    daily budget fills mid-cohort the loop breaks before probing more
    leads."""
    results = iter([RuntimeError("boom"), {"invited": True}])

    def _connect(payload):
        r = next(results)
        if isinstance(r, Exception):
            raise r
        return r

    calls, _ = _patch_common(monkeypatch, scrape=[], connect=_connect)

    async def _cohort(sent_set, limit):
        return [
            {"person_id": "p0", "slug": "bad-slug", "name": "Bad"},
            {"person_id": "p1", "slug": "good-slug", "name": "Good"},
            {"person_id": "p2", "slug": "never-slug", "name": "Never"},
        ]

    regs = []

    async def _reg(t, **kw):
        regs.append(t["slug"])

    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    monkeypatch.setattr(SIO, "_stamp_cohort", lambda *a, **k: _coro(None))
    monkeypatch.setattr(SIO, "_register_cohort_invite", _reg)

    res = await SIO.send_profile_invites(1)
    assert res["sent"] == ["good-slug"]
    assert len(calls["connect"]) == 2  # third lead never probed — budget break
    assert regs == ["good-slug"]


@pytest.mark.asyncio
async def test_cohort_no_recipient_stamps_url_missing(monkeypatch):
    """NO_RECIPIENT is terminal for a lead: stamped url_missing so the
    scanner stops re-offering it, and never retried this run."""
    calls, _ = _patch_common(monkeypatch, scrape=[], connect={"code": "NO_RECIPIENT"})
    stamps = []

    async def _cohort(sent_set, limit):
        return [{"person_id": "p1", "slug": "dead-slug", "name": "Dead"}]

    async def _stamp(pid, patch, *, touch=False):
        stamps.append({"pid": pid, "patch": patch, "touch": touch})

    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    monkeypatch.setattr(SIO, "_stamp_cohort", _stamp)

    res = await SIO.send_profile_invites(3)
    assert res["sent"] == []
    assert stamps == [{"pid": "p1", "patch": {"linkedin_url_missing": True}, "touch": False}]


@pytest.mark.asyncio
async def test_cohort_unhandled_code_logs_not_sent(monkeypatch):
    """An unrecognised /connect code is logged and the lead left
    unstamped for a retry on the next run."""
    calls, _ = _patch_common(monkeypatch, scrape=[], connect={"code": "WEIRD"})
    stamps = []

    async def _cohort(sent_set, limit):
        return [{"person_id": "p1", "slug": "odd-slug", "name": "Odd"}]

    async def _stamp(pid, patch, *, touch=False):
        stamps.append(patch)

    monkeypatch.setattr(SIO, "_cohort_targets", _cohort)
    monkeypatch.setattr(SIO, "_stamp_cohort", _stamp)

    res = await SIO.send_profile_invites(3)
    assert res["sent"] == []
    assert stamps == []
