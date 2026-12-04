"""Tests for the generate_branded_video_asset_task celery task."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.worker.tasks import media as media_tasks


def _run_task(**kwargs):
    task = media_tasks.generate_branded_video_asset_task
    # bind a fake request id
    task.request.id = kwargs.pop("task_id", "task-123")
    return task.run(**kwargs)


@pytest.fixture()
def patched_env():
    class Asset:
        id = uuid.UUID("11111111-1111-1111-1111-111111111111")

    class CtxMgr:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *a):
            return False

    with (
        patch.object(media_tasks.comfyui_video, "resume_get", new=AsyncMock(return_value=None)) as rget,
        patch.object(media_tasks.comfyui_video, "resume_put", new=AsyncMock()) as rput,
        patch.object(media_tasks, "task_session", return_value=CtxMgr()),
        patch.object(media_tasks, "run_async", side_effect=lambda coro_or_fn: _drive(coro_or_fn)),
        patch.object(media_tasks, "sync_after_worker_task", return_value=None),
    ):
        yield {"rget": rget, "rput": rput, "asset": Asset()}


def _drive(coro_or_fn):
    import asyncio
    import inspect

    if inspect.iscoroutinefunction(coro_or_fn):
        coro = coro_or_fn()
    elif inspect.iscoroutine(coro_or_fn):
        coro = coro_or_fn
    elif callable(coro_or_fn):
        return coro_or_fn()
    else:
        return coro_or_fn
    return asyncio.new_event_loop().run_until_complete(coro)


def test_task_generates_and_checkpoints(patched_env):
    with patch("app.services.branded_video.generate_branded_video_asset", new=AsyncMock(return_value=patched_env["asset"])) as gen:
        out = _run_task(team_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()), prompt="a post", options={"platform": "tiktok"})
    assert out == str(patched_env["asset"].id)
    gen.assert_awaited_once()
    patched_env["rput"].assert_awaited_once()
    assert patched_env["rput"].call_args.args[1]["asset_id"] == str(patched_env["asset"].id)


def test_task_redelivery_returns_cached_asset(patched_env):
    patched_env["rget"].return_value = {"asset_id": "cached-asset", "done": True}
    with patch("app.services.branded_video.generate_branded_video_asset", new=AsyncMock(side_effect=AssertionError("must not regenerate"))):
        out = _run_task(team_id=str(uuid.uuid4()), user_id=None, prompt="p")
    assert out == "cached-asset"
    patched_env["rput"].assert_not_awaited()


def test_task_handles_no_user_id(patched_env):
    with patch("app.services.branded_video.generate_branded_video_asset", new=AsyncMock(return_value=patched_env["asset"])) as gen:
        out = _run_task(team_id=str(uuid.uuid4()), user_id=None, prompt="p", options=None)
    assert gen.call_args.kwargs["user_id"] is None
    assert out == str(patched_env["asset"].id)
