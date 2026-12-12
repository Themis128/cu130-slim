"""Engagement actors — X/Threads REST + LinkedIn/IG/FB/TikTok browser bridges.

Real actor code; HTTP is served by httpx.MockTransport and the DB/session
lookups are faked at the boundary.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from app.services.engagement_actors import (
    fb_actor,
    ig_actor,
    linkedin_actor,
    threads_actor,
    tiktok_actor,
    x_actor,
)

_RealClient = httpx.AsyncClient


def _mock_http(monkeypatch, mod, handler):
    """Route every AsyncClient the actor opens through ``handler``."""
    calls: list[httpx.Request] = []

    def _h(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return handler(req)

    def _factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(_h)
        return _RealClient(*a, **kw)

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    return calls


async def _nosleep(*_a, **_k):
    return None


def _action(**kw):
    base = dict(action="like", target_post_id="123", comment_draft=None, platform="x", target_author="a")
    base.update(kw)
    return SimpleNamespace(**base)


class _Res:
    def __init__(self, row):
        self._row = row

    def scalars(self):
        return SimpleNamespace(first=lambda: self._row)


class _DB:
    def __init__(self, row):
        self.row = row

    async def execute(self, stmt):
        return _Res(self.row)


def _acct(meta=None, account_id="uid-th"):
    return SimpleNamespace(access_token_enc="enc", account_id=account_id, meta_data=meta)


# ── X ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_x_no_account():
    assert await x_actor.act(_action(), _DB(None)) == {"error": "no active twitter account"}


@pytest.mark.asyncio
async def test_x_empty_decrypted_token(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "")
    assert await x_actor.act(_action(), _DB(_acct())) == {"error": "no active twitter account"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,path",
    [("like", "/2/users/1/likes"), ("repost", "/2/users/1/retweets"), ("comment", "/2/tweets")],
)
async def test_x_actions_success(monkeypatch, kind, path):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    calls = _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(201, json={"data": {"id": "9"}}))
    out = await x_actor.act(_action(action=kind, comment_draft="hi"), _DB(_acct({"user_id": "1"})))
    assert out == {"ok": True, "resp": {"id": "9"}}
    assert calls[0].url.path == path
    assert calls[0].headers["Authorization"] == "Bearer tok"
    body = json.loads(calls[0].content)
    if kind == "comment":
        assert body == {"text": "hi", "reply": {"in_reply_to_tweet_id": "123"}}
    else:
        assert body == {"tweet_id": "123"}


@pytest.mark.asyncio
async def test_x_comment_empty_and_unknown_action(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(200, json={}))
    db = _DB(_acct(None, account_id="7"))
    assert await x_actor.act(_action(action="comment"), db) == {"error": "empty comment draft"}
    assert await x_actor.act(_action(action="dance"), db) == {"error": "unknown action dance"}


@pytest.mark.asyncio
async def test_x_credit_depleted_and_failure(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(402, text="pay"))
    db = _DB(_acct({"user_id": "8"}))
    assert await x_actor.act(_action(), db) == {"error": "x credits depleted", "skip": True}
    _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(403, text="forbidden"))
    assert await x_actor.act(_action(), db) == {"error": "403: forbidden"}


# ── X user-id resolution ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_x_resolve_user_id_meta_and_account_id(monkeypatch):
    acct = _acct({"user_id": "55"})
    assert await x_actor.resolve_user_id(acct) == "55"
    assert acct.meta_data == {"user_id": "55"}  # valid id left untouched

    acct = _acct({"other": 1}, account_id="66")
    assert await x_actor.resolve_user_id(acct) == "66"
    assert acct.meta_data["user_id"] == "66"  # persisted for next time

    # malformed meta user_id falls through to a numeric account_id
    acct = _acct({"user_id": "u1"}, account_id="77")
    assert await x_actor.resolve_user_id(acct) == "77"
    assert acct.meta_data["user_id"] == "77"

    # malformed meta + non-numeric account_id + no token → unresolvable
    acct = _acct({"user_id": "u1"}, account_id="uid-th")
    assert await x_actor.resolve_user_id(acct) is None


@pytest.mark.asyncio
async def test_x_resolve_user_id_via_users_me(monkeypatch):
    calls = _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(200, json={"data": {"id": "88"}}))
    acct = _acct(None, account_id="")
    assert await x_actor.resolve_user_id(acct, token="tok") == "88"
    assert acct.meta_data["user_id"] == "88"
    assert calls[0].url.path == "/2/users/me"
    assert calls[0].headers["Authorization"] == "Bearer tok"


@pytest.mark.asyncio
async def test_x_resolve_user_id_users_me_failures(monkeypatch):
    # refused → None; http error → None; malformed id in body → None
    _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(401))
    assert await x_actor.resolve_user_id(_acct(None, account_id=""), token="tok") is None

    def boom(req):
        raise httpx.ConnectError("down", request=req)

    _mock_http(monkeypatch, x_actor, boom)
    assert await x_actor.resolve_user_id(_acct(None, account_id=""), token="tok") is None

    _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(200, json={"data": {"id": "abc"}}))
    acct = _acct(None, account_id="")
    assert await x_actor.resolve_user_id(acct, token="tok") is None
    assert (acct.meta_data or {}).get("user_id") is None


@pytest.mark.asyncio
async def test_x_act_no_user_id(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    calls = _mock_http(monkeypatch, x_actor, lambda r: httpx.Response(401))
    out = await x_actor.act(_action(), _DB(_acct({"user_id": "bad"}, account_id="bad")))
    assert out == {"error": "no x user id — set meta_data.user_id or a numeric account_id"}
    assert all(c.url.path == "/2/users/me" for c in calls)  # never posts to /users/None/


# ── Threads ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_threads_no_account():
    assert await threads_actor.act(_action(), _DB(None)) == {"error": "no active threads account"}


@pytest.mark.asyncio
async def test_threads_like_skips_and_empty_draft(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    db = _DB(_acct())
    out = await threads_actor.act(_action(action="like"), db)
    assert out["skip"] is True
    assert await threads_actor.act(_action(action="comment"), db) == {"error": "empty comment draft"}


@pytest.mark.asyncio
async def test_threads_reply_publish_flow(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")

    def handler(req):
        if req.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"id": "pub1"})

    calls = _mock_http(monkeypatch, threads_actor, handler)
    out = await threads_actor.act(_action(action="comment", comment_draft="nice"), _DB(_acct()))
    assert out == {"ok": True, "resp": {"id": "pub1"}}
    assert calls[0].url.path == "/v1.0/uid-th/threads"
    assert b"reply_to_id=123" in calls[0].content
    assert b"creation_id=c1" in calls[1].content


@pytest.mark.asyncio
async def test_threads_create_and_publish_failures(monkeypatch):
    import app.core.security as sec

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "tok")
    _mock_http(monkeypatch, threads_actor, lambda r: httpx.Response(400, text="bad"))
    out = await threads_actor.act(_action(action="comment", comment_draft="x"), _DB(_acct()))
    assert out == {"error": "400: bad"}

    def handler(req):
        if req.url.path.endswith("/threads"):
            return httpx.Response(201, json={"id": "c1"})
        return httpx.Response(500, text="boom")

    _mock_http(monkeypatch, threads_actor, handler)
    out = await threads_actor.act(_action(action="comment", comment_draft="x"), _DB(_acct()))
    assert out == {"error": "publish 500: boom"}


# ── LinkedIn sidecar ───────────────────────────────────────────────────


def _li_handler(health, result=201, ui_result=None):
    """ui_result: canned return for permalink-UI evals (like/repost JS).

    Comment JS goes through the voyager fetch path and keeps returning
    ``result``; like/repost JS contains marker strings we match on.
    """

    def h(req):
        if req.url.path == "/health":
            return httpx.Response(200, json=health)
        body = json.loads(req.content or b"{}")
        expr = body.get("expr") or ""
        if ui_result is not None and ("Reaction button state" in expr or "repostBtn" in expr):
            return httpx.Response(200, json={"result": ui_result})
        return httpx.Response(200, json={"result": result})

    return h


@pytest.mark.asyncio
async def test_linkedin_rate_limited_and_no_session(monkeypatch):
    _mock_http(monkeypatch, linkedin_actor, _li_handler({"rate_limited": True}))
    assert await linkedin_actor.act(_action(), None) == {"error": "rate_limited", "skip": True}
    _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": False}))
    assert await linkedin_actor.act(_action(), None) == {"error": "no_session"}


@pytest.mark.asyncio
async def test_linkedin_like_and_comment(monkeypatch):
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, ui_result="liked"))
    out = await linkedin_actor.act(_action(target_post_id="urn:li:activity:777"), None)
    assert out == {
        "ok": True,
        "resp": {"ui": "liked", "url": "https://www.linkedin.com/feed/update/urn:li:activity:777/"},
    }
    nav = [c for c in calls if c.url.path == "/debug/navigate"]
    assert nav and "urn:li:activity:777" in json.loads(nav[0].content)["url"]

    out = await linkedin_actor.act(_action(action="comment", comment_draft='say "hi"', target_post_id="urn:li:ugcPost:5"), None)
    assert out["ok"] is True
    expr = json.loads(calls[-1].content)["expr"]
    assert json.dumps('say "hi"') in expr
    assert "urn:li:ugcPost:5" in expr


@pytest.mark.asyncio
async def test_linkedin_comment_empty_repost_and_failure(monkeypatch):
    _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, ui_result="reposted"))
    assert await linkedin_actor.act(_action(action="comment"), None) == {"error": "empty comment draft"}
    out = await linkedin_actor.act(_action(action="repost", target_post_id="urn:li:activity:9"), None)
    assert out["ok"] is True and out["resp"]["ui"] == "reposted"

    _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, ui_result="no-like-button"))
    assert await linkedin_actor.act(_action(target_post_id="urn:li:activity:1"), None) == {"error": "ui_like: no-like-button"}


# ── LinkedIn official-API comment path ────────────────────────────────


def _li_person_acc(meta=None):
    return SimpleNamespace(
        access_token_enc=b"enc",
        account_id="a6JQwITmH3",
        meta_data=meta or {},
    )


def _patch_li_api(monkeypatch, result=None, raises=None, seen=None):
    """Patch decrypt_token + LinkedInAPIClient; returns the fake client."""
    import app.core.security as sec
    import app.services.linkedin_api as la

    monkeypatch.setattr(sec, "decrypt_token", lambda v: "person-tok")

    class _Client:
        def __init__(self, access_token):
            self.access_token = access_token

        async def create_comment(self, post_urn, text, *, creator_urn):
            if seen is not None:
                seen.update(post_urn=post_urn, text=text, creator_urn=creator_urn)
            if raises:
                raise raises
            return result

    monkeypatch.setattr(la, "LinkedInAPIClient", _Client)


@pytest.mark.asyncio
async def test_linkedin_api_comment_success_no_sidecar(monkeypatch):
    from app.services.linkedin_api import LinkedInPostResult

    seen: dict = {}
    _patch_li_api(
        monkeypatch,
        result=LinkedInPostResult(success=True, platform_post_id="c-123"),
        seen=seen,
    )
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}))
    db = _DB(_li_person_acc())
    out = await linkedin_actor.act(_action(action="comment", comment_draft="nice post", target_post_id="urn:li:ugcPost:42"), db)
    assert out == {"ok": True, "resp": {"via": "official-api", "comment_id": "c-123"}}
    # API answered — the browser sidecar must NOT also fire (no duplicate)
    assert calls == []
    assert seen == {
        "post_urn": "urn:li:ugcPost:42",
        "text": "nice post",
        "creator_urn": "urn:li:person:a6JQwITmH3",
    }


@pytest.mark.asyncio
async def test_linkedin_api_comment_uses_author_urn(monkeypatch):
    from app.services.linkedin_api import LinkedInPostResult

    seen: dict = {}
    _patch_li_api(
        monkeypatch,
        result=LinkedInPostResult(success=True, platform_post_id="c-1"),
        seen=seen,
    )
    _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}))
    db = _DB(_li_person_acc({"author_urn": "urn:li:person:custom-1"}))
    await linkedin_actor.act(_action(action="comment", comment_draft="x", target_post_id="urn:li:ugcPost:1"), db)
    assert seen["creator_urn"] == "urn:li:person:custom-1"


@pytest.mark.asyncio
async def test_linkedin_api_comment_refusal_never_hits_sidecar(monkeypatch):
    from app.services.linkedin_api import LinkedInPostResult

    _patch_li_api(
        monkeypatch,
        result=LinkedInPostResult(success=False, error="HTTP 403: forbidden"),
    )
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}))
    db = _DB(_li_person_acc())
    out = await linkedin_actor.act(_action(action="comment", comment_draft="x", target_post_id="urn:li:ugcPost:9"), db)
    assert out["skip"] is True
    assert "api_refused" in out["error"]
    assert calls == []


@pytest.mark.asyncio
async def test_linkedin_api_comment_grouppost_refusal_falls_back_to_sidecar(monkeypatch):
    # groupPost/threadUrn refusals are capability gaps, not definitive answers —
    # the sidecar's voyager threadUrn comment is the working lane for group posts.
    from app.services.linkedin_api import LinkedInPostResult

    _patch_li_api(
        monkeypatch,
        result=LinkedInPostResult(
            success=False,
            error='HTTP 400: {"message":"root value urn:li:groupPost:13927-1 is of type groupPost"}',
        ),
    )
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, 201))
    db = _DB(_li_person_acc())
    out = await linkedin_actor.act(_action(action="comment", comment_draft="x", target_post_id="urn:li:activity:9"), db)
    assert out == {"ok": True, "resp": {"voyager_status": 201}}
    assert calls


@pytest.mark.asyncio
async def test_linkedin_api_comment_infra_failure_falls_back(monkeypatch):
    # No active person account → infra path → sidecar still gets the action
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, 201))
    out = await linkedin_actor.act(_action(action="comment", comment_draft="hi", target_post_id="urn:li:ugcPost:7"), _DB(None))
    assert out == {"ok": True, "resp": {"voyager_status": 201}}
    assert calls


@pytest.mark.asyncio
async def test_linkedin_api_comment_exception_falls_back(monkeypatch):
    _patch_li_api(monkeypatch, raises=RuntimeError("boom"))
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, 201))
    db = _DB(_li_person_acc())
    out = await linkedin_actor.act(_action(action="comment", comment_draft="hi", target_post_id="urn:li:ugcPost:8"), db)
    assert out == {"ok": True, "resp": {"voyager_status": 201}}
    assert calls


@pytest.mark.asyncio
async def test_linkedin_like_skips_api_path(monkeypatch):
    # Likes have no member API — must go straight to the sidecar even with an account
    seen: dict = {}
    _patch_li_api(monkeypatch, result=None, seen=seen)
    calls = _mock_http(monkeypatch, linkedin_actor, _li_handler({"has_session": True}, ui_result="liked"))
    out = await linkedin_actor.act(_action(), _DB(_li_person_acc()))
    assert out == {"ok": True, "resp": {"ui": "liked", "url": "https://www.linkedin.com/feed/update/123/"}}
    assert seen == {}
    assert calls  # like went to the sidecar


# ── browser-bridge actors (IG / FB / TikTok) ──────────────────────────


def _bridge(result, start_fails=False):
    def h(req):
        if req.url.path == "/session/start" and start_fails:
            raise httpx.ConnectError("busy", request=req)
        if req.url.path == "/session/evaluate":
            return httpx.Response(200, json={"result": result})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_ig_non_like_skips():
    out = await ig_actor.act(_action(action="comment"), None)
    assert out == {"error": "ig: comment not auto-acted", "skip": True}


def _ig_bridge(result, logged_out=False, nav_status=200):
    """Bridge mock that answers the logged-out probe, then the like eval."""

    def h(req):
        if req.url.path == "/session/navigate":
            return httpx.Response(nav_status, json={})
        if req.url.path == "/session/evaluate":
            expr = json.loads(req.content)["expression"]
            if expr == ig_actor.LOGGED_OUT_JS:
                return httpx.Response(200, json={"result": logged_out})
            return httpx.Response(200, json={"result": result})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,expected",
    [
        ("liked", {"ok": True}),
        ("already-liked", {"ok": True, "resp": {"note": "already-liked"}}),
        ("", {"error": "browser busy", "skip": True}),
        ("wrong-page", {"error": "wrong-page", "skip": True}),
        ("no-like-btn", {"error": "no-like-btn", "skip": True}),
        ("click-unverified", {"error": "click-unverified", "skip": True}),
        ("weird", {"error": "weird"}),
    ],
)
async def test_ig_like_outcomes(monkeypatch, result, expected):
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge(result))
    assert await ig_actor.act(_action(target_post_id="ABCDE"), None) == expected
    assert "ABCDE" in json.loads(calls[-1].content)["expression"]


@pytest.mark.asyncio
async def test_ig_like_navigates_to_post_page(monkeypatch):
    import asyncio as _aio

    monkeypatch.setattr(_aio, "sleep", _nosleep)
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge("liked"))
    assert await ig_actor.act(_action(target_post_id="Cx8ab_-12"), None) == {"ok": True}
    navs = [c for c in calls if c.url.path == "/session/navigate"]
    assert json.loads(navs[0].content) == {"url": "https://www.instagram.com/p/Cx8ab_-12/"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    ["Cx8ab_-12", "/p/Cx8ab_-12/", "/reel/Cx8ab_-12/", "https://www.instagram.com/p/Cx8ab_-12/", "https://www.instagram.com/reel/Cx8ab_-12/?igsh=abc"],
)
async def test_ig_shortcode_forms(monkeypatch, target):
    assert ig_actor._shortcode(target) == "Cx8ab_-12"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["", None, "1234", "https://www.instagram.com/explore/", "!!!!bad"])
async def test_ig_like_bad_target(monkeypatch, target):
    assert await ig_actor.act(_action(target_post_id=target), None) == {"error": "target is not an IG post shortcode/url"}


@pytest.mark.asyncio
async def test_ig_like_logged_out_and_nav_refused(monkeypatch):
    import asyncio as _aio

    monkeypatch.setattr(_aio, "sleep", _nosleep)
    _mock_http(monkeypatch, ig_actor, _ig_bridge("liked", logged_out=True))
    assert await ig_actor.act(_action(target_post_id="ABCDE"), None) == {"error": "instagram session logged out", "skip": True}
    _mock_http(monkeypatch, ig_actor, _ig_bridge("liked", nav_status=409))
    assert await ig_actor.act(_action(target_post_id="ABCDE"), None) == {"error": "browser busy: HTTP 409", "skip": True}


@pytest.mark.asyncio
async def test_ig_browser_busy(monkeypatch):
    _mock_http(monkeypatch, ig_actor, _bridge("liked", start_fails=True))
    assert await ig_actor.act(_action(target_post_id="ABCDE"), None) == {"error": "browser busy", "skip": True}


@pytest.mark.asyncio
async def test_ig_start_refused_is_retry_later_not_teardown(monkeypatch):
    """The shared engagement-browser answers 409 when another platform holds
    it — IG must skip (retry next sweep), never force-restart it."""

    def h(req):
        if req.url.path == "/session/start":
            return httpx.Response(409, json={})
        return httpx.Response(200, json={})

    calls = _mock_http(monkeypatch, ig_actor, h)
    out = await ig_actor.act(_action(target_post_id="ABCDE"), None)
    assert out == {"error": "browser busy: HTTP 409", "skip": True}
    assert json.loads(calls[0].content) == {"platform": "instagram"}  # no force=True
    assert all(c.url.path == "/session/start" for c in calls)  # aborted before navigate/evaluate


@pytest.mark.asyncio
async def test_ig_like_start_has_no_force_flag(monkeypatch):
    calls = _mock_http(monkeypatch, ig_actor, _bridge("liked"))
    assert await ig_actor.act(_action(target_post_id="ABCDE"), None) == {"ok": True}
    starts = [json.loads(c.content) for c in calls if c.url.path == "/session/start"]
    assert starts == [{"platform": "instagram"}]


FB_URL = "https://www.facebook.com/groups/1/posts/2/"


def _fb_bridge(result, logged_out=False, page_state=None, start_status=200, start_fails=False):
    def h(req):
        if req.url.path == "/session/start":
            if start_fails:
                raise httpx.ConnectError("busy", request=req)
            return httpx.Response(start_status, json={})
        if req.url.path == "/session/evaluate":
            expr = json.loads(req.content)["expression"]
            if expr == fb_actor.PAGE_STATE_JS:
                state = page_state if page_state is not None else ("login_wall" if logged_out else "ok")
                return httpx.Response(200, json={"result": state})
            return httpx.Response(200, json={"result": result})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_fb_unsupported_and_non_permalink_targets():
    out = await fb_actor.act(_action(action="repost"), None)
    assert out == {"error": "fb: repost not auto-acted", "skip": True}
    # pre-fix candidates stored an href fragment; there is nothing to open
    for target in ("AZhprHrD7mJf", "4777853072443281", None):
        out = await fb_actor.act(_action(target_post_id=target), None)
        assert out == {"error": "target is not a post permalink"}


@pytest.mark.asyncio
async def test_fb_busy_and_logged_out(monkeypatch):
    monkeypatch.setattr(fb_actor.asyncio, "sleep", _nosleep)
    _mock_http(monkeypatch, fb_actor, _fb_bridge("liked", start_fails=True))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == {"error": "browser busy", "skip": True}
    _mock_http(monkeypatch, fb_actor, _fb_bridge("liked", start_status=409))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == {"error": "browser busy", "skip": True}
    _mock_http(monkeypatch, fb_actor, _fb_bridge("liked", logged_out=True))
    out = await fb_actor.act(_action(target_post_id=FB_URL), None)
    assert out == {"error": "facebook session logged out", "skip": True}


@pytest.mark.asyncio
async def test_fb_like_navigates_to_the_post_first(monkeypatch):
    monkeypatch.setattr(fb_actor.asyncio, "sleep", _nosleep)
    calls = _mock_http(monkeypatch, fb_actor, _fb_bridge("liked"))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == {"ok": True}
    paths = [c.url.path for c in calls]
    assert paths.index("/session/navigate") < paths.index("/session/evaluate")
    nav = next(c for c in calls if c.url.path == "/session/navigate")
    assert json.loads(nav.content) == {"url": FB_URL}
    assert all(c.headers["x-platform"] == "facebook" for c in calls)
    _mock_http(monkeypatch, fb_actor, _fb_bridge("no-btn"))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == {"error": "no-btn", "skip": True}


@pytest.mark.asyncio
async def test_fb_comment_paths(monkeypatch):
    monkeypatch.setattr(fb_actor.asyncio, "sleep", _nosleep)
    _mock_http(monkeypatch, fb_actor, _fb_bridge("commented"))
    assert await fb_actor.act(_action(action="comment", target_post_id=FB_URL), None) == {"error": "empty draft"}
    out = await fb_actor.act(_action(action="comment", target_post_id=FB_URL, comment_draft='{"broken":'), None)
    assert out == {"error": "malformed draft"}
    calls = _mock_http(monkeypatch, fb_actor, _fb_bridge("commented"))
    out = await fb_actor.act(_action(action="comment", comment_draft="great", target_post_id=FB_URL), None)
    assert out == {"ok": True}
    nav = next(c for c in calls if c.url.path == "/session/navigate")
    assert json.loads(nav.content) == {"url": FB_URL}
    _mock_http(monkeypatch, fb_actor, _fb_bridge("no-comment-box"))
    out = await fb_actor.act(_action(action="comment", comment_draft="x", target_post_id=FB_URL), None)
    assert out == {"error": "no-comment-box", "skip": True}
    _mock_http(monkeypatch, fb_actor, _fb_bridge(""))
    out = await fb_actor.act(_action(action="comment", comment_draft="x", target_post_id=FB_URL), None)
    assert out == {"error": "eval failed", "skip": False}


@pytest.mark.asyncio
async def test_fb_navigate_recovery(monkeypatch):
    monkeypatch.setattr(fb_actor.asyncio, "sleep", _nosleep)

    def bridge(nav_400s, force_status=200):
        seen = {"nav": 0}
        base = _fb_bridge("liked")

        def h(req):
            if req.url.path == "/session/navigate":
                seen["nav"] += 1
                if seen["nav"] <= nav_400s:
                    return httpx.Response(400, json={})
            if req.url.path == "/session/start" and json.loads(req.content).get("force"):
                return httpx.Response(force_status, json={})
            return base(req)

        return h

    # dead browser: 400 → forced restart → retry succeeds
    calls = _mock_http(monkeypatch, fb_actor, bridge(1))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == {"ok": True}
    assert [c.url.path for c in calls].count("/session/navigate") == 2
    # restart refused, or still 400 after the restart → treated as busy
    busy = {"error": "browser busy", "skip": True}
    _mock_http(monkeypatch, fb_actor, bridge(9, force_status=409))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == busy
    _mock_http(monkeypatch, fb_actor, bridge(9))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == busy


@pytest.mark.asyncio
async def test_fb_page_state_aborts_before_click(monkeypatch):
    monkeypatch.setattr(fb_actor.asyncio, "sleep", _nosleep)
    cases = {
        "unavailable": "post unavailable",
        "checkpoint": "checkpoint/security check",
        "rate_limited": "rate limited/blocked",
        "login_wall": "facebook session logged out",
    }
    for state, err in cases.items():
        calls = _mock_http(monkeypatch, fb_actor, _fb_bridge("liked", page_state=state))
        out = await fb_actor.act(_action(target_post_id=FB_URL), None)
        assert out == {"error": err, "skip": True}
        # abort happens before any click — only the page-state probe ran
        exprs = [json.loads(c.content)["expression"] for c in calls if c.url.path == "/session/evaluate"]
        assert exprs == [fb_actor.PAGE_STATE_JS]
    # already-liked is the desired end state, not a failure
    _mock_http(monkeypatch, fb_actor, _fb_bridge("already-liked"))
    assert await fb_actor.act(_action(target_post_id=FB_URL), None) == {"ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["repost", "duet_flag"])
async def test_tiktok_manual_actions_skip(kind):
    out = await tiktok_actor.act(_action(action=kind), None)
    assert out["skip"] is True
    assert "manual" in out["error"]


def _tt_sidecar(result, session=True, health_fails=False, eval_fails=False):
    """Mock the dedicated tiktok-browser-sidecar API (/health + /browse + /evaluate)."""

    def h(req):
        if req.url.path == "/health":
            if health_fails:
                raise httpx.ConnectError("down", request=req)
            return httpx.Response(200, json={"status": "ok", "has_session": session})
        if req.url.path == "/browse":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/evaluate":
            if eval_fails:
                return httpx.Response(200, json={"error": "boom"})
            return httpx.Response(200, json={"status": "ok", "result": result})
        return httpx.Response(200, json={})

    return h


@pytest.mark.asyncio
async def test_tiktok_busy_like_comment(monkeypatch):
    monkeypatch.setattr(tiktok_actor.asyncio, "sleep", _nosleep)
    _mock_http(monkeypatch, tiktok_actor, _tt_sidecar("liked", health_fails=True))
    assert await tiktok_actor.act(_action(), None) == {"error": "sidecar unreachable", "skip": True}
    _mock_http(monkeypatch, tiktok_actor, _tt_sidecar("liked", session=False))
    assert await tiktok_actor.act(_action(), None) == {"error": "no-session", "skip": True}

    tt_id = "/@someuser/video/42"
    calls = _mock_http(monkeypatch, tiktok_actor, _tt_sidecar("liked"))
    assert await tiktok_actor.act(_action(target_post_id=tt_id), None) == {"ok": True}
    browse = [c for c in calls if c.url.path == "/browse"]
    assert browse and json.loads(browse[0].content) == {"url": "https://www.tiktok.com/@someuser/video/42"}
    # canonical permalink form (what the ingest stores now) works too
    assert await tiktok_actor.act(_action(target_post_id="https://www.tiktok.com/@someuser/video/42"), None) == {"ok": True}
    # bare ids, non-video links and foreign URLs have no author to like as
    assert await tiktok_actor.act(_action(target_post_id="42"), None) == {"error": "legacy-id-no-author", "skip": True}
    assert await tiktok_actor.act(_action(target_post_id="https://www.tiktok.com/tag/ai"), None) == {"error": "legacy-id-no-author", "skip": True}
    assert await tiktok_actor.act(_action(target_post_id="https://evil.example/@u/video/42"), None) == {"error": "legacy-id-no-author", "skip": True}
    _mock_http(monkeypatch, tiktok_actor, _tt_sidecar("no-btn"))
    assert await tiktok_actor.act(_action(target_post_id=tt_id), None) == {"error": "no-btn", "skip": True}

    def browse_fails(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"has_session": True})
        if req.url.path == "/browse":
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(200, json={})

    _mock_http(monkeypatch, tiktok_actor, browse_fails)
    assert await tiktok_actor.act(_action(target_post_id=tt_id), None) == {"error": "browse failed", "skip": True}

    _mock_http(monkeypatch, tiktok_actor, _tt_sidecar("commented"))
    assert await tiktok_actor.act(_action(action="comment", target_post_id=tt_id), None) == {"error": "empty draft"}
    assert await tiktok_actor.act(_action(action="comment", comment_draft="fire", target_post_id=tt_id), None) == {"ok": True}
    _mock_http(monkeypatch, tiktok_actor, _tt_sidecar("no-comment-box"))
    out = await tiktok_actor.act(_action(action="comment", comment_draft="fire", target_post_id=tt_id), None)
    assert out == {"error": "no-comment-box", "skip": True}
    _mock_http(monkeypatch, tiktok_actor, _tt_sidecar(None, eval_fails=True))
    out = await tiktok_actor.act(_action(action="comment", comment_draft="fire", target_post_id=tt_id), None)
    assert out == {"error": "boom", "skip": False}
    out = await tiktok_actor.act(_action(action="save"), None)
    assert out == {"error": "tt: save unsupported", "skip": True}


@pytest.mark.asyncio
async def test_ig_repost_shared_to_story(monkeypatch):
    import asyncio as _aio

    _mock_http(monkeypatch, ig_actor, _bridge("shared-to-story"))
    monkeypatch.setattr(_aio, "sleep", _nosleep)
    out = await ig_actor.act(_action(action="repost", target_post_id="XYZ9"), None)
    assert out == {"ok": True, "resp": {"via": "share-to-story"}}


@pytest.mark.asyncio
async def test_ig_repost_failure_and_empty(monkeypatch):
    import asyncio as _aio

    _mock_http(monkeypatch, ig_actor, _bridge("no-share-btn"))
    monkeypatch.setattr(_aio, "sleep", _nosleep)
    assert await ig_actor.act(_action(action="repost"), None) == {"error": "no-share-btn", "skip": True}
    _mock_http(monkeypatch, ig_actor, _bridge(""))
    assert await ig_actor.act(_action(action="repost"), None) == {"error": "share sheet failed", "skip": True}


# ── IG official likes API lane ─────────────────────────────────────────


class _FakeIGClient:
    """InstagramAPIClient stand-in for the actor's API-first lane."""

    def __init__(self, like_error=None, discovery=None):
        self.like_error = like_error
        self.discovery = discovery or {}
        self.liked: list[str] = []
        self.discovery_calls: list[str] = []

    async def like(self, *, media_id=None, comment_id=None):
        if self.like_error:
            raise self.like_error
        self.liked.append(media_id or "")
        return {"success": True}

    async def business_discovery(self, username):
        self.discovery_calls.append(username)
        return self.discovery


def _patch_lane(monkeypatch, client):
    async def _lane(db):
        return (SimpleNamespace(scopes=["instagram_manage_engagement"]), client) if client else (None, None)

    monkeypatch.setattr(ig_actor, "_fb_lane_client", _lane)


@pytest.mark.asyncio
async def test_ig_api_like_numeric_target(monkeypatch):
    """Numeric Graph media ids like through the API — zero browser calls."""
    client = _FakeIGClient()
    _patch_lane(monkeypatch, client)
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge("liked"))

    out = await ig_actor.act(_action(target_post_id="17895695668004550"), None)

    assert out == {"ok": True, "resp": {"via": "graph-likes-api", "media_id": "17895695668004550"}}
    assert client.liked == ["17895695668004550"]
    assert not calls  # browser never touched


@pytest.mark.asyncio
async def test_ig_api_like_resolves_shortcode_via_discovery(monkeypatch):
    """Browser-ingested shortcodes resolve through business_discovery permalinks."""
    client = _FakeIGClient(
        discovery={
            "business_discovery": {
                "media": {
                    "data": [
                        {"id": "17895695668004550", "permalink": "https://www.instagram.com/p/Cx8ab_-12/"},
                        {"id": "17895695668000000", "permalink": "https://www.instagram.com/p/OTHERPOST/"},
                    ]
                }
            }
        }
    )
    _patch_lane(monkeypatch, client)
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge("liked"))

    action = _action(target_post_id="Cx8ab_-12", target_author="nicheacct", meta_data={})
    out = await ig_actor.act(action, None)

    assert out["ok"] is True
    assert client.liked == ["17895695668004550"]
    assert client.discovery_calls == ["nicheacct"]
    assert action.meta_data["graph_media_id"] == "17895695668004550"
    assert not calls


@pytest.mark.asyncio
async def test_ig_api_permission_error_falls_back_to_browser(monkeypatch):
    """Pre-reconnect tokens lack instagram_manage_engagement — legacy lane still acts."""
    from app.services.instagram_api import InstagramAPIError

    err = InstagramAPIError(403, '{"error":{"message":"Requires instagram_manage_engagement permission"}}', "url")
    client = _FakeIGClient(like_error=err)
    _patch_lane(monkeypatch, client)
    import asyncio as _aio

    monkeypatch.setattr(_aio, "sleep", _nosleep)
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge("liked"))

    out = await ig_actor.act(_action(target_post_id="17895695668004550"), None)

    assert out == {"ok": True}
    assert calls  # browser fallback ran


@pytest.mark.asyncio
async def test_ig_api_permanent_failure_no_browser(monkeypatch):
    """Private/deleted media (400 without permission markers) never reaches the browser."""
    from app.services.instagram_api import InstagramAPIError

    err = InstagramAPIError(400, '{"error":{"message":"Media not found"}}', "url")
    client = _FakeIGClient(like_error=err)
    _patch_lane(monkeypatch, client)
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge("liked"))

    out = await ig_actor.act(_action(target_post_id="17895695668004550"), None)

    assert out == {"error": "api like impossible (400)"}
    assert not calls


@pytest.mark.asyncio
async def test_ig_no_fb_lane_uses_browser(monkeypatch):
    """No Facebook-Login account at all → legacy browser lane unchanged."""
    _patch_lane(monkeypatch, None)
    import asyncio as _aio

    monkeypatch.setattr(_aio, "sleep", _nosleep)
    calls = _mock_http(monkeypatch, ig_actor, _ig_bridge("liked"))

    assert await ig_actor.act(_action(target_post_id="ABCDE"), None) == {"ok": True}
    assert calls


@pytest.mark.asyncio
async def test_ig_is_permission_error_markers():
    from app.services.instagram_api import InstagramAPIError

    assert ig_actor._is_permission_error(InstagramAPIError(403, "requires instagram_manage_engagement", "u"))
    assert ig_actor._is_permission_error(InstagramAPIError(400, "(#200) permissions error", "u"))
    assert not ig_actor._is_permission_error(InstagramAPIError(400, "media not found", "u"))
    assert not ig_actor._is_permission_error(InstagramAPIError(500, "permission", "u"))


@pytest.mark.asyncio
async def test_ig_fb_lane_client_filters_and_prefers_engagement_scope(monkeypatch):
    """Real DB-resolution helper keeps only Facebook-login rows with tokens."""

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return SimpleNamespace(all=lambda: self._rows)

    class _DBRows:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, _stmt):
            return _Rows(self._rows)

    rows = [
        SimpleNamespace(
            meta_data={"login_type": "business_login"},
            access_token_enc="enc-business",
            account_id="business",
            scopes=["instagram_manage_engagement"],
        ),
        SimpleNamespace(
            meta_data={"login_type": "facebook"},
            access_token_enc="enc-plain",
            account_id="plain",
            scopes=[],
        ),
        SimpleNamespace(
            meta_data={"login_type": "facebook"},
            access_token_enc="enc-engagement",
            account_id="engagement",
            scopes=["instagram_manage_engagement"],
        ),
    ]
    import app.core.security as sec
    import app.services.instagram_api as ig_api

    monkeypatch.setattr(sec, "decrypt_token", lambda value: "decrypted-" + value)
    captured = {}

    class _Client:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr(ig_api, "InstagramAPIClient", _Client)

    acct, client = await ig_actor._fb_lane_client(_DBRows(rows))

    assert acct.account_id == "engagement"
    assert isinstance(client, _Client)
    assert captured == {
        "access_token": "decrypted-enc-engagement",
        "ig_user_id": "engagement",
        "use_business_login_api": False,
    }

    business_only = [rows[0], SimpleNamespace(meta_data={"login_type": "facebook"}, access_token_enc="", account_id="empty", scopes=[])]
    assert await ig_actor._fb_lane_client(_DBRows(business_only)) == (None, None)


@pytest.mark.asyncio
async def test_ig_resolve_graph_media_id_edges():
    client = _FakeIGClient(discovery={"business_discovery": {"media": {"data": [{"id": "999", "permalink": "https://www.instagram.com/p/NOMATCH/"}]}}})

    cached = _action(target_post_id="ABCDE", target_author="author", meta_data={"graph_media_id": "12345"})
    assert await ig_actor._resolve_graph_media_id(client, cached) == "12345"
    assert client.discovery_calls == []

    assert await ig_actor._resolve_graph_media_id(client, _action(target_post_id="", target_author="author", meta_data={})) is None
    assert await ig_actor._resolve_graph_media_id(client, _action(target_post_id="ABCDE", target_author="", meta_data={})) is None

    no_match = _action(target_post_id="ABCDE", target_author="author", meta_data={})
    assert await ig_actor._resolve_graph_media_id(client, no_match) is None
    assert client.discovery_calls == ["author"]


@pytest.mark.asyncio
async def test_ig_resolve_graph_media_id_discovery_failure():
    class _FailingClient:
        async def business_discovery(self, _username):
            raise RuntimeError("discovery down")

    action = _action(target_post_id="ABCDE", target_author="author", meta_data={})
    assert await ig_actor._resolve_graph_media_id(_FailingClient(), action) is None


@pytest.mark.asyncio
async def test_ig_try_api_like_unresolved_media_returns_none(monkeypatch):
    client = _FakeIGClient(discovery={"business_discovery": {"media": {"data": []}}})
    _patch_lane(monkeypatch, client)

    out = await ig_actor._try_api_like(_action(target_post_id="ABCDE", target_author="author", meta_data={}), None)

    assert out is None
    assert client.discovery_calls == ["author"]


@pytest.mark.asyncio
async def test_ig_try_api_like_transient_and_unexpected_errors(monkeypatch):
    from app.services.instagram_api import InstagramAPIError

    transient = _FakeIGClient(like_error=InstagramAPIError(500, "temporary upstream", "url"))
    _patch_lane(monkeypatch, transient)
    assert await ig_actor._try_api_like(_action(target_post_id="17895695668004550"), None) == {
        "error": "api like failed (500)",
        "skip": True,
    }

    unexpected = _FakeIGClient(like_error=RuntimeError("boom"))
    _patch_lane(monkeypatch, unexpected)
    assert await ig_actor._try_api_like(_action(target_post_id="17895695668004550"), None) == {
        "error": "api like error: RuntimeError",
        "skip": True,
    }


@pytest.mark.asyncio
async def test_fb_api_comment_reply_success_and_refusal(monkeypatch):
    acct = SimpleNamespace(access_token_enc="enc", account_id="777")
    captured = {}

    class _Client:
        fail = False

        def __init__(self, access_token, page_id):
            captured["init"] = (access_token, page_id)

        async def reply_to_comment(self, comment_id, message):
            captured["reply"] = (comment_id, message)
            if self.fail:
                raise RuntimeError("capability refused")
            return {"id": "reply-1"}

    monkeypatch.setattr("app.core.security.decrypt_token", lambda value: "dec-" + value)
    monkeypatch.setattr("app.services.facebook_api.FacebookAPIClient", _Client)
    action = _action(
        action="comment",
        comment_draft="thanks",
        meta_data={"reply_to_comment": "123", "social_account_id": "12345678-1234-5678-1234-567812345678"},
    )

    out = await fb_actor.act(action, _DB(acct))

    assert out == {"ok": True, "resp": {"via": "graph-reply", "reply_id": "reply-1"}}
    assert captured["init"] == ("dec-enc", "777")
    assert captured["reply"] == ("123", "thanks")

    _Client.fail = True
    out = await fb_actor.act(action, _DB(acct))
    assert out["skip"] is True
    assert out["error"].startswith("api_refused: capability refused")


@pytest.mark.asyncio
async def test_fb_api_comment_reply_missing_and_no_page_account():
    assert await fb_actor._api_comment_reply(_action(meta_data={}), _DB(None)) == {
        "error": "fb comment reply missing reply_to_comment",
        "skip": True,
    }
    action = _action(action="comment", meta_data={"reply_to_comment": "123", "social_account_id": "not-a-uuid"})
    assert await fb_actor._api_comment_reply(action, _DB(None)) == {"error": "no-fb-page-account", "skip": True}


@pytest.mark.asyncio
async def test_ig_api_comment_reply_success_business_login_and_refusal(monkeypatch):
    acct = _acct(meta={"login_type": "business_login"}, account_id="ig-business")
    captured = {}

    class _Client:
        fail = False

        def __init__(self, **kw):
            captured["init"] = kw

        async def reply_to_comment(self, comment_id, message):
            captured["reply"] = (comment_id, message)
            if self.fail:
                raise RuntimeError("comments disabled")
            return {"id": "reply-ig"}

    monkeypatch.setattr("app.core.security.decrypt_token", lambda value: "dec-" + value)
    monkeypatch.setattr("app.services.instagram_api.InstagramAPIClient", _Client)
    action = _action(
        action="comment",
        comment_draft="answer",
        meta_data={"reply_to_comment": "456", "social_account_id": "12345678-1234-5678-1234-567812345678"},
    )

    out = await ig_actor.act(action, _DB(acct))

    assert out == {"ok": True, "resp": {"via": "graph-reply", "reply_id": "reply-ig"}}
    assert captured["init"] == {"access_token": "dec-enc", "ig_user_id": "ig-business", "use_business_login_api": True}
    assert captured["reply"] == ("456", "answer")

    _Client.fail = True
    out = await ig_actor.act(action, _DB(acct))
    assert out["skip"] is True
    assert out["error"].startswith("api_refused: comments disabled")


@pytest.mark.asyncio
async def test_ig_api_comment_reply_missing_gate_and_no_lane(monkeypatch):
    assert await ig_actor._api_comment_reply(_action(meta_data={}), _DB(None)) == {
        "error": "ig comment reply missing reply_to_comment",
        "skip": True,
    }
    assert await ig_actor.act(_action(action="comment", meta_data={}), _DB(None)) == {
        "error": "ig: comment not auto-acted",
        "skip": True,
    }
    assert await ig_actor.act(_action(action="share"), _DB(None)) == {"error": "ig: share not auto-acted", "skip": True}

    async def no_lane(db):
        return None, None

    monkeypatch.setattr(ig_actor, "_fb_lane_client", no_lane)
    action = _action(action="comment", meta_data={"reply_to_comment": "456", "social_account_id": "not-a-uuid"})
    assert await ig_actor._api_comment_reply(action, _DB(None)) == {"error": "no-ig-api-lane", "skip": True}
