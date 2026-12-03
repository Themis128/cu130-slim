"""Unit tests for the IG business-growth candidate orchestration helpers."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services.instagram_growth import (
    account_is_fb_engagement_lane,
    choose_growth_account,
    collect_business_candidates,
    collect_hashtag_candidates,
    normalize_media_candidate,
    parse_graph_timestamp,
    seed_candidates,
)


def acct(username="cloudless.gr", status="active", login_type="facebook_login", scopes=None, column_scopes=None):
    return SimpleNamespace(
        username=username,
        status=status,
        scopes=column_scopes,
        meta_data={"login_type": login_type, "scopes": scopes or ["instagram_basic", "instagram_manage_engagement"]},
    )


def test_choose_growth_account_requires_fb_login_lane_and_scope():
    assert choose_growth_account([acct()]) is not None
    assert choose_growth_account([acct(login_type="unified_login")]) is not None
    assert choose_growth_account([acct(login_type="business_login")]) is None
    assert choose_growth_account([acct(scopes=["instagram_basic"])]) is None
    assert choose_growth_account([acct(status="revoked")]) is None


def test_choose_growth_account_reads_scopes_column():
    row = acct(scopes=[], column_scopes=["instagram_basic", "instagram_manage_engagement"])
    assert choose_growth_account([row]) is row


def test_choose_growth_account_filters_username():
    rows = [acct(username="other"), acct(username="cloudless.gr")]
    chosen = choose_growth_account(rows, username="@cloudless.gr")
    assert chosen is not None
    assert chosen.username == "cloudless.gr"
    assert choose_growth_account(rows, username="missing") is None


def test_parse_graph_timestamp_normalizes_zulu():
    parsed = parse_graph_timestamp("2026-12-02T10:11:12+0000")
    assert parsed.tzinfo is not None
    assert parsed.astimezone(UTC).year == 2026
    assert parse_graph_timestamp(None).tzinfo is not None
    assert isinstance(parse_graph_timestamp("bad"), datetime)


def test_normalize_media_candidate_keeps_audit_metadata():
    cand = normalize_media_candidate(
        {
            "id": "179",
            "caption": "A real homelab post",
            "permalink": "https://instagram.com/p/x/",
            "media_type": "IMAGE",
            "like_count": 3,
            "timestamp": "2026-12-02T10:00:00+0000",
        },
        source="hashtag",
        author_handle="hashtag:homelab",
        extra_meta={"hashtag": "homelab"},
    )
    assert cand is not None
    assert cand.platform == "instagram"
    assert cand.post_id == "179"
    assert cand.meta_data["source"] == "ig-business-growth"
    assert cand.meta_data["discovery_source"] == "hashtag"
    assert cand.meta_data["permalink"] == "https://instagram.com/p/x/"
    assert cand.connection_tier == "low"
    assert normalize_media_candidate({}, source="hashtag", author_handle="x") is None


def test_account_is_fb_engagement_lane_parses_string_scopes():
    row = acct(scopes=None, column_scopes="instagram_basic, instagram_manage_engagement")
    assert account_is_fb_engagement_lane(row) is True
    narrow = acct(scopes=None, column_scopes="instagram_basic")
    assert account_is_fb_engagement_lane(narrow) is False


def test_parse_graph_timestamp_naive_gets_utc():
    parsed = parse_graph_timestamp("2026-12-02T10:00:00")
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == UTC.utcoffset(parsed)


@pytest.mark.asyncio
async def test_collect_hashtag_candidates_dedupes_and_isolates_errors():
    class Client:
        async def search_hashtag(self, tag):
            if tag == "missing":
                return {"data": []}
            if tag == "boom":
                raise RuntimeError("nope")
            return {"data": [{"id": "hs-1"}]}

        async def get_hashtag_recent_media(self, hashtag_id, limit=5):
            assert hashtag_id == "hs-1"
            return [
                {"id": "m-1", "caption": "one"},
                {"id": "m-1"},
                {"id": ""},
            ]

    cands, errors = await collect_hashtag_candidates(Client(), ["tag", "  ", "missing", "boom"])
    assert [c.post_id for c in cands] == ["m-1"]
    assert errors["missing"] == "hashtag not found"
    assert "nope" in errors["boom"]
    assert cands[0].meta_data["author_unknown"] is True


@pytest.mark.asyncio
async def test_collect_business_candidates_dedupes_and_isolates_errors():
    class Client:
        async def business_discovery(self, username):
            if username == "boom":
                raise RuntimeError("nope")
            if username == "flat":
                return {"media": {"data": [{"id": "f-1"}]}}
            return {
                "business_discovery": {
                    "username": "bizname",
                    "name": "Biz Name",
                    "media": {"data": [{"id": "b-1"}, {"id": "b-1"}, {"id": "b-2"}]},
                }
            }

    cands, errors = await collect_business_candidates(Client(), ["biz", "flat", "boom", "  ", "@biz"], per_account=2)
    assert [c.post_id for c in cands] == ["b-1", "f-1"]
    assert "nope" in errors["boom"]
    biz = next(c for c in cands if c.post_id == "b-1")
    assert biz.author_handle == "bizname" and biz.author_name == "Biz Name"
    flat = next(c for c in cands if c.post_id == "f-1")
    assert flat.author_handle == "flat"
    assert flat.meta_data["adjacent_account"] == "flat"


@pytest.mark.asyncio
async def test_seed_candidates_inserts_new_and_skips_existing():
    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return self

        def all(self):
            return list(self._rows)

    class _DB:
        def __init__(self, existing=()):
            self._existing = set(existing)
            self.added = []
            self.commits = 0

        async def execute(self, _stmt):
            return _Rows(self._existing)

        def add(self, obj):
            self.added.append(obj)

        async def commit(self):
            self.commits += 1

    empty = await seed_candidates(_DB(), [])
    assert empty == {"inserted": 0, "duplicates": 0, "total": 0}

    def _cand(pid):
        return normalize_media_candidate({"id": pid}, source="hashtag", author_handle="hashtag:x")

    db = _DB(existing={"m-dup"})
    out = await seed_candidates(db, [_cand("m-new"), _cand("m-dup")])
    assert out == {"inserted": 1, "duplicates": 1, "total": 2}
    assert [o.post_id for o in db.added] == ["m-new"]
    assert db.commits == 1
