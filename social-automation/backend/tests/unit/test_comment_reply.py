"""Unit tests for app/services/comment_reply.py — webhook comment parsing,
dedup claiming, account resolution, generation gating, and reply dispatch."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services import comment_reply


def _page_body(**over):
    change = {
        "field": "feed",
        "value": {
            "item": "comment",
            "verb": "add",
            "comment_id": "123_456",
            "post_id": "123_789",
            "message": "How much for a cloud migration?",
            "from": {"id": "999", "name": "Maria"},
            "created_time": 1734000000,
        },
    }
    change["value"].update(over.pop("value", {}))
    return {
        "object": "page",
        "entry": [{"id": "116436681562585", "changes": [change]}],
    }


def _ig_body(**over):
    change = {
        "field": "comments",
        "value": {
            "id": "17890000000000001",
            "media_id": "17900000000000002",
            "text": "What stack do you use?",
            "username": "kostas",
        },
    }
    change["value"].update(over.pop("value", {}))
    return {
        "object": "instagram",
        "entry": [{"id": "ig_123", "changes": [change]}],
    }


# ── parse_comment_events ─────────────────────────────────────────────


def test_parse_page_comment():
    events = comment_reply.parse_comment_events(_page_body())
    assert len(events) == 1
    e = events[0]
    assert e["object_type"] == "page"
    assert e["account_key"] == "116436681562585"
    assert e["comment_id"] == "123_456"
    assert e["message"] == "How much for a cloud migration?"
    assert e["author"] == "Maria"


def test_parse_skips_comment_replies():
    events = comment_reply.parse_comment_events(_page_body(value={"parent_id": "555"}))
    assert events == []


def test_parse_skips_non_add_verbs_and_other_fields():
    assert comment_reply.parse_comment_events(_page_body(value={"verb": "edited"})) == []
    assert comment_reply.parse_comment_events(_page_body(value={"item": "reaction"})) == []
    body = _page_body()
    body["entry"][0]["changes"][0]["field"] = "feed"
    body["entry"][0]["changes"][0]["value"]["item"] = "post"
    assert comment_reply.parse_comment_events(body) == []


def test_parse_ig_comment():
    events = comment_reply.parse_comment_events(_ig_body())
    assert len(events) == 1
    e = events[0]
    assert e["object_type"] == "instagram"
    assert e["comment_id"] == "17890000000000001"
    assert e["media_id"] == "17900000000000002"
    assert e["author"] == "kostas"


def test_parse_ignores_other_objects_and_empty():
    assert comment_reply.parse_comment_events({"object": "user", "entry": []}) == []
    assert comment_reply.parse_comment_events({}) == []
    assert comment_reply.parse_comment_events({"object": "page", "entry": [{"id": "1"}]}) == []


# ── handle_comment_event ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dedup_claim_failure_skips():
    with patch.object(comment_reply, "_claim_comment", AsyncMock(side_effect=RuntimeError("redis down"))):
        outcome = await comment_reply.handle_comment_event(None, {"comment_id": "c1"})
    assert outcome == "dedup_error"


@pytest.mark.asyncio
async def test_duplicate_comment_skipped():
    with patch.object(comment_reply, "_claim_comment", AsyncMock(return_value=False)):
        outcome = await comment_reply.handle_comment_event(None, {"comment_id": "c1"})
    assert outcome == "duplicate"


@pytest.mark.asyncio
async def test_no_account():
    with (
        patch.object(comment_reply, "_claim_comment", AsyncMock(return_value=True)),
        patch.object(comment_reply, "_resolve_page_account", AsyncMock(return_value=None)),
    ):
        outcome = await comment_reply.handle_comment_event(
            None, {"object_type": "page", "account_key": "p1", "comment_id": "c1", "message": "hi", "author": ""}
        )
    assert outcome == "no_account"


@pytest.mark.asyncio
async def test_disabled_config():
    account = SimpleNamespace(meta_data={"comment_auto_reply": {"enabled": False}})
    with (
        patch.object(comment_reply, "_claim_comment", AsyncMock(return_value=True)),
        patch.object(comment_reply, "_resolve_page_account", AsyncMock(return_value=account)),
    ):
        outcome = await comment_reply.handle_comment_event(
            None, {"object_type": "page", "account_key": "p1", "comment_id": "c1", "message": "hi", "author": ""}
        )
    assert outcome == "disabled"


@pytest.mark.asyncio
async def test_model_skip_keeps_claim():
    account = SimpleNamespace(meta_data={"comment_auto_reply": {"enabled": True}})
    with (
        patch.object(comment_reply, "_claim_comment", AsyncMock(return_value=True)),
        patch.object(comment_reply, "_resolve_page_account", AsyncMock(return_value=account)),
        patch.object(comment_reply, "_generate_reply_text", AsyncMock(return_value=None)),
        patch.object(comment_reply, "_release_comment", AsyncMock()) as rel,
    ):
        outcome = await comment_reply.handle_comment_event(
            None, {"object_type": "page", "account_key": "p1", "comment_id": "c1", "message": "buy followers", "author": ""}
        )
    assert outcome == "skipped_by_model"
    rel.assert_not_awaited()


@pytest.mark.asyncio
async def test_page_comment_replied():
    account = SimpleNamespace(meta_data={"comment_auto_reply": {"enabled": True}, "page_token": "tok"})
    with (
        patch.object(comment_reply, "_claim_comment", AsyncMock(return_value=True)),
        patch.object(comment_reply, "_resolve_page_account", AsyncMock(return_value=account)),
        patch.object(comment_reply, "_generate_reply_text", AsyncMock(return_value="We'd love to help — cloudless.gr")),
        patch.object(comment_reply, "_reply_page_comment", AsyncMock(return_value=True)) as send,
    ):
        outcome = await comment_reply.handle_comment_event(
            None,
            {
                "object_type": "page",
                "account_key": "p1",
                "comment_id": "c9",
                "message": "pricing?",
                "author": "Ana",
            },
        )
    assert outcome == "replied"
    send.assert_awaited_once_with(account, "c9", "We'd love to help — cloudless.gr")


@pytest.mark.asyncio
async def test_send_failure_releases_claim():
    account = SimpleNamespace(meta_data={"comment_auto_reply": {"enabled": True}})
    with (
        patch.object(comment_reply, "_claim_comment", AsyncMock(return_value=True)),
        patch.object(comment_reply, "_resolve_ig_account", AsyncMock(return_value=account)),
        patch.object(comment_reply, "_generate_reply_text", AsyncMock(return_value=" reply ")),
        patch.object(comment_reply, "_reply_ig_comment", AsyncMock(return_value=False)),
        patch.object(comment_reply, "_release_comment", AsyncMock()) as rel,
    ):
        outcome = await comment_reply.handle_comment_event(
            None,
            {
                "object_type": "instagram",
                "account_key": "ig1",
                "comment_id": "c10",
                "message": "q?",
                "author": "kim",
            },
        )
    assert outcome == "send_failed"
    rel.assert_awaited_once_with("c10")


@pytest.mark.asyncio
async def test_process_comment_events_aggregates():
    body = _page_body()
    with patch.object(
        comment_reply,
        "handle_comment_event",
        AsyncMock(side_effect=["replied", "error"]),
    ) as h:
        # two events by injecting a second change
        body["entry"][0]["changes"].append(dict(body["entry"][0]["changes"][0]))
        stats = await comment_reply.process_comment_events(None, body)
    assert stats == {"events": 2, "replied": 1, "skipped": 0, "errors": 1}
    assert h.await_count == 2
