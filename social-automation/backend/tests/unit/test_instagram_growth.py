"""Unit tests for the IG business-growth candidate orchestration helpers."""

from datetime import UTC, datetime
from types import SimpleNamespace

from app.services.instagram_growth import (
    choose_growth_account,
    normalize_media_candidate,
    parse_graph_timestamp,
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
