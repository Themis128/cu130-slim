"""_LISurface coverage — bridge-first surface selection, login-wall bail,
sidecar fallback, and eval dispatch to the bridge page vs sidecar POST."""

from __future__ import annotations

import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.worker.tasks.engagement_ingest_li as E


class _Page:
    """Bridge page stub — evaluate returns bridge-style dict payloads."""

    def __init__(self, url="https://www.linkedin.com/feed/"):
        self.url = url
        self.navigate_calls = []
        self.eval_calls = []

    async def evaluate(self, expr):
        self.eval_calls.append(expr)
        if expr == "location.href":
            return {"result": self.url}
        return {"result": "r:" + expr}

    async def navigate(self, url):
        self.navigate_calls.append(url)
        self.url = url


class _Sess:
    def __init__(self, page):
        self.page = page
        self.exits = 0

    async def __aenter__(self):
        return self.page

    async def __aexit__(self, *a):
        self.exits += 1
        return False


class _BoomSess(_Sess):
    async def __aenter__(self):
        raise ConnectionError("bridge dead")


def _patch_bridge(monkeypatch, sess):
    """_try_bridge does function-level imports — feed them fake modules."""
    bb = types.ModuleType("app.services.browser_bridge")
    bb.BrowserBridgeClient = lambda *a, **k: MagicMock()
    bo = types.ModuleType("app.services.browser_orchestrator")
    bo.BrowserSession = lambda *a, **k: sess
    monkeypatch.setitem(sys.modules, "app.services.browser_bridge", bb)
    monkeypatch.setitem(sys.modules, "app.services.browser_orchestrator", bo)
    monkeypatch.setattr(
        "app.core.config.get_settings",
        lambda: MagicMock(BROWSER_BRIDGE_URL="http://bridge"),
    )


@pytest.mark.asyncio
async def test_bridge_happy_path_and_eval_dispatch(monkeypatch):
    monkeypatch.delenv("LI_SCOUT_SURFACE", raising=False)
    sess = _Sess(_Page())
    _patch_bridge(monkeypatch, sess)
    monkeypatch.setattr(E, "_sidecar_client", AsyncMock(return_value=(None, "unreachable")))
    s = E._LISurface()
    assert await s.__aenter__() is s
    assert s.surface == "bridge"
    assert s._bs is sess
    # eval dispatches to the bridge page (not the sidecar /debug/eval POST)
    assert await s.eval_body("return 1") == "r:(async()=>{return 1})()"
    assert await s.eval_expr("1+1") == "r:1+1"
    await s.__aexit__(None, None, None)
    assert sess.exits == 1


@pytest.mark.asyncio
async def test_bridge_navigates_to_feed_when_url_foreign(monkeypatch):
    page = _Page(url="chrome://newtab")
    sess = _Sess(page)
    _patch_bridge(monkeypatch, sess)
    monkeypatch.setattr(E.asyncio, "sleep", AsyncMock())
    s = E._LISurface()
    assert await s._try_bridge() == ""
    assert page.navigate_calls == ["https://www.linkedin.com/feed/"]
    assert s._bridge is page


@pytest.mark.asyncio
async def test_bridge_login_wall_bails_out(monkeypatch):
    sess = _Sess(_Page(url="https://www.linkedin.com/login"))
    _patch_bridge(monkeypatch, sess)
    s = E._LISurface()
    assert await s._try_bridge() == "login_wall"
    assert sess.exits == 1
    assert s._bridge is None


@pytest.mark.asyncio
async def test_bridge_failure_falls_back_to_sidecar(monkeypatch):
    monkeypatch.delenv("LI_SCOUT_SURFACE", raising=False)
    sess = _BoomSess(_Page())
    _patch_bridge(monkeypatch, sess)
    client = AsyncMock()
    monkeypatch.setattr(E, "_sidecar_client", AsyncMock(return_value=(client, "")))
    s = E._LISurface()
    assert await s.__aenter__() is s
    assert s.surface == "sidecar"
    assert s._c is client
    assert sess.exits == 1  # failed bridge session was cleaned up
    await s.__aexit__(None, None, None)
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_surface_raises_joined_reasons(monkeypatch):
    monkeypatch.delenv("LI_SCOUT_SURFACE", raising=False)
    _patch_bridge(monkeypatch, _BoomSess(_Page()))
    monkeypatch.setattr(E, "_sidecar_client", AsyncMock(return_value=(None, "unreachable")))
    with pytest.raises(RuntimeError, match="ConnectionError"):
        await E._LISurface().__aenter__()
