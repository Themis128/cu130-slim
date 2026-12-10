"""Bluesky engagement pipeline — actor acts + feed ingest.

Real actor/ingest code; the AT Protocol client is faked at the boundary
(``_client`` / ``client.xrpc``) and the DB is a minimal async fake.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.engagement_actors import bluesky_actor
from app.worker.tasks import engagement_ingest_bsky as ingest


class _Res:
    def __init__(self, row):
        self._row = row

    def scalars(self):
        return SimpleNamespace(first=lambda: self._row)


class _DB:
    """execute() pops queued rows in order; records add()/commit()."""

    def __init__(self, rows):
        self._rows = list(rows)
        self.added = []
        self.commits = 0

    async def execute(self, stmt):
        return _Res(self._rows.pop(0) if self._rows else None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


class FakeClient:
    """Stand-in for BlueskyClient — records xrpc calls, serves canned data."""

    did = "did:plc:fake"

    def __init__(self, responses=None, errors=None):
        self.calls = []
        self.responses = responses or {}
        self.errors = errors or {}

    async def create_session(self):
        return {"accessJwt": "jwt", "did": self.did}

    def session_state(self):
        return {}

    async def xrpc(self, method, *, params=None, json_body=None):
        self.calls.append((method, params, json_body))
        if method in self.errors:
            raise self.errors[method]
        return self.responses.get(method, {})


def _action(**kw):
    base = dict(
        action="like",
        target_post_id="at://did:plc:author/app.bsky.feed.post/abc123",
        comment_draft=None,
        platform="bluesky",
        target_author="alice.bsky.social",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _acct():
    return SimpleNamespace(
        access_token_enc="enc",
        username="cloudless.gr",
        account_id="did:plc:me",
        meta_data={},
    )


@pytest.fixture
def bsky_env(monkeypatch):
    """Fake client + no-op session persistence for actor tests."""
    holder = {}

    def _fake_client(account):
        return holder["client"]

    monkeypatch.setattr(bluesky_actor, "_client", _fake_client)
    monkeypatch.setattr(
        "app.services.bluesky_api.persist_session", lambda acct, client: None
    )
    monkeypatch.setattr(
        "app.services.bluesky_api.apply_429_backoff", lambda acct, minutes=120: None
    )
    return holder


# ── actor ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_act_no_account():
    assert await bluesky_actor.act(_action(), _DB([None])) == {
        "error": "no active bluesky account"
    }


@pytest.mark.asyncio
async def test_act_like_records_subject(bsky_env):
    client = FakeClient(
        responses={
            "app.bsky.feed.getPosts": {"posts": [{"uri": "at://x/y", "cid": "cid-1"}]},
            "com.atproto.repo.createRecord": {"uri": "at://me/like/1", "cid": "c"},
        }
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert res == {"ok": True}
    get_posts = next(c for c in client.calls if c[0] == "app.bsky.feed.getPosts")
    assert get_posts[1] == {"uris": [_action().target_post_id]}
    create = next(c for c in client.calls if c[0] == "com.atproto.repo.createRecord")
    assert create[2]["collection"] == "app.bsky.feed.like"
    assert create[2]["record"]["subject"] == {"uri": "at://x/y", "cid": "cid-1"}
    assert create[2]["record"]["createdAt"].endswith("Z")


@pytest.mark.asyncio
async def test_act_comment_reply_structure(bsky_env):
    client = FakeClient(
        responses={
            "app.bsky.feed.getPosts": {"posts": [{"uri": "at://x/y", "cid": "cid-9"}]},
            "com.atproto.repo.createRecord": {"uri": "at://me/post/1", "cid": "c"},
        }
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(
        _action(action="comment", comment_draft="nice breakdown, thanks"),
        _DB([_acct()]),
    )
    assert res == {"ok": True}
    create = next(c for c in client.calls if c[0] == "com.atproto.repo.createRecord")
    assert create[2]["collection"] == "app.bsky.feed.post"
    rec = create[2]["record"]
    assert rec["text"] == "nice breakdown, thanks"
    assert rec["reply"]["root"] == {"uri": "at://x/y", "cid": "cid-9"}
    assert rec["reply"]["parent"] == rec["reply"]["root"]


@pytest.mark.asyncio
async def test_act_comment_preserves_thread_root(bsky_env):
    client = FakeClient(
        responses={
            "app.bsky.feed.getPosts": {
                "posts": [
                    {
                        "uri": "at://x/reply",
                        "cid": "cid-reply",
                        "record": {
                            "reply": {
                                "root": {"uri": "at://x/root", "cid": "cid-root"},
                                "parent": {"uri": "at://x/parent", "cid": "cid-parent"},
                            }
                        },
                    }
                ]
            },
            "com.atproto.repo.createRecord": {"uri": "at://me/post/1", "cid": "c"},
        }
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(
        _action(action="comment", comment_draft="useful point about the root thread"),
        _DB([_acct()]),
    )
    assert res == {"ok": True}
    create = next(c for c in client.calls if c[0] == "com.atproto.repo.createRecord")
    rec = create[2]["record"]
    assert rec["reply"]["root"] == {"uri": "at://x/root", "cid": "cid-root"}
    assert rec["reply"]["parent"] == {"uri": "at://x/reply", "cid": "cid-reply"}


@pytest.mark.asyncio
async def test_act_session_error_is_row_skip_not_sweep_exception(bsky_env):
    from app.services.bluesky_api import BlueskyAPIError

    class SessionFailClient(FakeClient):
        async def create_session(self):
            raise BlueskyAPIError(401, "invalid app password", "https://bsky.social/xrpc/createSession")

    bsky_env["client"] = SessionFailClient()
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert res["skip"] is True
    assert "session HTTP 401" in res["error"]


@pytest.mark.asyncio
async def test_act_honors_create_session_backoff(bsky_env):
    from datetime import UTC, datetime, timedelta

    acct = _acct()
    acct.meta_data = {
        "bsky_backoff_until": (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    }
    bsky_env["client"] = FakeClient()
    res = await bluesky_actor.act(_action(), _DB([acct]))
    assert res == {"error": "bluesky 429 backoff active", "skip": True}
    assert bsky_env["client"].calls == []


@pytest.mark.asyncio
async def test_act_repost_collection(bsky_env):
    client = FakeClient(
        responses={
            "app.bsky.feed.getPosts": {"posts": [{"uri": "at://x/y", "cid": "cid-2"}]},
            "com.atproto.repo.createRecord": {},
        }
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(action="repost"), _DB([_acct()]))
    assert res == {"ok": True}
    create = next(c for c in client.calls if c[0] == "com.atproto.repo.createRecord")
    assert create[2]["collection"] == "app.bsky.feed.repost"


@pytest.mark.asyncio
async def test_act_unknown_action(bsky_env):
    client = FakeClient(
        responses={"app.bsky.feed.getPosts": {"posts": [{"uri": "at://x/y", "cid": "c"}]}}
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(action="follow"), _DB([_acct()]))
    assert "unknown action" in res["error"]


@pytest.mark.asyncio
async def test_act_bad_uri(bsky_env):
    bsky_env["client"] = FakeClient()
    res = await bluesky_actor.act(
        _action(target_post_id="not-a-uri"), _DB([_acct()])
    )
    assert "at-uri" in res["error"]


@pytest.mark.asyncio
async def test_act_empty_comment_draft(bsky_env):
    client = FakeClient(
        responses={"app.bsky.feed.getPosts": {"posts": [{"uri": "at://x/y", "cid": "c"}]}}
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(
        _action(action="comment", comment_draft=""), _DB([_acct()])
    )
    assert "empty comment draft" in res["error"]


@pytest.mark.asyncio
async def test_act_missing_post(bsky_env):
    client = FakeClient(responses={"app.bsky.feed.getPosts": {"posts": []}})
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert "not found" in res["error"]


@pytest.mark.asyncio
async def test_act_429_is_skip_not_failure(bsky_env):
    from app.services.bluesky_api import BlueskyAPIError

    client = FakeClient(
        errors={
            "app.bsky.feed.getPosts": BlueskyAPIError(
                429, "rate limited", "https://bsky.social/xrpc/x"
            )
        }
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert res["skip"] is True
    assert "429" in res["error"]


# ── ingest helpers ─────────────────────────────────────────────────────


def test_day_query_deterministic_and_known():
    q1 = ingest._day_query()
    q2 = ingest._day_query()
    assert q1 == q2
    assert q1 in ingest.QUERIES


def test_posted_at_parsing():
    assert ingest._posted_at("2026-12-10T01:02:03.000Z").year == 2026
    assert ingest._posted_at("").tzinfo is not None
    assert ingest._posted_at("garbage").tzinfo is not None


@pytest.mark.asyncio
async def test_collect_dedupes_and_normalizes():
    client = FakeClient(
        responses={
            "app.bsky.feed.getTimeline": {
                "feed": [
                    {
                        "post": {
                            "uri": "at://did:plc:a/app.bsky.feed.post/1",
                            "cid": "c1",
                            "author": {"did": "did:plc:a", "handle": "a.bsky.social"},
                            "record": {"text": "hello", "createdAt": "2026-12-10T00:00:00.000Z"},
                        }
                    }
                ]
            },
            "app.bsky.feed.searchPosts": {
                "posts": [
                    {
                        "uri": "at://did:plc:a/app.bsky.feed.post/1",  # dupe of timeline
                        "cid": "c1",
                        "author": {"did": "did:plc:a"},
                        "record": {"text": "dup"},
                    },
                    {
                        "uri": "at://did:plc:b/app.bsky.feed.post/2",
                        "cid": "c2",
                        "author": {"did": "did:plc:b", "handle": "b.bsky.social", "displayName": "Bee"},
                        "record": {"text": "world", "createdAt": "2026-12-10T01:00:00.000Z"},
                    },
                ]
            },
        }
    )
    posts = await ingest._collect(client, "greek startups")
    assert [p["uri"] for p in posts] == [
        "at://did:plc:a/app.bsky.feed.post/1",
        "at://did:plc:b/app.bsky.feed.post/2",
    ]
    assert posts[1]["author_name"] == "Bee"
    assert posts[1]["author_handle"] == "b.bsky.social"


@pytest.mark.asyncio
async def test_followed_set_batches_profiles():
    client = FakeClient(
        responses={
            "app.bsky.actor.getProfiles": {
                "profiles": [
                    {"did": "did:plc:a", "viewer": {"following": "at://x"}},
                    {"did": "did:plc:b", "viewer": {}},
                ]
            }
        }
    )
    followed = await ingest._followed_set(client, ["did:plc:a", "did:plc:b", "did:plc:a"])
    assert followed == {"did:plc:a"}
    call = next(c for c in client.calls if c[0] == "app.bsky.actor.getProfiles")
    assert call[1]["actors"] == ["did:plc:a", "did:plc:b"]  # deduped


@pytest.mark.asyncio
async def test_run_inserts_new_candidates(monkeypatch):
    client = FakeClient(
        responses={
            "app.bsky.feed.getTimeline": {
                "feed": [
                    {
                        "post": {
                            "uri": "at://did:plc:a/app.bsky.feed.post/1",
                            "cid": "c1",
                            "author": {"did": "did:plc:a", "handle": "a.bsky.social"},
                            "record": {"text": "hello world " * 20, "createdAt": "2026-12-10T00:00:00.000Z"},
                        }
                    }
                ]
            },
            "app.bsky.feed.searchPosts": {"posts": []},
            "app.bsky.actor.getProfiles": {"profiles": []},
        }
    )
    monkeypatch.setattr(bluesky_actor, "_client", lambda acct: client)
    monkeypatch.setattr("app.services.bluesky_api.persist_session", lambda a, c: None)

    db = _DB([_acct(), None])  # account lookup, then no existing candidate
    # _account_client → _run share one session; rows order: acct, then per-post exists check
    result = await ingest._ingest(db)
    assert result["new_candidates"] == 1
    assert db.added[0].platform == "bluesky"
    assert db.added[0].post_id.startswith("at://")


@pytest.mark.asyncio
async def test_ingest_honors_create_session_backoff(monkeypatch):
    from datetime import UTC, datetime, timedelta

    acct = _acct()
    acct.meta_data = {
        "bsky_backoff_until": (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    }
    client = FakeClient()
    monkeypatch.setattr(bluesky_actor, "_client", lambda account: client)
    result = await ingest._ingest(_DB([acct]))
    assert result == {"skipped": "bluesky 429 backoff active"}
    assert client.calls == []


@pytest.mark.asyncio
async def test_ingest_429_applies_backoff_and_returns_error(monkeypatch):
    from app.services.bluesky_api import BlueskyAPIError

    client = FakeClient(
        errors={
            "app.bsky.feed.getTimeline": BlueskyAPIError(
                429, "rate limited", "https://bsky.social/xrpc/timeline"
            )
        }
    )
    monkeypatch.setattr(bluesky_actor, "_client", lambda account: client)
    monkeypatch.setattr("app.services.bluesky_api.persist_session", lambda a, c: None)
    monkeypatch.setattr("app.services.bluesky_api.apply_429_backoff", lambda a, minutes=120: None)
    result = await ingest._ingest(_DB([_acct()]))
    assert result["error"].startswith("429:")


@pytest.mark.asyncio
async def test_ingest_collect_exception_is_returned_not_raised(monkeypatch):
    client = FakeClient(errors={"app.bsky.feed.getTimeline": RuntimeError("network wedge")})
    monkeypatch.setattr(bluesky_actor, "_client", lambda account: client)
    monkeypatch.setattr("app.services.bluesky_api.persist_session", lambda a, c: None)
    result = await ingest._ingest(_DB([_acct()]))
    assert "network wedge" in result["error"]


@pytest.mark.asyncio
async def test_run_skips_existing_candidate(monkeypatch):
    client = FakeClient(
        responses={
            "app.bsky.feed.getTimeline": {
                "feed": [
                    {
                        "post": {
                            "uri": "at://did:plc:a/app.bsky.feed.post/1",
                            "cid": "c1",
                            "author": {"did": "did:plc:a", "handle": "a.bsky.social"},
                            "record": {"text": "hello", "createdAt": "2026-12-10T00:00:00.000Z"},
                        }
                    }
                ]
            },
            "app.bsky.feed.searchPosts": {"posts": []},
            "app.bsky.actor.getProfiles": {"profiles": []},
        }
    )
    monkeypatch.setattr(bluesky_actor, "_client", lambda account: client)
    monkeypatch.setattr("app.services.bluesky_api.persist_session", lambda a, c: None)

    db = _DB([_acct(), object()])  # account lookup, then existing candidate
    result = await ingest._ingest(db)
    assert result["new_candidates"] == 0
    assert db.added == []


def test_actor_client_decrypts_token_and_uses_pds(monkeypatch):
    captured = {}

    class ClientCtor:
        def __init__(self, identifier, app_password, pds_url):
            captured.update(identifier=identifier, app_password=app_password, pds_url=pds_url)

    monkeypatch.setattr("app.services.bluesky_api.BlueskyClient", ClientCtor)
    monkeypatch.setattr("app.core.security.decrypt_token", lambda enc: f"pw-{enc!r}")
    acct = _acct()
    acct.access_token_enc = b"enc"
    acct.meta_data = {"pds_url": "https://pds.example"}
    bluesky_actor._client(acct)
    assert captured["identifier"] == "cloudless.gr"
    assert captured["app_password"].startswith("pw-b'enc'")
    assert captured["pds_url"] == "https://pds.example"

    acct.access_token_enc = "enc"
    acct.meta_data = {}
    bluesky_actor._client(acct)
    assert captured["pds_url"] == "https://bsky.social"


@pytest.mark.asyncio
async def test_act_session_429_applies_backoff_and_skips(bsky_env):
    from app.services.bluesky_api import BlueskyAPIError

    class Session429Client(FakeClient):
        async def create_session(self):
            raise BlueskyAPIError(429, "rate limited", "https://bsky.social/xrpc/createSession")

    bsky_env["client"] = Session429Client()
    db = _DB([_acct()])
    res = await bluesky_actor.act(_action(), db)
    assert res["skip"] is True
    assert "session HTTP 429" in res["error"]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_act_session_init_exception_is_row_skip(bsky_env, monkeypatch):
    def _broken(account):
        raise RuntimeError("decrypt wedge")

    monkeypatch.setattr(bluesky_actor, "_client", _broken)
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert res["skip"] is True
    assert "session init: RuntimeError" in res["error"]


@pytest.mark.asyncio
async def test_act_post_without_cid_is_not_found(bsky_env):
    client = FakeClient(responses={"app.bsky.feed.getPosts": {"posts": [{"uri": "at://x/y"}]}})
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert "not found" in res["error"]


@pytest.mark.asyncio
async def test_act_non429_api_error_returns_failure(bsky_env):
    from app.services.bluesky_api import BlueskyAPIError

    client = FakeClient(
        errors={
            "app.bsky.feed.getPosts": BlueskyAPIError(
                500, "pds outage", "https://bsky.social/xrpc/getPosts"
            )
        }
    )
    bsky_env["client"] = client
    res = await bluesky_actor.act(_action(), _DB([_acct()]))
    assert res["error"].startswith("500:")
    assert "skip" not in res


@pytest.mark.asyncio
async def test_collect_without_query_reads_timeline_only():
    client = FakeClient(
        responses={
            "app.bsky.feed.getTimeline": {
                "feed": [
                    {
                        "post": {
                            "uri": "at://did:plc:a/app.bsky.feed.post/1",
                            "cid": "c1",
                            "author": {"did": "did:plc:a"},
                            "record": {"text": "hello"},
                        }
                    }
                ]
            }
        }
    )
    posts = await ingest._collect(client, "")
    assert len(posts) == 1
    assert not any(c[0] == "app.bsky.feed.searchPosts" for c in client.calls)


@pytest.mark.asyncio
async def test_followed_set_batches_more_than_25():
    dids = [f"did:plc:{i}" for i in range(26)]
    client = FakeClient(responses={"app.bsky.actor.getProfiles": {"profiles": []}})
    await ingest._followed_set(client, dids)
    calls = [c for c in client.calls if c[0] == "app.bsky.actor.getProfiles"]
    assert len(calls) == 2
    assert len(calls[0][1]["actors"]) == 25
    assert len(calls[1][1]["actors"]) == 1


@pytest.mark.asyncio
async def test_ingest_no_active_account():
    result = await ingest._ingest(_DB([None]))
    assert result == {"error": "no active bluesky account"}


@pytest.mark.asyncio
async def test_ingest_non429_api_error(monkeypatch):
    from app.services.bluesky_api import BlueskyAPIError

    client = FakeClient(
        errors={
            "app.bsky.feed.getTimeline": BlueskyAPIError(
                500, "pds outage", "https://bsky.social/xrpc/timeline"
            )
        }
    )
    monkeypatch.setattr(bluesky_actor, "_client", lambda account: client)
    monkeypatch.setattr("app.services.bluesky_api.persist_session", lambda a, c: None)
    result = await ingest._ingest(_DB([_acct()]))
    assert result["error"].startswith("500:")


@pytest.mark.asyncio
async def test_run_uses_task_session(monkeypatch):
    class _CM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    async def _fake_ingest(db):
        return {"ok": True}

    monkeypatch.setattr("app.worker._async.task_session", lambda: _CM())
    monkeypatch.setattr(ingest, "_ingest", _fake_ingest)
    assert await ingest._run() == {"ok": True}


def test_task_wrapper_runs_and_records_artifact(monkeypatch):
    import app.worker._async as worker_async
    import app.worker.tasks._ingest_artifact as artifact

    async def _fake_run_impl():
        return {"ok": True}

    async def _fake_artifact(action, result):
        return None

    seen = []

    def _fake_run_async(coro):
        seen.append(coro)
        coro.close()
        return {"ok": True} if len(seen) == 1 else None

    monkeypatch.setattr(ingest, "_run", _fake_run_impl)
    monkeypatch.setattr(artifact, "record_ingest_artifact", _fake_artifact)
    monkeypatch.setattr(worker_async, "run_async", _fake_run_async)
    assert ingest.ingest_bluesky_feed() == {"ok": True}
    assert len(seen) == 2
