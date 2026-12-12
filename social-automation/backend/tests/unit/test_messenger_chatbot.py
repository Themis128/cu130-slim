"""Unit tests for app/services/messenger_chatbot.py — Messenger/IG bot brain.

Covers track_bot_reply telemetry, Redis state (cooldown/pause/disclosure/
IG app-level rate limit), frustration detection, pricing guardrail,
Greek detection + steering-question appender, brand-voice block fetch/
cache, and the DMR→CF→static reply chain.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, Mock

import pytest

import app.services.messenger_chatbot as M


class _Redis:
    def __init__(self):
        self.kv = {}
        self.ttls = {}

    async def ttl(self, k):
        return self.ttls.get(k, -2)

    async def setex(self, k, t, v):
        self.kv[k] = v
        self.ttls[k] = t

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return False
        self.kv[k] = v
        if ex is not None:
            self.ttls[k] = ex
        return True

    async def get(self, k):
        return self.kv.get(k)

    async def exists(self, k):
        return 1 if k in self.kv else 0

    async def delete(self, k):
        self.kv.pop(k, None)
        self.ttls.pop(k, None)


@pytest.fixture
def redis(monkeypatch):
    r = _Redis()
    monkeypatch.setattr(M, "_get_redis", AsyncMock(return_value=r))
    return r


# ── pure helpers ──────────────────────────────────────────────────────


def test_is_valid_uuid():
    assert M._is_valid_uuid(str(uuid.uuid4())) is True
    assert M._is_valid_uuid("not-a-uuid") is False


def test_is_frustrated_message():
    assert M.is_frustrated_message("stop messaging me") is True
    assert M.is_frustrated_message("σταμάτα με ενοχλείς") is True
    assert M.is_frustrated_message("talk to a human please") is True
    assert M.is_frustrated_message("thanks, this is great") is False
    assert M.is_frustrated_message("") is False
    assert M.is_frustrated_message(None) is False


def test_pricing_and_greek_detectors():
    assert M._is_pricing_question("how much does it cost?") is True
    assert M._is_pricing_question("πόσο κοστίζει;") is True
    assert M._is_pricing_question("what services do you offer") is False
    assert M._is_greek_message("γεια σου") is True
    assert M._is_greek_message("hello") is False


def test_ensure_steering_question():
    assert M._ensure_steering_question("what?", False) == "what?"
    out = M._ensure_steering_question("we can help.", False)
    assert out.endswith("?") and out.startswith("we can help.")
    out_gr = M._ensure_steering_question("μπορούμε να βοηθήσουμε.", True)
    assert out_gr != "μπορούμε να βοηθήσουμε."
    assert M._ensure_steering_question("", False) == ""


# ── track_bot_reply ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_track_bot_reply(monkeypatch):
    import app.services.usage_tracker as U

    track = AsyncMock()
    monkeypatch.setattr(U, "track_inference", track)
    tid = uuid.uuid4()
    await M.track_bot_reply("not-uuid", "t1", provider="dmr", model="m", user_message="hi", reply_text="yo", latency_ms=10, intent="greeting", team_id=tid)
    kw = track.await_args.kwargs
    assert kw["endpoint"] == "bot_reply"
    assert kw["meta_data"]["guardrail"] == ""

    # no team_id → analytics event path skipped, no error
    await M.track_bot_reply("a", "t", provider="cf", model="m", user_message="u", reply_text="r")
    # tracker failure is swallowed
    track.side_effect = RuntimeError("boom")
    await M.track_bot_reply("a", "t", provider="cf", model="m", user_message="u", reply_text="r", team_id=tid)


# ── Redis state helpers ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_messenger_redis_helpers(redis):
    assert await M.check_cooldown("a", "t") is True
    await M.set_cooldown("a", "t", 60)
    assert await M.check_cooldown("a", "t") is False

    assert await M.is_thread_paused("a", "t") is False
    await M.pause_thread("a", "t")
    assert await M.is_thread_paused("a", "t") is True
    await M.resume_thread("a", "t")
    assert await M.is_thread_paused("a", "t") is False

    assert await M.has_disclosed("a", "t") is False
    await M.mark_disclosed("a", "t")
    assert await M.has_disclosed("a", "t") is True

    assert await M.get_thread_config("a", "t") == {}
    await M.set_thread_config("a", "t", {"x": 1})
    assert await M.get_thread_config("a", "t") == {"x": 1}


@pytest.mark.asyncio
async def test_ig_app_rate_limit(redis):
    assert await M.is_instagram_app_rate_limited() is False
    await M.set_instagram_app_rate_limited(60)
    assert await M.is_instagram_app_rate_limited() is True


@pytest.mark.asyncio
async def test_ig_dm_access_disabled_classifier_and_breaker(redis):
    err = RuntimeError("OAuthException: (#200) The account owner has disabled access to Instagram Direct Messaging Outside of Instagram App")
    assert M.is_instagram_dm_access_disabled_error(err) is True
    assert M.is_instagram_dm_access_disabled_error(RuntimeError("The account owner has disabled access to Instagram direct messages")) is True
    assert M.is_instagram_dm_access_disabled_error(RuntimeError("permission denied")) is False

    assert await M.is_instagram_dm_access_disabled("acct-a") is False
    assert await M.set_instagram_dm_access_disabled("acct-a", 60) is True
    assert await M.set_instagram_dm_access_disabled("acct-a", 60) is False  # atomic opener token
    assert await M.is_instagram_dm_access_disabled("acct-a") is True
    assert await M.is_instagram_dm_access_disabled("acct-b") is False  # per-account, not fleet-wide


@pytest.mark.asyncio
async def test_record_ig_dm_access_disabled_alerts_owner_action_once(redis, monkeypatch):
    import app.services.slack_notifications as SN

    alert = AsyncMock()
    monkeypatch.setattr(SN, "send_telegram_alert", alert)
    err = RuntimeError("The account owner has disabled access to Instagram Direct Messaging Outside of Instagram App")

    assert await M.record_instagram_dm_access_disabled("acct-a", err, account_label="@cloudless.gr") is True
    assert await M.record_instagram_dm_access_disabled("acct-a", err, account_label="@cloudless.gr") is True
    assert alert.await_count == 1
    text = alert.await_args.args[1]
    assert "@cloudless.gr" in text
    assert "Settings and privacy" in text
    assert "Connected tools" in text
    assert "Allow access to messages" in text
    assert await M.record_instagram_dm_access_disabled("acct-a", RuntimeError("other")) is False


@pytest.mark.asyncio
async def test_redis_down_defaults(monkeypatch):
    monkeypatch.setattr(M, "_get_redis", AsyncMock(side_effect=RuntimeError("down")))
    assert await M.check_cooldown("a", "t") is True
    assert await M.is_thread_paused("a", "t") is False
    assert await M.is_instagram_app_rate_limited() is False
    assert await M.is_instagram_dm_access_disabled("a") is False
    assert await M.has_disclosed("a", "t") is False
    await M.set_cooldown("a", "t")
    await M.mark_disclosed("a", "t")
    await M.set_instagram_app_rate_limited(10)
    await M.set_instagram_dm_access_disabled("a", 10)
    assert await M.get_thread_config("a", "t") == {}


# ── brand voice block ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_brand_voice_block(monkeypatch):
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0

    class _Client:
        def __init__(self):
            self.posts = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {"access_token": "tok"}
            return r

        async def get(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {
                "banned_phrases": ["cheap af"],
                "preferred_phrases": ["clear skies"],
                "voice_signature": {"pricing_currency": "EUR", "language": "el+en", "disclosure": True},
            }
            return r

    monkeypatch.setenv("SOCIAL_ADMIN_EMAIL", "a@x.io")
    monkeypatch.setenv("SOCIAL_ADMIN_PASSWORD", "p")
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    block = await M._get_brand_voice_block()
    assert "BRAND VOICE RULES" in block
    assert "clear skies" in block and "cheap af" in block
    assert "euros" in block and "match the user" in block.lower()
    assert "Always say you are a bot" in block
    # cached — second call returns without HTTP
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: (_ for _ in ()).throw(AssertionError("refetch")))
    assert await M._get_brand_voice_block() == block
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0


@pytest.mark.asyncio
async def test_brand_voice_block_failures(monkeypatch):
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            raise RuntimeError("auth down")

    monkeypatch.delenv("SOCIAL_ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SOCIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    # auth raises inside try → whole thing degrades to ""
    assert await M._get_brand_voice_block() == ""


# ── detect_intent / memory / RAG (same seam patterns as whatsapp) ────


@pytest.mark.asyncio
async def test_detect_intent_keyword_path(monkeypatch):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(side_effect=RuntimeError("x")))
    assert await M.detect_intent("what is the price", "", "", "u") == "business"
    assert await M.detect_intent("καλησπέρα", "", "", "u") == "greeting"


@pytest.mark.asyncio
async def test_memory_and_brand_degrade(monkeypatch):
    import app.services.chroma_client as C

    monkeypatch.setattr(C, "_get_embedding", AsyncMock(return_value=None))
    monkeypatch.setattr(C, "_get_collection_id", AsyncMock(return_value=None))
    monkeypatch.setattr(C, "_collection_base_url", lambda: "http://c")
    posts = []

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            posts.append(url)
            r = Mock()
            r.status_code = 200
            r.json = lambda: {}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    await M.store_message_memory("t", "a", "th", "them", "hi")
    assert await M.get_conversation_memory("a", "th") == []
    assert await M.index_brand_knowledge("t", {"name": "x"}) == 0
    assert await M.retrieve_brand_context("q") == ""


# ── generate_contextual_reply chain ──────────────────────────────────


def _kw(**kw):
    base = dict(
        config={"enabled": True, "fallback_text": "back soon"},
        user_message="hello",
        account_name="Cloudless",
        account_id="a1",
        thread_id="t1",
        cf_token="",
        cf_account="",
        dmr_url="http://dmr",
    )
    base.update(kw)
    return base


@pytest.mark.asyncio
async def test_reply_pricing_guardrail(monkeypatch, redis):
    track = AsyncMock()
    monkeypatch.setattr(M, "track_bot_reply", track)
    out = await M.generate_contextual_reply(**_kw(user_message="πόσο κοστίζει;"))
    assert out.startswith(M._PRICING_RESPONSES["greek"])
    assert await M.has_disclosed("a1", "t1")
    assert track.await_args.kwargs["guardrail_triggered"] == "pricing"


@pytest.mark.asyncio
async def test_reply_dmr_chain(monkeypatch, redis):
    import app.services.dmr as D

    dmr = AsyncMock(return_value={"text": "Here is the info."})
    monkeypatch.setattr(D, "call_dmr_chat", dmr)
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    monkeypatch.setattr(M, "get_conversation_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(M, "_get_brand_voice_block", AsyncMock(return_value="VOICE"))
    out = await M.generate_contextual_reply(**_kw(intent="business", brand_context="- brand"))
    # DMR text gets disclosure prefix + steering question appended
    assert out.startswith("🤖 Auto-reply: Here is the info.")
    assert out.rstrip().endswith("?")
    assert dmr.await_args.kwargs["system"].find("VOICE") >= 0


@pytest.mark.asyncio
async def test_reply_cf_then_static(monkeypatch, redis):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(side_effect=RuntimeError("dead")))
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    monkeypatch.setattr(M, "get_conversation_memory", AsyncMock(return_value=[{"sender": "them", "text": "earlier"}]))
    monkeypatch.setattr(M, "_get_brand_voice_block", AsyncMock(return_value=""))

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {"result": {"response": "cf says hi"}}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    out = await M.generate_contextual_reply(**_kw(cf_token="t", cf_account="a"))
    assert out.startswith("🤖 Auto-reply: cf says hi")

    # all providers dead → static fallback (no disclosure 2nd time)
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client.__new__(_Client))
    await M.mark_disclosed("a1", "t1")
    out2 = await M.generate_contextual_reply(**_kw(cf_token="", cf_account=""))
    assert out2 == "back soon"


# ── _get_redis / Redis-state exception branches ──────────────────────


@pytest.mark.asyncio
async def test_get_redis_url_fallback(monkeypatch):
    import redis.asyncio as aioredis

    urls = []
    monkeypatch.setattr(aioredis, "from_url", lambda u: urls.append(u) or "client")
    monkeypatch.setattr(
        M,
        "settings",
        Mock(MESSENGER_REDIS_URL="redis://dedicated:6379/5", REDIS_URL="redis://main:6379/0"),
    )
    assert await M._get_redis() == "client"
    assert urls == ["redis://dedicated:6379/5"]

    monkeypatch.setattr(M, "settings", Mock(MESSENGER_REDIS_URL=None, REDIS_URL="redis://main:6379/0"))
    await M._get_redis()
    assert urls[-1] == "redis://main:6379/0"


@pytest.mark.asyncio
async def test_pause_resume_config_paths(monkeypatch, redis):
    await M.pause_thread("a", "t", reason="spam")
    assert M._PAUSED_KEY.format(account_id="a", thread_id="t") in redis.kv
    await M.resume_thread("a", "t")
    assert M._PAUSED_KEY.format(account_id="a", thread_id="t") not in redis.kv
    await M.set_thread_config("a", "t", {"system_prompt": "x"})
    assert json.loads(redis.kv[M._CONFIG_KEY.format(account_id="a", thread_id="t")]) == {"system_prompt": "x"}

    monkeypatch.setattr(M, "_get_redis", AsyncMock(side_effect=RuntimeError("down")))
    await M.pause_thread("a", "t")
    await M.resume_thread("a", "t")
    await M.set_thread_config("a", "t", {"x": 1})


# ── ChromaDB memory + brand RAG ──────────────────────────────────────


class _ChromaClient:
    """Fake httpx.AsyncClient capturing posts; response shape configurable."""

    def __init__(self, status=200, payload=None, raise_on_post=None):
        self.status = status
        self.payload = payload or {}
        self.raise_on_post = raise_on_post
        self.calls = 0
        self.posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kw):
        self.calls += 1
        self.posts.append((url, kw))
        if self.raise_on_post is not None and self.calls > self.raise_on_post:
            raise RuntimeError("chroma down")
        r = Mock()
        r.status_code = self.status
        r.json = lambda: self.payload
        return r


def _patch_chroma(monkeypatch, client, *, embedding=None, col_id="col1"):
    import app.services.chroma_client as C

    monkeypatch.setattr(C, "_get_embedding", AsyncMock(return_value=embedding if embedding is not None else [0.1]))
    monkeypatch.setattr(C, "_get_collection_id", AsyncMock(return_value=col_id))
    monkeypatch.setattr(C, "_collection_base_url", lambda: "http://c")
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: client)


@pytest.mark.asyncio
async def test_store_and_get_memory_chroma(monkeypatch):
    client = _ChromaClient(payload={"documents": ["hi", "yo"], "metadatas": [{"sender": "me"}, {}]})
    _patch_chroma(monkeypatch, client)

    await M.store_message_memory("t1", "a1", "th1", "them", "hello there")
    assert client.posts[0][0] == "http://c/col1/add"
    assert client.posts[0][1]["json"]["documents"] == ["hello there"]

    msgs = await M.get_conversation_memory("a1", "th1")
    assert msgs == [{"sender": "me", "text": "hi"}, {"sender": "them", "text": "yo"}]


@pytest.mark.asyncio
async def test_memory_chroma_edge_paths(monkeypatch):
    import app.services.chroma_client as C

    # empty embedding → store returns before HTTP
    client = _ChromaClient()
    _patch_chroma(monkeypatch, client, embedding=[])
    await M.store_message_memory("t", "a", "th", "them", "x")
    assert client.calls == 0

    # no collection → store/memory no-op
    _patch_chroma(monkeypatch, client, col_id=None)
    await M.store_message_memory("t", "a", "th", "them", "x")
    assert await M.get_conversation_memory("a", "th") == []

    # non-200 / exception → []
    _patch_chroma(monkeypatch, _ChromaClient(status=500))
    assert await M.get_conversation_memory("a", "th") == []
    _patch_chroma(monkeypatch, _ChromaClient(raise_on_post=0))
    assert await M.get_conversation_memory("a", "th") == []
    await M.store_message_memory("t", "a", "th", "them", "x")  # exception swallowed

    monkeypatch.setattr(C, "_get_collection_id", AsyncMock(side_effect=RuntimeError("boom")))
    await M.store_message_memory("t", "a", "th", "them", "x")
    assert await M.get_conversation_memory("a", "th") == []


@pytest.mark.asyncio
async def test_index_brand_knowledge_fields(monkeypatch):
    client = _ChromaClient()
    _patch_chroma(monkeypatch, client)
    brand = {
        "name": "Cloudless",
        "tagline": "Ship it",
        "positioning_statement": "We help startups",
        "mission": "Automate everything",
        "industry": "SaaS",
        "values": ["speed", "honesty"],
        "target_audience": {"size": "SMB", "profile": "founders"},
        "competitor_names": ["Acme", "Globex"],
    }
    assert await M.index_brand_knowledge("team1", brand) == 8
    docs = [p[1]["json"]["documents"][0] for p in client.posts]
    assert any("Target audience: SMB founders" in d for d in docs)
    assert any("Competitors: Acme, Globex" in d for d in docs)


@pytest.mark.asyncio
async def test_index_brand_knowledge_edges(monkeypatch):
    import app.services.chroma_client as C

    # empty embedding → doc skipped
    client = _ChromaClient()
    _patch_chroma(monkeypatch, client, embedding=[])
    assert await M.index_brand_knowledge("t", {"name": "x"}) == 0
    assert client.calls == 0

    # add raises mid-loop → partial count returned
    client = _ChromaClient(raise_on_post=1)
    _patch_chroma(monkeypatch, client)
    assert await M.index_brand_knowledge("t", {"name": "x", "tagline": "y"}) == 1

    monkeypatch.setattr(C, "_get_collection_id", AsyncMock(return_value=None))
    assert await M.index_brand_knowledge("t", {"name": "x"}) == 0


@pytest.mark.asyncio
async def test_retrieve_brand_context_paths(monkeypatch):
    client = _ChromaClient(payload={"documents": [["d1", "d2"]]})
    _patch_chroma(monkeypatch, client)
    assert await M.retrieve_brand_context("services") == "- d1\n- d2"

    _patch_chroma(monkeypatch, _ChromaClient(status=404))
    assert await M.retrieve_brand_context("q") == ""
    _patch_chroma(monkeypatch, _ChromaClient(raise_on_post=0))
    assert await M.retrieve_brand_context("q") == ""
    _patch_chroma(monkeypatch, _ChromaClient(), col_id=None)
    assert await M.retrieve_brand_context("q") == ""


# ── detect_intent: DMR/CF chain + remaining keyword fallbacks ────────


@pytest.mark.asyncio
async def test_detect_intent_dmr_and_cf(monkeypatch):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(return_value={"text": "  Business. "}))
    assert await M.detect_intent("hi", "tok", "acc", "u") == "business"

    # DMR returns unparseable text → CF Workers AI
    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(return_value={"text": "dunno"}))

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {"result": {"response": "spam"}}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    assert await M.detect_intent("hi", "tok", "acc", "u") == "spam"

    # CF non-200 → keyword fallback
    class _Bad(_Client):
        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 500
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Bad())
    assert await M.detect_intent("what time is it?", "tok", "acc", "u") == "question"

    # CF raises → keyword fallback
    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(side_effect=RuntimeError("x")))

    class _Down(_Client):
        async def post(self, url, **kw):
            raise RuntimeError("cf down")

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Down())
    assert await M.detect_intent("win a free prize, click here", "tok", "acc", "u") == "spam"
    assert await M.detect_intent("tell me about your day", "tok", "acc", "u") == "personal"


# ── brand voice non-200 → "" ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_brand_voice_block_non200(monkeypatch):
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            r = Mock()
            r.status_code = 404
            return r

    monkeypatch.delenv("SOCIAL_ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SOCIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    assert await M._get_brand_voice_block() == ""


# ── generate_contextual_reply: Greek prompt, CF failure, disclosure ──


@pytest.mark.asyncio
async def test_reply_greek_prompt_and_cf_failure(monkeypatch, redis):
    import app.services.dmr as D

    dmr = AsyncMock(return_value={"text": "Γεια σας!"})
    monkeypatch.setattr(D, "call_dmr_chat", dmr)
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    monkeypatch.setattr(M, "get_conversation_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(M, "_get_brand_voice_block", AsyncMock(return_value=""))
    out = await M.generate_contextual_reply(**_kw(user_message="τι κάνεις;"))
    assert "Γεια σας!" in out
    system = dmr.await_args.kwargs["system"]
    assert "ΟΔΗΓΙΕΣ ΓΙΑ ΕΛΛΗΝΙΚΑ" in system

    # DMR dead + CF raises → tracked failure + disclosed static fallback
    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(side_effect=RuntimeError("dead")))
    track = AsyncMock()
    monkeypatch.setattr(M, "track_bot_reply", track)

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            raise RuntimeError("cf down")

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    out = await M.generate_contextual_reply(**_kw(cf_token="t", cf_account="a", thread_id="t2"))
    assert out == "🤖 Auto-reply: back soon"
    assert await M.has_disclosed("a1", "t2")
    cf_fail = [c for c in track.await_args_list if c.kwargs.get("provider") == "cloudflare"]
    assert cf_fail and cf_fail[0].kwargs["success"] is False


# ── residual branch arcs ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_index_brand_knowledge_no_name(monkeypatch):
    client = _ChromaClient()
    _patch_chroma(monkeypatch, client)
    # no "name" key → first optional-doc arc skipped; tagline still indexed
    assert await M.index_brand_knowledge("t", {"tagline": "only tagline"}) == 1


@pytest.mark.asyncio
async def test_retrieve_brand_context_empty_docs(monkeypatch):
    _patch_chroma(monkeypatch, _ChromaClient(payload={"documents": [[]]}))
    assert await M.retrieve_brand_context("q") == ""


@pytest.mark.asyncio
async def test_detect_intent_cf_unparseable_keyword_fallback(monkeypatch):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(return_value={"text": "dunno"}))

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {"result": {"response": "unclear"}}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    assert await M.detect_intent("what is the price", "tok", "acc", "u") == "business"


@pytest.mark.asyncio
async def test_brand_voice_block_auth_and_empty_variants(monkeypatch):
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0
    monkeypatch.setenv("SOCIAL_ADMIN_EMAIL", "a@x.io")
    monkeypatch.setenv("SOCIAL_ADMIN_PASSWORD", "p")

    # auth non-200 → unauthenticated GET; empty data → no optional lines
    class _ClientA:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 401
            return r

        async def get(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _ClientA())
    block = await M._get_brand_voice_block()
    assert "BRAND VOICE RULES" in block
    assert "Never use" not in block and "Use:" not in block

    # auth 200 but no access_token → still unauthenticated GET
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0

    class _ClientB(_ClientA):
        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {}
            return r

        async def get(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {"voice_signature": {"language": "el"}}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _ClientB())
    block = await M._get_brand_voice_block()
    assert "match the user" in block
    M._brand_voice_cache["block"] = ""
    M._brand_voice_cache["ts"] = 0


@pytest.mark.asyncio
async def test_reply_pricing_already_disclosed(monkeypatch, redis):
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    await M.mark_disclosed("a1", "t1")
    out = await M.generate_contextual_reply(**_kw(user_message="what is the price?"))
    assert out.startswith(M._PRICING_RESPONSES["english"])


@pytest.mark.asyncio
async def test_reply_dmr_empty_text_cf_success_disclosed(monkeypatch, redis):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(return_value={"text": "  "}))
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    monkeypatch.setattr(M, "get_conversation_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(M, "_get_brand_voice_block", AsyncMock(return_value=""))
    await M.mark_disclosed("a1", "t1")

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            r = Mock()
            r.status_code = 200
            r.json = lambda: {"result": {"response": "cf answer"}}
            return r

    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client())
    out = await M.generate_contextual_reply(**_kw(cf_token="t", cf_account="a"))
    assert out.startswith("cf answer")  # disclosed → no prefix


@pytest.mark.asyncio
async def test_reply_cf_non200_empty_and_missing(monkeypatch, redis):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(side_effect=RuntimeError("dead")))
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    monkeypatch.setattr(M, "get_conversation_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(M, "_get_brand_voice_block", AsyncMock(return_value=""))

    class _Client:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            return self._resp

    # CF non-200 → static fallback
    r = Mock()
    r.status_code = 500
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client(r))
    out = await M.generate_contextual_reply(**_kw(cf_token="t", cf_account="a", thread_id="t2"))
    assert out == "🤖 Auto-reply: back soon"

    # CF 200 but result missing → fallback
    r2 = Mock()
    r2.status_code = 200
    r2.json = lambda: {}
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client(r2))
    out = await M.generate_contextual_reply(**_kw(cf_token="t", cf_account="a", thread_id="t3"))
    assert out == "🤖 Auto-reply: back soon"

    # CF 200 result.response empty → fallback
    r3 = Mock()
    r3.status_code = 200
    r3.json = lambda: {"result": {"response": "   "}}
    monkeypatch.setattr(M.httpx, "AsyncClient", lambda **kw: _Client(r3))
    out = await M.generate_contextual_reply(**_kw(cf_token="t", cf_account="a", thread_id="t4"))
    assert out == "🤖 Auto-reply: back soon"


@pytest.mark.asyncio
async def test_reply_dmr_text_already_disclosed(monkeypatch, redis):
    import app.services.dmr as D

    monkeypatch.setattr(D, "call_dmr_chat", AsyncMock(return_value={"text": "dmr says hi"}))
    monkeypatch.setattr(M, "track_bot_reply", AsyncMock())
    monkeypatch.setattr(M, "get_conversation_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(M, "_get_brand_voice_block", AsyncMock(return_value=""))
    await M.mark_disclosed("a1", "t1")
    out = await M.generate_contextual_reply(**_kw())
    assert out.startswith("dmr says hi") and not out.startswith("🤖")
