"""Tests for app/services/publishing.py helpers + media pre-flight gate.

Covers PublishResult, X quota/capacity classification + retry headers,
FB-group/TikTok skip constructors, validate_media_for_platform (the
no-missing-media owner rule), dedup window, media/music path resolution,
PDF/image helpers, X weighted-length/thread split, and URL builders.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import publishing as P

# ── fakes ─────────────────────────────────────────────────────────────


class _Res:
    def __init__(self, v):
        self._v = v

    def scalar_one_or_none(self):
        return self._v

    def scalars(self):
        return self

    def first(self):
        if isinstance(self._v, list):
            return self._v[0] if self._v else None
        return self._v

    def all(self):
        return self._v if isinstance(self._v, list) else ([] if self._v is None else [self._v])


class _DB:
    def __init__(self, results=()):
        self._q = list(results)
        self.added = []

    async def execute(self, stmt):
        return _Res(self._q.pop(0) if self._q else None)

    def add(self, obj):
        self.added.append(obj)


class _XErr(Exception):
    def __init__(self, status_code=400, response_text="", headers=None):
        super().__init__(f"X error {status_code}")
        self.status_code = status_code
        self.response_text = response_text
        self.headers = headers or {}


def _img(path, w=800, h=800):
    # noise → file stays above the 10KB min-bytes gate even at small dims
    import os as _os

    from PIL import Image

    Image.frombytes("RGB", (w, h), _os.urandom(w * h * 3)).save(path)


# ── X error classification ────────────────────────────────────────────


def test_err_has():
    assert P._err_has("x: UsageCapExceeded", P._X_QUOTA_MARKERS)
    assert not P._err_has(None, P._X_QUOTA_MARKERS)
    assert not P._err_has("fine", P._X_QUOTA_MARKERS)


def test_is_x_quota_error():
    assert P._is_x_quota_error(_XErr(402))
    assert P._is_x_quota_error(_XErr(429))
    assert P._is_x_quota_error(_XErr(400, "monthly write cap hit"))
    assert not P._is_x_quota_error(_XErr(400, "duplicate content"))


def test_x_retry_at_headers():
    now = datetime.now(UTC)
    # 24h limit exhausted → reset honored
    e = _XErr(429, headers={"x-user-limit-24hour-reset": str(now.timestamp() + 3600), "x-user-limit-24hour-remaining": "0"})
    out = P._x_retry_at(e)
    assert out > now + timedelta(minutes=30)
    # retry-after honored when not capped
    e2 = _XErr(429, headers={"retry-after": "120"})
    out2 = P._x_retry_at(e2)
    assert abs((out2 - now).total_seconds() - 150) < 10
    # credits-depleted → no reset
    assert P._x_retry_at(_XErr(402, "credits-depleted", headers={"retry-after": "5"})) is None
    assert P._x_retry_at(None) is None
    # 24h reset ignored when remaining > 0
    e3 = _XErr(429, headers={"x-user-limit-24hour-reset": str(now.timestamp() + 99), "x-user-limit-24hour-remaining": "3"})
    assert P._x_retry_at(e3) is None


def test_x_capacity_backoff_future():
    out = P._x_capacity_backoff()
    assert out > datetime.now(UTC)


def test_skip_result_constructors():
    r = P._facebook_group_skip_result("boom")
    assert r.skipped and "deprecated" in r.error
    r2 = P._x_quota_skip_result()
    assert r2.skipped and "credits" in r2.error
    r3 = P._x_capacity_defer_result(retry_at=datetime.now(UTC))
    assert r3.retry_after and not r3.skipped
    r4 = P._skipped_media_result("nope")
    assert r4.skipped and r4.error == "nope"


def test_tiktok_clarify_error():
    assert "url_ownership_unverified" in P._tiktok_clarify_error("url_ownership_unverified")
    assert "audit" in P._tiktok_clarify_error("unaudited_client_can_only_post_to_private_accounts").lower()
    assert P._tiktok_clarify_error("other") == "other"


def test_fmt_bytes():
    assert P._fmt_bytes(2 * 1024**3) == "2GB"
    assert P._fmt_bytes(5 * 1024**2) == "5MB"


# ── validate_media_for_platform ───────────────────────────────────────


def test_validate_unknown_platform_passes():
    assert P.validate_media_for_platform("myspace", []) is None


def test_validate_incomplete_media_skips(tmp_path):
    f = tmp_path / "a.jpg"
    _img(f)
    out = P.validate_media_for_platform("instagram", [str(f)], expected=2)
    assert out.skipped and "1/2" in out.error


def test_validate_required_no_media_skips():
    out = P.validate_media_for_platform("threads", [])
    assert out.skipped and "no media" in out.error


def test_validate_max_count(tmp_path):
    files = [str(tmp_path / f"{i}.jpg") for i in range(5)]
    for f in files:
        _img(f)
    out = P.validate_media_for_platform("twitter", files)  # max 4
    assert out.skipped and "4" in out.error


def test_validate_pdf_not_allowed(tmp_path):
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"%PDF-1.4 rest")
    out = P.validate_media_for_platform("instagram", [str(f)])
    assert out.skipped and "PDF" in out.error


def test_validate_missing_file():
    out = P.validate_media_for_platform("linkedin", ["/nonexistent/x.png"])
    assert out.skipped and "missing" in out.error


def test_validate_empty_pdf(tmp_path):
    f = tmp_path / "e.pdf"
    f.write_bytes(b"")
    out = P.validate_media_for_platform("linkedin", [str(f)])
    assert out.skipped and "empty" in out.error


def test_validate_bad_pdf_header(tmp_path):
    f = tmp_path / "b.pdf"
    f.write_bytes(b"NOTPDF" + b"x" * 20000)
    out = P.validate_media_for_platform("linkedin", [str(f)])
    assert out.skipped and "not a valid PDF" in out.error


def test_validate_linkedin_pdf_ok(tmp_path):
    f = tmp_path / "ok.pdf"
    f.write_bytes(b"%PDF-" + b"x" * 20000)
    assert P.validate_media_for_platform("linkedin", [str(f)]) is None


def test_validate_tiny_file_skips(tmp_path):
    f = tmp_path / "tiny.jpg"
    f.write_bytes(b"x" * 100)
    out = P.validate_media_for_platform("instagram", [str(f)])
    assert out.skipped and "bytes" in out.error


def test_validate_video_size_cap(tmp_path, monkeypatch):
    # shrink threads' 1GB video cap so the oversized branch is testable
    rules = dict(P._PLATFORM_MEDIA_RULES["threads"], max_video_bytes=15_000)
    monkeypatch.setitem(P._PLATFORM_MEDIA_RULES, "threads", rules)
    f = tmp_path / "big.mp4"
    f.write_bytes(b"x" * 20_000)  # > MIN_IMAGE_BYTES so it reaches the video branch
    out = P.validate_media_for_platform("threads", [str(f)])
    assert out.skipped and "video" in out.error.lower() and "limit" in out.error.lower()


def test_validate_video_bad_format(tmp_path):
    f = tmp_path / "clip.webm"  # bluesky accepts mp4 only
    f.write_bytes(b"x" * 20_000)
    out = P.validate_media_for_platform("bluesky", [str(f)])
    assert out.skipped and "format" in out.error


def test_validate_corrupt_image(tmp_path):
    f = tmp_path / "bad.png"
    f.write_bytes(b"not a png but long enough to pass min size" + b"x" * 20000)
    out = P.validate_media_for_platform("instagram", [str(f)])
    assert out.skipped and "decodable" in out.error


def test_validate_image_dims(tmp_path):
    small = tmp_path / "s.jpg"
    _img(small, 140, 140)  # >10KB of noise, width < instagram's 320px min
    out = P.validate_media_for_platform("instagram", [str(small)])  # min 320 width
    assert out.skipped and "below" in out.error

    wide = tmp_path / "w.jpg"
    _img(wide, 800, 100)  # ratio 8:1 > 1.91
    out2 = P.validate_media_for_platform("instagram", [str(wide)])
    assert out2.skipped and "aspect ratio" in out2.error


def test_validate_image_format_gate(tmp_path):
    f = tmp_path / "pic.gif"  # instagram doesn't accept gif
    _img(f, 800, 800)
    out = P.validate_media_for_platform("instagram", [str(f)])
    assert out.skipped and "format" in out.error


def test_validate_image_ok(tmp_path):
    f = tmp_path / "ok.jpg"
    _img(f, 800, 800)
    assert P.validate_media_for_platform("instagram", [str(f)]) is None
    assert P.validate_media_for_platform("threads", [str(f)]) is None


# ── dedup / media resolution ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_find_duplicate_by_media_ids(monkeypatch):
    shared = uuid.uuid4()
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[shared], content_text="a")
    other = SimpleNamespace(id=uuid.uuid4(), media_ids=[shared], content_text="b")
    acc = SimpleNamespace(id=uuid.uuid4(), platform="x")
    monkeypatch.setattr(P, "is_duplicate", lambda a, b, threshold: False)
    out = await P._find_duplicate_post(_DB(results=[[other]]), post, acc, "a")
    assert out is other


@pytest.mark.asyncio
async def test_find_duplicate_by_text(monkeypatch):
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[], content_text="same text")
    other = SimpleNamespace(id=uuid.uuid4(), media_ids=[], content_text="same text")
    acc = SimpleNamespace(id=uuid.uuid4(), platform="x")
    monkeypatch.setattr(P, "_build_post_text", lambda p, plat: "same text")
    monkeypatch.setattr(P, "is_duplicate", lambda a, b, threshold: True)
    out = await P._find_duplicate_post(_DB(results=[[other]]), post, acc, "same text")
    assert out is other


@pytest.mark.asyncio
async def test_find_duplicate_none(monkeypatch):
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[], content_text="unique")
    monkeypatch.setattr(P, "is_duplicate", lambda a, b, threshold: False)
    out = await P._find_duplicate_post(_DB(results=[[]]), post, SimpleNamespace(id=1, platform="x"), "unique")
    assert out is None


@pytest.mark.asyncio
async def test_resolve_media_paths_order_and_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    a1 = SimpleNamespace(id=uuid.uuid4(), storage_path="b.png", filename="b.png", storage_backend="local")
    a2 = SimpleNamespace(id=uuid.uuid4(), storage_path="a.png", filename="a.png", storage_backend="local")
    (tmp_path / "a.png").write_bytes(b"x")
    (tmp_path / "b.png").write_bytes(b"x")
    post = SimpleNamespace(media_ids=[a2.id, a1.id])
    out = await P._resolve_media_paths(post, _DB(results=[[a1, a2]]))
    assert out[0].endswith("a.png") and out[1].endswith("b.png")  # media_ids order


@pytest.mark.asyncio
async def test_resolve_media_paths_r2_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    a = SimpleNamespace(id=uuid.uuid4(), storage_path="r2/img.png", filename="img.png", storage_backend="r2")
    import app.services.r2_storage as r2

    monkeypatch.setattr(r2, "get_object", AsyncMock(return_value=b"imgbytes"))
    post = SimpleNamespace(media_ids=[a.id])
    out = await P._resolve_media_paths(post, _DB(results=[[a]]))
    assert len(out) == 1 and open(out[0], "rb").read() == b"imgbytes"


@pytest.mark.asyncio
async def test_resolve_media_paths_empty():
    assert await P._resolve_media_paths(SimpleNamespace(media_ids=[]), _DB()) == []


@pytest.mark.asyncio
async def test_resolve_media_storage_paths():
    a = SimpleNamespace(id=uuid.uuid4(), storage_path="k/x.png")
    b = SimpleNamespace(id=uuid.uuid4(), storage_path=None)
    post = SimpleNamespace(media_ids=[a.id, b.id])
    out = await P._resolve_media_storage_paths(post, _DB(results=[[a, b]]))
    assert out == ["k/x.png"]


@pytest.mark.asyncio
async def test_resolve_music_path(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    a = SimpleNamespace(id=uuid.uuid4(), storage_path="song.mp3", filename="song.mp3", storage_backend="local")
    (tmp_path / "song.mp3").write_bytes(b"mp3")
    out = await P._resolve_music_path(SimpleNamespace(music_asset_id=a.id), _DB(results=[a]))
    assert out.endswith("song.mp3")
    assert await P._resolve_music_path(SimpleNamespace(music_asset_id=None), _DB()) is None


@pytest.mark.asyncio
async def test_auto_music_asset_deterministic_pick():
    beds = [SimpleNamespace(id=uuid.uuid4(), filename=f"bed-{i}.mp3", storage_path=f"b{i}.mp3", mime_type="audio/mpeg") for i in range(4)]
    post = SimpleNamespace(id=uuid.uuid4(), music_asset_id=None, content_text="")
    a1 = await P._auto_music_asset(post, _DB(results=[beds]))
    a2 = await P._auto_music_asset(post, _DB(results=[beds]))
    assert a1 in beds and a2 in beds and a1.id == a2.id  # deterministic per post


@pytest.mark.asyncio
async def test_auto_music_asset_returns_none_without_beds_or_id():
    post = SimpleNamespace(id=uuid.uuid4(), music_asset_id=None, content_text="")
    assert await P._auto_music_asset(post, _DB(results=[[]])) is None

    bed = SimpleNamespace(id=uuid.uuid4(), filename="b.mp3", storage_path="b.mp3", mime_type="audio/mpeg")
    post_no_id = SimpleNamespace(id=None, music_asset_id=None, content_text="")
    assert await P._auto_music_asset(post_no_id, _DB(results=[[bed]])) is None

    post_no_bed = SimpleNamespace(id=uuid.uuid4(), music_asset_id=None, content_text="")
    bed_no_path = SimpleNamespace(id=uuid.uuid4(), filename="b.mp3", storage_path=None, mime_type="audio/mpeg")
    assert await P._auto_music_asset(post_no_bed, _DB(results=[[bed_no_path]])) is None


@pytest.mark.asyncio
async def test_resolve_music_path_auto_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    bed = SimpleNamespace(id=uuid.uuid4(), filename="bed-1.mp3", storage_path="bed-1.mp3", storage_backend="local", mime_type="audio/mpeg")
    (tmp_path / "bed-1.mp3").write_bytes(b"mp3")
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[uuid.uuid4()], music_asset_id=None, content_text="")
    out = await P._resolve_music_path(post, _DB(results=[[bed]]))
    assert out and out.endswith("bed-1.mp3")


@pytest.mark.asyncio
async def test_mix_audio_no_ffmpeg(monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda x: None)
    assert await P._mix_audio_into_video("/v.mp4", "/a.mp3") == "/v.mp4"


# ── text / url helpers ────────────────────────────────────────────────


def test_build_post_text_delegates(monkeypatch):
    import app.services.content_renderer as cr

    monkeypatch.setattr(cr, "render_post_text", lambda p, plat: f"rendered:{plat}")
    assert P._build_post_text(SimpleNamespace(), "twitter") == "rendered:twitter"


def test_images_to_pdf(tmp_path):
    f = tmp_path / "p.png"
    _img(f, 100, 100)
    out = P._images_to_pdf([str(f)])
    assert out.startswith(b"%PDF")


def test_media_public_url(monkeypatch):
    monkeypatch.setattr(P._settings, "MEDIA_PUBLIC_BASE_URL", "https://m.example.com")
    out = P._media_public_url("path/x.png")
    assert out == "https://m.example.com/api/v1/media/view?path=path/x.png"
    out2 = P._media_public_url("path/x.png", force_jpeg=True)
    assert out2.endswith("&format=jpeg")


def test_media_public_url_r2_fallback(monkeypatch):
    monkeypatch.setattr(P._settings, "MEDIA_PUBLIC_BASE_URL", "")
    monkeypatch.setattr(P._settings, "R2_PUBLIC_URL", "https://r2.example.com")
    # no tunnel file → falls through to R2
    monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    out = P._media_public_url("key/x.png")
    assert out == "https://r2.example.com/key/x.png"
    assert P._media_public_url("/abs/x.png") is None  # abs path can't be R2 key


@pytest.mark.asyncio
async def test_x_media_alt_texts(monkeypatch):
    ids = [uuid.uuid4(), uuid.uuid4()]
    a1 = SimpleNamespace(id=ids[0], alt_text="first")
    a2 = SimpleNamespace(id=ids[1], alt_text=None)
    post = SimpleNamespace(media_ids=ids)
    out = await P._x_media_alt_texts(post, _DB(results=[[a2, a1]]))
    assert out == ["first", None]
    assert await P._x_media_alt_texts(post, None) == []


def test_x_weighted_len():
    assert P._x_weighted_len("hello") == 5
    assert P._x_weighted_len("hi \U0001f600") == 5  # emoji weighs 2
    assert P._x_weighted_len("see https://example.com/long-url-here now") == 8 + 23


def test_x_weighted_len_bare_domain_counts_as_url():
    """X linkifies bare domains (cloudless.gr → t.co, 23 chars) — counting
    only https?:// URLs undercounts and the chunk lands over 280 (the
    2026-11-29 'cannot create Posts longer than 280' 403s)."""
    # "see cloudless.gr now" → body "see  now" (8) + bare domain (23)
    assert P._x_weighted_len("see cloudless.gr now") == 8 + 23
    # scheme URLs still count once, not double
    assert P._x_weighted_len("see https://cloudless.gr/x now") == 8 + 23
    # emails are not t.co links
    assert P._x_weighted_len("mail me at tbaltzakis@cloudless.gr please") == 41


def test_fit_x_limit():
    assert P._fit_x_limit("short") == "short"
    long = " ".join(["word"] * 100)
    out = P._fit_x_limit(long, 50)
    assert len(out) <= 50


def test_split_thread():
    assert P._split_thread("short") == ["short"]
    tweets = P._split_thread(" ".join(["w"] * 600), 20)
    assert len(tweets) > 1
    assert all(len(t) <= 20 for t in tweets)


def test_split_thread_uses_weighted_length():
    """Emoji/URL-heavy chunks must fit X's weighted 280, not len()."""
    heavy = " ".join(["word"] * 40 + ["\U0001f600"] * 120)
    tweets = P._split_thread(heavy)
    assert len(tweets) > 1
    assert all(P._x_weighted_len(t) <= 275 for t in tweets)


def test_split_thread_url_counts_as_23():
    """A chunk under 275 chars can still exceed the limit via t.co."""
    url = "https://social.cloudless.gr/pricing"
    text = " ".join(["word"] * 240) + " " + url
    tweets = P._split_thread(text)
    assert len(tweets) > 1
    assert all(P._x_weighted_len(t) <= 275 for t in tweets)


def test_linkedin_author_urn():
    acc = SimpleNamespace(meta_data={"author_urn": "urn:li:organization:9"}, account_id="x")
    assert P._linkedin_author_urn(acc, SimpleNamespace()) == "urn:li:organization:9"
    acc2 = SimpleNamespace(meta_data={"account_type": "organization"}, account_id="42")
    client = SimpleNamespace(_author_urn=lambda aid, t: f"urn:li:{t}:{aid}")
    assert P._linkedin_author_urn(acc2, client) == "urn:li:organization:42"


def test_browser_session_flags():
    assert P._has_linkedin_browser_session(SimpleNamespace(meta_data={"browser_storage_state": {"x": 1}})) is True
    assert P._has_linkedin_browser_session(SimpleNamespace(meta_data={})) is False


def test_sidecar_file_path():
    assert P._sidecar_file_path("/app/uploads/2026/01/a.png") == "/uploads/2026/01/a.png"
    assert P._sidecar_file_path("/uploads/x.png") == "/uploads/x.png"
    assert P._sidecar_file_path("uploads/y.png") == "/uploads/y.png"
    assert P._sidecar_file_path("rel/z.png") == "/uploads/rel/z.png"
    assert P._sidecar_file_path("/elsewhere/f.png") is None
    assert P._sidecar_file_path("") is None


# ── tail helpers: oauth1, music path, ffmpeg mix, alt texts, refresh ─


def test_oauth1_auth_header():
    h = P._oauth1_auth_header(
        "POST",
        "https://api.x.com/2/media/upload",
        api_key="key",
        api_secret="sec",
        token="tok",
        token_secret="tsec",
        extra_params={"media_category": "tweet_image"},
    )
    assert h.startswith("OAuth ")
    for part in ("oauth_consumer_key", "oauth_signature", "oauth_nonce", "oauth_token", "HMAC-SHA1"):
        assert part in h


@pytest.mark.asyncio
async def test_resolve_music_path_remote(tmp_path, monkeypatch):
    # missing on disk → R2 fetch to temp file
    asset = SimpleNamespace(storage_path="nope/track.mp3", storage_backend="r2", filename="track.mp3")
    db = _DB([asset])
    post = SimpleNamespace(music_asset_id=uuid.uuid4())

    class _R2:
        @staticmethod
        async def get_object(path):
            return b"r2-bytes"

    import app.services.r2_storage as r2m

    monkeypatch.setattr(r2m, "get_object", _R2.get_object)
    out = await P._resolve_music_path(post, db)
    assert out and out.endswith(".mp3")
    assert open(out, "rb").read() == b"r2-bytes"

    # fetch returns nothing → None
    monkeypatch.setattr(r2m, "get_object", AsyncMock(return_value=None))
    assert await P._resolve_music_path(post, db) is None


@pytest.mark.asyncio
async def test_x_media_alt_texts_db_error():
    ids = [uuid.uuid4(), uuid.uuid4()]
    post = SimpleNamespace(media_ids=ids)

    # db error → empty
    class _BadDB:
        async def execute(self, s):
            raise RuntimeError("down")

    assert await P._x_media_alt_texts(post, _BadDB()) == []


def test_x_oauth1_media_signer(monkeypatch):
    for k in ("TWITTER_API_KEY", "TWITTER_API_SECRET", "TWITTER_ACCESS_TOKEN", "TWITTER_ACCESS_TOKEN_SECRET"):
        monkeypatch.setattr(P._settings, k, "v")
    signer = P._x_oauth1_media_signer()
    assert signer is not None
    assert signer("POST", "https://x.com/u").startswith("OAuth ")

    monkeypatch.setattr(P._settings, "TWITTER_API_KEY", "")
    assert P._x_oauth1_media_signer() is None


@pytest.mark.asyncio
async def test_twitter_upload_media_scope_gate(tmp_path, monkeypatch):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG")
    # account without media.write and no oauth1 creds → 403 scope error
    acct = SimpleNamespace(scopes=["tweet.write"])
    monkeypatch.setattr(P, "_x_oauth1_media_signer", lambda: None)
    from app.services.twitter_api import TwitterAPIError

    with pytest.raises(TwitterAPIError) as e:
        await P._twitter_upload_media(str(img), access_token="t", account=acct)
    assert e.value.status_code == 403

    # unsupported ext
    bad = tmp_path / "x.xyz"
    bad.write_bytes(b"x")
    with pytest.raises(TwitterAPIError) as e:
        await P._twitter_upload_media(str(bad), access_token="t", account=SimpleNamespace(scopes=["media.write"]))
    assert "not supported" in str(e.value)


@pytest.mark.asyncio
async def test_twitter_upload_media_simple_and_alt(tmp_path, monkeypatch):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNGdata")
    calls = {}

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def upload_media(self, data, **kw):
            calls["simple"] = (data, kw)
            return "mid-1"

        async def set_media_alt_text(self, mid, alt):
            calls["alt"] = (mid, alt)

    monkeypatch.setattr(P, "_x_media_client", lambda *a, **kw: _Client())
    mid = await P._twitter_upload_media(str(img), access_token="t", account=SimpleNamespace(scopes=["media.write"]), alt_text="desc")
    assert mid == "mid-1"
    assert calls["alt"] == ("mid-1", "desc")


@pytest.mark.asyncio
async def test_x_refresh_token_at_publish(monkeypatch):
    # no refresh token → None
    acct = SimpleNamespace(refresh_token_enc=None)
    assert await P._refresh_oauth2_token(acct, _DB()) is None

    # happy path: rotates tokens, stamps expiry, commits
    class _TC:
        async def refresh_token(self, rt):
            return {"access_token": "new", "refresh_token": "newrt", "expires_in": 7200, "scope": "tweet.write tweet.read"}

    import app.api.auth as authmod

    monkeypatch.setattr(authmod, "twitter_client", _TC())
    monkeypatch.setattr(P, "decrypt_token", lambda t: "rt")

    acct = SimpleNamespace(refresh_token_enc=b"enc", access_token_enc=None, token_expires_at=None, scopes=[], status="expired")
    db = _DB()
    db.commit = AsyncMock()
    out = await P._refresh_oauth2_token(acct, db)
    assert out == "new"
    assert acct.status == "active" and acct.token_expires_at is not None
    assert "tweet.read" in acct.scopes
    db.commit.assert_awaited_once()

    # failure → None
    class _BadTC:
        async def refresh_token(self, rt):
            raise RuntimeError("down")

    monkeypatch.setattr(authmod, "twitter_client", _BadTC())
    assert await P._refresh_oauth2_token(SimpleNamespace(refresh_token_enc=b"enc"), _DB()) is None


# ── remaining helper tails ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_music_path_r2_and_minio(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    import app.services.minio_storage as minio
    import app.services.r2_storage as r2

    # R2 hit → temp file with ext
    monkeypatch.setattr(r2, "get_object", AsyncMock(return_value=b"mp3data"))
    a = SimpleNamespace(id=uuid.uuid4(), storage_path="s/song.mp3", filename="song.mp3", storage_backend="r2")
    out = await P._resolve_music_path(SimpleNamespace(music_asset_id=a.id), _DB(results=[a]))
    assert out.endswith(".mp3") and open(out, "rb").read() == b"mp3data"

    # MinIO hit
    monkeypatch.setattr(minio, "get_object", AsyncMock(return_value=b"wav"))
    a2 = SimpleNamespace(id=uuid.uuid4(), storage_path="b/track", filename=None, storage_backend="minio")
    out2 = await P._resolve_music_path(SimpleNamespace(music_asset_id=a2.id), _DB(results=[a2]))
    assert out2.endswith(".bin")  # no filename ext → .bin

    # fetch raises → None; empty data → None
    monkeypatch.setattr(r2, "get_object", AsyncMock(side_effect=RuntimeError("r2 down")))
    out3 = await P._resolve_music_path(SimpleNamespace(music_asset_id=a.id), _DB(results=[a]))
    assert out3 is None
    monkeypatch.setattr(r2, "get_object", AsyncMock(return_value=None))
    assert await P._resolve_music_path(SimpleNamespace(music_asset_id=a.id), _DB(results=[a])) is None


@pytest.mark.asyncio
async def test_mix_audio_ffmpeg_paths(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda x: "/usr/bin/ffmpeg")

    class Proc:
        def __init__(self, rc):
            self.returncode = rc

        async def communicate(self):
            return (b"", b"boom")

    import asyncio as aio

    async def fake_exec(*args, **kw):
        return Proc(1)

    monkeypatch.setattr(aio, "create_subprocess_exec", fake_exec)
    # ffmpeg rc!=0 → original video path
    assert await P._mix_audio_into_video("/v.mp4", "/a.mp3") == "/v.mp4"

    async def ok_exec(*args, **kw):
        return Proc(0)

    monkeypatch.setattr(aio, "create_subprocess_exec", ok_exec)
    out = await P._mix_audio_into_video("/v.mp4", "/a.mp3")
    assert out.endswith("_mixed.mp4")


def test_images_to_pdf_and_errors(tmp_path):
    p1 = tmp_path / "a.png"
    _img(str(p1), 40, 40)
    pdf = P._images_to_pdf([str(p1)], title="T")
    assert pdf[:4] == b"%PDF"
    with pytest.raises(Exception):
        P._images_to_pdf([], title="T")


def test_media_public_url_branches(monkeypatch):
    monkeypatch.setattr(P._settings, "MEDIA_PUBLIC_BASE_URL", "https://media.io/", raising=False)
    out = P._media_public_url("u/a.webp", force_jpeg=True)
    assert out == "https://media.io/api/v1/media/view?path=u/a.webp&format=jpeg"

    # no base → tunnel file → R2 fallback for relative keys
    import builtins

    real_open = builtins.open

    def no_tunnel(path, *a, **kw):
        if path == "/run/tunnel/url":
            raise OSError("no tunnel")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", no_tunnel)
    monkeypatch.setattr(P._settings, "MEDIA_PUBLIC_BASE_URL", "", raising=False)
    monkeypatch.setattr(P._settings, "R2_PUBLIC_URL", "https://r2.io", raising=False)
    assert P._media_public_url("key/img.png") == "https://r2.io/key/img.png"
    assert P._media_public_url("/abs/path.png") is None  # abs path not servable via r2
    monkeypatch.setattr(P._settings, "R2_PUBLIC_URL", "", raising=False)
    assert P._media_public_url("key/img.png") is None


def test_x_retry_at_bad_header_values():
    # Non-numeric reset headers → ValueError swallowed → None (no candidates).
    e = _XErr(429, "rate-limit", headers={"x-user-limit-24hour-reset": "abc"})
    assert P._x_retry_at(e) is None
    e2 = _XErr(429, "rate-limit", headers={"x-rate-limit-reset": "bad", "retry-after": "also-bad"})
    assert P._x_retry_at(e2) is None


# ── batch-14 tails ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_media_paths_skips_missing_storage_path(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    a = SimpleNamespace(id=1, storage_path=None, storage_backend="r2", filename="a.jpg")
    out = await P._resolve_media_paths(SimpleNamespace(media_ids=[a.id]), _DB(results=[[a]]))
    assert out == []


@pytest.mark.asyncio
async def test_resolve_media_paths_minio_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    a = SimpleNamespace(id=2, storage_path="remote/a.jpg", storage_backend="minio", filename="a.jpg")
    monkeypatch.setattr("app.services.minio_storage.get_object", AsyncMock(return_value=b"\xff\xd8\xff"))
    out = await P._resolve_media_paths(SimpleNamespace(media_ids=[a.id]), _DB(results=[[a]]))
    assert len(out) == 1 and out[0].startswith(str(tmp_path))


@pytest.mark.asyncio
async def test_resolve_media_paths_fetch_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    a = SimpleNamespace(id=3, storage_path="remote/x.jpg", storage_backend="r2", filename="x.jpg")
    monkeypatch.setattr("app.services.r2_storage.get_object", AsyncMock(side_effect=RuntimeError("down")))
    out = await P._resolve_media_paths(SimpleNamespace(media_ids=[a.id]), _DB(results=[[a]]))
    assert out == []


@pytest.mark.asyncio
async def test_resolve_media_storage_paths_empty():
    out = await P._resolve_media_storage_paths(SimpleNamespace(media_ids=[]), _DB())
    assert out == []


def test_validate_media_getsize_oserror(tmp_path, monkeypatch):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"x")

    def _raise(_p):
        raise OSError("io fail")

    import os

    monkeypatch.setattr(os.path, "getsize", _raise)
    r = P.validate_media_for_platform("twitter", [str(p)])
    assert r is not None and r.skipped is True and "unreadable" in (r.error or "").lower()


def test_validate_media_pdf_unreadable(tmp_path, monkeypatch):
    p = tmp_path / "a.pdf"
    p.write_bytes(b"%PDF-fake-header-pad")
    import builtins

    real_open = builtins.open

    def picky(path, *a, **kw):
        if str(path) == str(p):
            raise OSError("denied")
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", picky)
    r = P.validate_media_for_platform("linkedin", [str(p)])
    assert r is not None and r.skipped is True and "unreadable" in (r.error or "").lower()


def test_media_public_url_tunnel_oserror_r2_fallback(monkeypatch):
    monkeypatch.setattr(P._settings, "MEDIA_PUBLIC_BASE_URL", "")
    monkeypatch.setattr(P._settings, "R2_PUBLIC_URL", "https://r2.example.com")
    import builtins

    real_open = builtins.open

    def picky(path, *a, **kw):
        if path == "/run/tunnel/url":
            raise OSError("no tunnel")
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", picky)
    assert P._media_public_url("rel/key.jpg") == "https://r2.example.com/rel/key.jpg"


def test_sidecar_file_path_variants():
    assert P._sidecar_file_path("pics/a.jpg") == "/uploads/pics/a.jpg"
    assert P._sidecar_file_path("/abs/none.jpg") is None


def test_media_public_url_tunnel_success(monkeypatch):
    import builtins
    import io

    monkeypatch.setattr(P._settings, "MEDIA_PUBLIC_BASE_URL", "")
    real_open = builtins.open

    def picky(path, *a, **kw):
        if path == "/run/tunnel/url":
            return io.StringIO("https://tunnel.example.com\n")
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", picky)
    out = P._media_public_url("/abs/img.jpg")
    assert out and out.startswith("https://tunnel.example.com/api/v1/media/view")


def test_x_media_client_scopes_and_signer(monkeypatch):
    captured = {}

    def _ctor(**kw):
        captured.update(kw)
        return SimpleNamespace()

    monkeypatch.setattr(P, "TwitterAPIClient", _ctor)
    # media.write scope → plain OAuth2 client
    P._x_media_client("tok", SimpleNamespace(scopes=["media.write", "tweet.write"]))
    assert captured.get("media_signer") is None
    # no scope, no OAuth1 creds → still plain client
    monkeypatch.setattr(P, "_x_oauth1_media_signer", lambda: None)
    captured.clear()
    P._x_media_client("tok", SimpleNamespace(scopes=[]))
    assert captured.get("media_signer") is None
    # no scope but OAuth1 signer available → media_signer attached
    monkeypatch.setattr(P, "_x_oauth1_media_signer", lambda: "SIG")
    captured.clear()
    P._x_media_client("tok", SimpleNamespace(scopes=["tweet.write"]))
    assert captured["media_signer"] == "SIG"


def test_has_facebook_browser_session():
    assert P._has_facebook_browser_session(SimpleNamespace(meta_data={"browser_storage_state": {"x": 1}})) is True
    assert P._has_facebook_browser_session(SimpleNamespace(meta_data=None)) is False


# ── Instagram is_ai_generated detection ───────────────────────────────


@pytest.mark.asyncio
async def test_post_has_ai_media_detects_ai_source():
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[uuid.uuid4()])
    db = _DB(results=[[("upload",), ("ai-generated",)]])
    assert await P._post_has_ai_media(post, db) is True


@pytest.mark.asyncio
async def test_post_has_ai_media_clean_sources():
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[uuid.uuid4()])
    db = _DB(results=[[("upload",), ("url",)]])
    assert await P._post_has_ai_media(post, db) is False


@pytest.mark.asyncio
async def test_post_has_ai_media_no_db_or_ids():
    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[])
    assert await P._post_has_ai_media(post, None) is False
    assert await P._post_has_ai_media(post, _DB()) is False


@pytest.mark.asyncio
async def test_post_has_ai_media_db_error_is_advisory():
    class _BadDB:
        async def execute(self, stmt):
            raise RuntimeError("db down")

    post = SimpleNamespace(id=uuid.uuid4(), media_ids=[uuid.uuid4()])
    assert await P._post_has_ai_media(post, _BadDB()) is False
