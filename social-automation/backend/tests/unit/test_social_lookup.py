"""Coverage for app/services/social_lookup.py + the /ops/social-lookup route."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.api.ops as OPS
import app.services.social_lookup as SL


def _user():
    return SimpleNamespace(id=uuid.uuid4())


class TestNormalize:
    def test_plain(self):
        assert SL.normalize_username("alice") == "alice"

    def test_strips_at_and_url(self):
        assert SL.normalize_username("@alice") == "alice"
        assert SL.normalize_username("https://github.com/alice/") == "alice"
        assert SL.normalize_username("instagram.com/alice?hl=en") == "alice"

    @pytest.mark.parametrize("bad", ["", "   ", "a" * 31, "ali ce", "ali/ce", "../x", "a$b"])
    def test_rejects(self, bad):
        assert SL.normalize_username(bad) is None


class TestLookup:
    @pytest.mark.asyncio
    async def test_candidates_all_platforms(self):
        r = await SL.lookup("octocat", platforms=["github", "x", "linkedin"])
        assert r["username"] == "octocat"
        assert r["mode"] == "fast"
        urls = {h["platform"]: h["url"] for h in r["hits"]}
        assert urls["github"] == "https://github.com/octocat"
        assert urls["x"] == "https://x.com/octocat"
        assert urls["linkedin"] == "https://www.linkedin.com/in/octocat/"
        assert all(h["confidence"] == "candidate" for h in r["hits"])

    @pytest.mark.asyncio
    async def test_invalid_username(self):
        r = await SL.lookup("bad name!")
        assert r["hits"] == []
        assert r["error"] == "invalid_username"

    @pytest.mark.asyncio
    async def test_unknown_platforms_reported(self):
        r = await SL.lookup("alice", platforms=["github", "myspace"])
        assert r["unknown_platforms"] == ["myspace"]
        assert [h["platform"] for h in r["hits"]] == ["github"]

    @pytest.mark.asyncio
    async def test_verify_marks_hits(self, monkeypatch):
        class _Resp:
            def __init__(self, status, body=None, text=""):
                self.status_code = status
                self._body = body or []
                self.text = text

            def json(self):
                return self._body

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

            async def aclose(self):
                pass

            async def get(self, url, **kw):
                if "api.github.com" in url:
                    return _Resp(200)
                if "gitlab.com" in url:
                    return _Resp(200, body=[{"id": 1}])
                if "dev.to" in url:
                    return _Resp(404)
                return _Resp(500)

        monkeypatch.setattr(SL.httpx, "AsyncClient", lambda **kw: _Client())
        r = await SL.lookup(
            "alice", platforms=["github", "gitlab", "devto", "x"], verify=True
        )
        conf = {h["platform"]: h["confidence"] for h in r["hits"]}
        assert conf["github"] == "verified"
        assert conf["gitlab"] == "verified"
        assert conf["devto"] == "not_found"
        assert conf["x"] == "candidate"  # unverifiable platform stays candidate
        assert r["verified"] is True
        assert set(r["not_found"]) == {"devto"}

    @pytest.mark.asyncio
    async def test_verify_transport_error_is_candidate(self, monkeypatch):
        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

            async def aclose(self):
                pass

            async def get(self, url, **kw):
                import httpx

                raise httpx.ConnectError("down")

        monkeypatch.setattr(SL.httpx, "AsyncClient", lambda **kw: _Client())
        r = await SL.lookup("alice", platforms=["github"], verify=True)
        assert r["hits"][0]["confidence"] == "candidate"


class TestEndpoint:
    @pytest.mark.asyncio
    async def test_route_calls_service(self, monkeypatch):
        fake = AsyncMock(return_value={"username": "alice", "mode": "fast", "hits": []})
        monkeypatch.setattr(SL, "lookup", fake)
        r = await OPS.social_lookup(
            username="@alice",
            platforms="github, x",
            verify=True,
            current_user=_user(),
        )
        fake.assert_awaited_once_with("@alice", platforms=["github", "x"], verify=True)
        assert r.username == "alice"


class _StubClient:
    def __init__(self, status=200, body=None, text=""):
        self._status = status
        self._body = body if body is not None else []
        self.text = text
        self.requests = []

    async def get(self, url, **kw):
        self.requests.append(url)
        r = SimpleNamespace(status_code=self._status, text=self.text)
        r.json = lambda: self._body
        return r


class TestVerifyPlatform:
    @pytest.mark.asyncio
    async def test_reddit_and_twitch_branches(self):
        import app.services.social_lookup as m

        c = _StubClient(status=200)
        assert await m._verify_platform(c, "reddit", "alice") is True
        assert "reddit.com/user/alice" in c.requests[0]

        c = _StubClient(status=404)
        assert await m._verify_platform(c, "reddit", "alice") is False

        c = _StubClient(status=200, text="12345")
        assert await m._verify_platform(c, "twitch", "alice") is True

        c = _StubClient(status=200, text="User not found")
        assert await m._verify_platform(c, "twitch", "alice") is False

        c = _StubClient(status=200, text="")
        assert await m._verify_platform(c, "twitch", "alice") is False

        c = _StubClient(status=500)
        assert await m._verify_platform(c, "twitch", "alice") is None
        assert await m._verify_platform(c, "reddit", "alice") is None

    @pytest.mark.asyncio
    async def test_unknown_platform_and_error(self):
        import httpx

        import app.services.social_lookup as m

        c = _StubClient()
        assert await m._verify_platform(c, "myspace", "alice") is None

        class _Boom:
            async def get(self, url, **kw):
                raise httpx.ConnectError("down")

        assert await m._verify_platform(_Boom(), "github", "alice") is None
