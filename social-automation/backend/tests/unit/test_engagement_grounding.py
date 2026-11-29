"""Engagement grounding — LLM-output normaliser, groundedness gate,
prompt hygiene, approval-gate flag, and actor/dispatch last-line guards.

Real code for app.services.engagement_grounding + the touched engagement
paths; only the AsyncSession / DMR / actors are faked (same style as
test_engagement_service.py / test_engagement_tasks.py).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import app.services.dmr as DMR
from app.services import engagement as E
from app.services import engagement_grounding as G
from app.services.engagement_actors import linkedin_actor
from app.worker.tasks import engagement as ENG
from tests.unit.test_engagement_tasks import (
    _DB as _TDB,
)
from tests.unit.test_engagement_tasks import (
    _patch_actors,
    _patch_alerts,
    _row_action,
    _row_cand,
    _use_db,
)

# The post the bad comment was generated against — LiveKit/AssemblyAI turn
# detection, VAD, endpointing. No pinned post, no "5s", no percentages.
SOURCE_POST = (
    "We rebuilt our voice-agent turn detector after AssemblyAI's end-of-turn "
    "signal kept clipping slow speakers. LiveKit's VAD plus a custom "
    "endpointing threshold cut false barge-ins noticeably in our staging "
    "runs. The trick was tuning the silence window per caller accent, not "
    "the model itself. Curious how others handle endpointing edge cases?"
)

BAD_COMMENT = (
    "The turn detector using audio cues without transcription is a smart "
    "workaround for latency—good to see you're tackling edge sync limits. "
    "The 5s teardown in your pinned post nails this."
)

GOOD_COMMENT = (
    "Tuning the endpointing silence window per accent instead of leaning "
    "on the end-of-turn signal is a smart split. The model was never the "
    "bottleneck. What silence window range worked best for your slowest "
    "speakers?"
)


@pytest.fixture(autouse=True)
def _engage_quality_gate_off(monkeypatch):
    monkeypatch.setenv("ENGAGE_MIN_SCORE", "0")
    monkeypatch.setenv("DRAFT_MIN_SCORE", "0")


# ── normalize_llm_comment ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('{"comment": "nice take"}', "nice take"),
        ('{"text": "nice take"}', "nice take"),
        ('{"reply": "nice take"}', "nice take"),
        ('{"draft": "nice take"}', "nice take"),
        ('{"comment": {"text": "nested"}}', "nested"),
        ('["wrapped one", "ignored"]', "wrapped one"),
        ('"just a json string"', "just a json string"),
        ('```json\n{"comment": "fenced"}\n```', "fenced"),
        ("```\nplain fenced text\n```", "plain fenced text"),
        ("Comment: leading label", "leading label"),
        ("Reply: leading label", "leading label"),
        ('"quoted whole thing"', "quoted whole thing"),
        ("  spaced   out \n text  ", "spaced out text"),
        ("plain text unchanged", "plain text unchanged"),
        ('say "hi" there', 'say "hi" there'),
    ],
)
def test_normalize_llm_comment_variants(raw, expected):
    assert G.normalize_llm_comment(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "```", "{}", '{"foo": 1}', '{"comment": ""}', "[1, 2]"])
def test_normalize_llm_comment_garbage(raw):
    assert G.normalize_llm_comment(raw) is None


def test_normalize_llm_comment_still_wrapped_returns_none():
    # Unparseable JSON that still looks like a wrapper must not be posted.
    assert G.normalize_llm_comment('{"comment": broken') is None


# ── groundedness_check ─────────────────────────────────────────────────


def test_groundedness_rejects_original_bad_comment():
    ok, reason = G.groundedness_check(BAD_COMMENT, SOURCE_POST)
    assert not ok
    assert "canned" in reason or "pinned" in reason or "ungrounded" in reason


def test_groundedness_accepts_grounded_comment():
    ok, reason = G.groundedness_check(GOOD_COMMENT, SOURCE_POST)
    assert ok, reason


def test_groundedness_canned_phrases():
    for phrase in ("5s teardown", "pinned post nails", "in your pinned post", "great post"):
        ok, reason = G.groundedness_check(f"Solid work — {phrase}.", SOURCE_POST)
        assert not ok and "canned" in reason, phrase


def test_groundedness_nails_this_needs_pinned():
    ok, _ = G.groundedness_check("This approach nails this problem.", SOURCE_POST)
    assert ok
    ok, reason = G.groundedness_check("This nails this — your pinned post says so.", SOURCE_POST)
    assert not ok


@pytest.mark.parametrize(
    "draft",
    [
        "This cut our latency by 70% in staging.",
        "We saw an 18 months payback on this.",
        "Serverless automation can cut infra cost by 70%.",
        "It handles 30% more concurrent calls.",
    ],
)
def test_groundedness_rejects_fabricated_numbers(draft):
    ok, reason = G.groundedness_check(draft, SOURCE_POST)
    assert not ok and "ungrounded number" in reason


def test_groundedness_allows_numbers_present_in_source():
    src = "We cut cold start from 2.1s to 180ms and saved 74% on infra."
    ok, reason = G.groundedness_check("Dropping from 2.1s to 180ms is a real win — what drove the 74% saving?", src)
    assert ok, reason
    # "74 percent" normalises to the same value as "74%".
    ok, _ = G.groundedness_check("A 74 percent drop is huge.", src)
    assert ok


def test_groundedness_pinned_reference():
    ok, reason = G.groundedness_check("Your pinned post covers this well.", SOURCE_POST)
    assert not ok and "pinned" in reason
    ok, _ = G.groundedness_check("Your pinned post covers this well.", SOURCE_POST, pinned_media={"type": "video"})
    assert ok


@pytest.mark.parametrize(
    "draft",
    [
        "In my experience this always fails at scale.",
        "I've seen this exact issue before.",
        "Studies show endpointing is solved.",
        "A recent study confirms it.",
        "Research suggests it works.",
    ],
)
def test_groundedness_rejects_unsourced_claims(draft):
    ok, reason = G.groundedness_check(draft, SOURCE_POST)
    assert not ok and "unsourced" in reason


def test_groundedness_allows_claims_source_supports():
    src = "In my experience endpointing is the hard part — I've seen teams get this wrong."
    ok, reason = G.groundedness_check("In my experience the silence window is the hard part — agreed?", src)
    assert ok, reason
    src2 = "A recent study on turn detection changed our approach."
    ok, _ = G.groundedness_check("That recent study angle is interesting — what changed for you?", src2)
    assert ok


def test_groundedness_rejects_invented_entities():
    ok, reason = G.groundedness_check("LiveKit's VAD tuning is clever — how does AssemblyAI compare?", SOURCE_POST)
    assert ok, reason  # both named in the source
    ok, reason = G.groundedness_check("This reminds me of how OpenAI handles endpointing.", SOURCE_POST)
    assert not ok and "ungrounded entity" in reason


def test_groundedness_sentence_initial_capitals_not_flagged():
    ok, reason = G.groundedness_check("The endpointing window is the real lever here. Curious about your numbers?", SOURCE_POST)
    assert ok, reason
    # Mid-sentence capital after a dash is still checked.
    src = SOURCE_POST.replace("LiveKit", "the framework")
    ok, reason = G.groundedness_check("The window matters — LiveKit handles it natively.", src)
    assert not ok and "ungrounded entity" in reason


def test_groundedness_possessive_and_generic_entities():
    ok, reason = G.groundedness_check("The approach OpenAI's team uses is neat.", SOURCE_POST)
    assert not ok and "ungrounded entity" in reason
    # "Great" is on the generic-word allowlist → not flagged.
    ok, reason = G.groundedness_check("The window is a Great lever here — agreed?", SOURCE_POST)
    assert ok, reason


def test_groundedness_empty_draft():
    ok, reason = G.groundedness_check("", SOURCE_POST)
    assert not ok and reason == "empty draft"
    ok, _ = G.groundedness_check(None, SOURCE_POST)
    assert not ok


# ── build_3c_prompt ────────────────────────────────────────────────────


def test_build_3c_prompt_has_no_canned_hook():
    p = E.build_3c_prompt(SOURCE_POST, "Ana", ["warm"])
    assert "teardown" not in p
    assert "pinned post nails" not in p
    assert "QUALIFIED-VIEW" not in p
    assert "5s" not in p
    assert "GROUNDING" in p
    assert "Do NOT invent" in p


def test_build_3c_prompt_pinned_media_opt_in():
    p = E.build_3c_prompt(SOURCE_POST, "Ana", [], pinned_media={"type": "video", "url": "x"})
    assert "- PINNED MEDIA:" in p
    p2 = E.build_3c_prompt(SOURCE_POST, "Ana", [])
    assert "- PINNED MEDIA:" not in p2
    assert "Never mention" in p2


# ── comment_require_approval ───────────────────────────────────────────


def test_comment_require_approval_default_and_override(monkeypatch):
    monkeypatch.delenv("COMMENT_REQUIRE_APPROVAL", raising=False)
    assert E.comment_require_approval() is True
    monkeypatch.setenv("COMMENT_REQUIRE_APPROVAL", "false")
    assert E.comment_require_approval() is False
    monkeypatch.setenv("COMMENT_REQUIRE_APPROVAL", "1")
    assert E.comment_require_approval() is True
    monkeypatch.setenv("COMMENT_REQUIRE_APPROVAL", "bogus")
    assert E.comment_require_approval() is False


# ── queue_engagement defensive groundedness ────────────────────────────


class _Res:
    def __init__(self, value):
        self._v = value

    def scalar(self):
        return self._v


class _DB:
    def __init__(self, counts=()):
        self.counts = list(counts)
        self.added = []

    async def execute(self, stmt):
        return _Res(self.counts.pop(0) if self.counts else 0)

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        pass


def _cand(**kw):
    base = dict(
        platform="linkedin",
        author_handle="ana",
        author_name="Ana",
        post_id="p1",
        post_text=SOURCE_POST,
        posted_seconds_ago=60,
        connection_tier="medium",
        is_followed=False,
        is_connection=False,
        in_crm=False,
    )
    base.update(kw)
    return E.EngagementCandidate(**base)


@pytest.mark.asyncio
async def test_queue_engagement_rejects_ungrounded_draft(monkeypatch):
    plan = E.EngagementPlan("comment", 9.0, 10, BAD_COMMENT, False, "test")
    monkeypatch.setattr(E, "score_candidate", lambda c: plan)
    db = _DB(counts=[0])
    out = await E.queue_engagement(_cand(), db)
    assert "ungrounded draft" in out["skipped"]
    assert db.added == []


@pytest.mark.asyncio
async def test_queue_engagement_accepts_grounded_draft(monkeypatch):
    plan = E.EngagementPlan("comment", 9.0, 10, GOOD_COMMENT, False, "test")
    monkeypatch.setattr(E, "score_candidate", lambda c: plan)
    db = _DB(counts=[0])
    out = await E.queue_engagement(_cand(), db)
    assert out["queued"] == "comment"


# ── dispatch guards ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_normalizes_and_posts_wrapped_draft(monkeypatch):
    """A stored {"comment": ...} wrapper is unwrapped by preflight and the
    clean text reaches the actor — never the raw JSON."""
    monkeypatch.setenv("COMMENT_REQUIRE_APPROVAL", "false")
    actor = AsyncMock(return_value={"ok": True})
    from app.services.engagement_actors import linkedin_actor as LI

    monkeypatch.setattr(LI, "act", actor)
    wrapped = _row_action(
        platform="linkedin",
        action="comment",
        status="pending",
        target_post_id="p1",
        comment_draft='{"comment": "nice grounded reply"}',
        meta_data={"approved_via": "autopilot"},
    )
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="serverless edge chat")
    _use_db(monkeypatch, _TDB([[], [], [], [], [], [wrapped], [cand], []]))
    await ENG._run(5)
    assert wrapped.status == "acted"
    assert wrapped.comment_draft == "nice grounded reply"
    actor.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_skips_ungrounded_stored_draft(monkeypatch):
    _patch_actors(monkeypatch, {})
    bad = _row_action(
        platform="linkedin",
        action="comment",
        status="pending",
        target_post_id="p1",
        comment_draft=BAD_COMMENT,
        meta_data={"approved_via": "human"},
    )
    cand = _row_cand(platform="linkedin", post_id="p1", post_text=SOURCE_POST)
    _use_db(monkeypatch, _TDB([[], [], [], [], [], [bad], [cand], []]))
    out = await ENG._run(5)
    assert bad.status == "skipped"
    assert bad.comment_draft is None
    assert bad.meta_data["skip_reason"].startswith("ungrounded:")
    # stored draft is normalized (em-dash -> comma) before audit
    assert BAD_COMMENT.replace("latency—good", "latency, good") in bad.meta_data["rejected_draft"]
    assert out["failed"]


@pytest.mark.asyncio
async def test_dispatch_bounces_unapproved_gated_action(monkeypatch):
    """COMMENT_REQUIRE_APPROVAL=true: a comment row in 'pending' without a
    human stamp goes back to the gate — AUTONOMY can't smuggle it through."""
    monkeypatch.delenv("COMMENT_REQUIRE_APPROVAL", raising=False)
    _patch_actors(monkeypatch, {"linkedin": {"ok": True}})
    row = _row_action(platform="linkedin", action="comment", status="pending", target_post_id="p1", comment_draft="nice take")
    _use_db(monkeypatch, _TDB([[], [], [], [], [], [row], [], []]))
    await ENG._run(5)
    assert row.status == "pending_human_gate"


@pytest.mark.asyncio
async def test_dispatch_human_approved_comment_reaches_actor(monkeypatch):
    monkeypatch.delenv("COMMENT_REQUIRE_APPROVAL", raising=False)
    _patch_actors(monkeypatch, {"linkedin": {"ok": True}})
    row = _row_action(
        platform="linkedin",
        action="comment",
        status="pending",
        target_post_id="p1",
        comment_draft="nice take on the endpointing tweak",
        meta_data={"approved_via": "human"},
    )
    cand = _row_cand(platform="linkedin", post_id="p1", post_text="endpointing tweak notes")
    _use_db(monkeypatch, _TDB([[], [], [], [], [], [row], [cand], []]))
    out = await ENG._run(5)
    assert row.status == "acted"
    assert out["dispatched"] == ["linkedin:comment@h"]


@pytest.mark.asyncio
async def test_dispatch_draft_ungrounded_retries_then_skips(monkeypatch):
    """LLM returns a canned draft twice → action parks as skipped with the
    rejected text kept for audit, never announced to the gate."""
    replies = iter([{"text": BAD_COMMENT}, {"text": BAD_COMMENT}])
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(side_effect=lambda *a, **k: next(replies)))
    slack = _patch_alerts(monkeypatch)
    _patch_actors(monkeypatch, {})
    a = _row_action(platform="linkedin", action="comment", status="pending_human_gate")
    cand = _row_cand(platform="linkedin", post_id="p1", post_text=SOURCE_POST)
    _use_db(monkeypatch, _TDB([[], [], [], [a], [cand], []]))
    await ENG._run(5)
    assert a.status == "skipped"
    assert a.comment_draft is None
    assert a.meta_data["skip_reason"].startswith("ungrounded:")
    assert a.meta_data["rejected_draft"] == BAD_COMMENT.replace("latency—good", "latency, good")
    assert slack.await_count == 0


@pytest.mark.asyncio
async def test_dispatch_draft_json_wrapper_is_unwrapped(monkeypatch):
    _patch_alerts(monkeypatch)
    monkeypatch.setattr(DMR, "call_dmr_chat", AsyncMock(return_value={"text": json.dumps({"comment": GOOD_COMMENT})}))
    _patch_actors(monkeypatch, {})
    a = _row_action(platform="linkedin", action="comment", status="pending_human_gate")
    cand = _row_cand(platform="linkedin", post_id="p1", post_text=SOURCE_POST)
    _use_db(monkeypatch, _TDB([[], [], [], [a], [cand], []]))
    await ENG._run(5)
    assert a.comment_draft == GOOD_COMMENT


# ── linkedin actor guard ───────────────────────────────────────────────


def _li_action(**kw):
    base = dict(action="comment", target_post_id="urn:li:ugcPost:9", comment_draft="hi", platform="linkedin", target_author="a")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_linkedin_actor_blocks_canned_and_malformed():
    out = await linkedin_actor.act(_li_action(comment_draft=BAD_COMMENT), None)
    assert out["skip"] is True and "ungrounded" in out["error"]
    out = await linkedin_actor.act(_li_action(comment_draft='{"broken":'), None)
    assert out == {"error": "malformed draft", "skip": True}


@pytest.mark.asyncio
async def test_linkedin_actor_normalizes_wrapped_draft(monkeypatch):
    """A stored JSON wrapper is unwrapped in place; the sidecar receives the
    clean text, not the raw JSON."""
    calls = []

    def _h(req):
        calls.append(req)
        if req.url.path == "/health":
            return httpx.Response(200, json={"has_session": True})
        return httpx.Response(200, json={"result": "201"})

    real = httpx.AsyncClient

    def _factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(_h)
        return real(*a, **kw)

    monkeypatch.setattr(linkedin_actor.httpx, "AsyncClient", _factory)
    monkeypatch.setattr(linkedin_actor.asyncio, "sleep", AsyncMock())
    action = _li_action(comment_draft=json.dumps({"comment": "nice grounded reply"}))
    out = await linkedin_actor.act(action, None)
    assert action.comment_draft == "nice grounded reply"
    evals = [json.loads(c.content) for c in calls if c.url.path == "/debug/eval"]
    assert evals and "nice grounded reply" in evals[0]["expr"]
    assert '{"comment"' not in evals[0]["expr"]
    assert out["ok"] is True


# ── comment_style_check (AI-slop voice gate) ─────────────────────────────


def test_comment_style_check_rejects_em_dash():
    ok, reason = G.comment_style_check("The turn detector is a smart workaround—critical for latency.")
    assert ok is False and "dash" in reason


def test_comment_style_check_rejects_canned_openers():
    for phrase in (
        "I love how you tie labs to projects",
        "Great point about edge sync",
        "Spot on — wait, no dash, but still canned",
        "This resonates with me deeply",
        "Well said indeed",
    ):
        ok, reason = G.comment_style_check(phrase)
        assert ok is False, phrase
        assert "canned" in reason or "dash" in reason


def test_comment_style_check_accepts_plain_grounded():
    ok, reason = G.comment_style_check(
        "The audio-cue approach for the turn detector is clever. How do you handle overlapping speakers?"
    )
    assert ok is True and reason == "ok"


def test_comment_style_check_rejects_empty():
    ok, _ = G.comment_style_check("")
    assert ok is False
    ok, _ = G.comment_style_check(None)
    assert ok is False
