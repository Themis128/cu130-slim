"""Coverage for app/worker/tasks/sidecar_landscape.py."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.worker.tasks import sidecar_landscape as SL


def _proc(rc=0, stdout="", stderr=""):
    p = MagicMock()
    p.returncode = rc
    p.stdout = stdout
    p.stderr = stderr
    return p


class TestRunAudit:
    def test_parses_result_json(self):
        payload = {"status": "ok", "deltas": ["x archived"], "note": "n1"}
        with patch(
            "subprocess.run",
            return_value=_proc(stdout=f"noise\nRESULT_JSON {json.dumps(payload)}\n"),
        ):
            rc, res = SL._run_audit()
        assert rc == 0
        assert res["status"] == "ok"
        assert res["deltas"] == ["x archived"]
        assert res["note"] == "n1"
        assert "_tail" in res

    def test_bad_json_line_falls_back(self):
        with patch("subprocess.run", return_value=_proc(rc=2, stdout="RESULT_JSON {bad\n")):
            rc, res = SL._run_audit()
        assert rc == 2
        assert res["status"] == "exit-2"
        assert res["deltas"] == []

    def test_no_result_json_uses_exit_status(self):
        with patch("subprocess.run", return_value=_proc(rc=1, stdout="", stderr="boom")):
            rc, res = SL._run_audit()
        assert res["status"] == "exit-1"
        assert "boom" in res["_tail"]


class TestPost:
    @pytest.mark.asyncio
    async def test_alert_lane(self, monkeypatch):
        alert = AsyncMock()
        digest = AsyncMock()
        import app.services.slack_notifications as SN

        monkeypatch.setattr(SN, "post_alert_to_slack", alert)
        monkeypatch.setattr(SN, "post_digest_text_to_slack", digest)
        await SL._post("hello", alert=True)
        alert.assert_awaited_once_with("hello")
        digest.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_digest_lane(self, monkeypatch):
        alert = AsyncMock()
        digest = AsyncMock()
        import app.services.slack_notifications as SN

        monkeypatch.setattr(SN, "post_alert_to_slack", alert)
        monkeypatch.setattr(SN, "post_digest_text_to_slack", digest)
        await SL._post("hello", alert=False)
        digest.assert_awaited_once_with("hello")
        alert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_post_failure_swallowed(self, monkeypatch):
        import app.services.slack_notifications as SN

        monkeypatch.setattr(
            SN, "post_alert_to_slack", AsyncMock(side_effect=RuntimeError("slack down"))
        )
        await SL._post("x", alert=True)  # must not raise


class TestTask:
    def test_clean_sweep_digest(self, monkeypatch):
        monkeypatch.setattr(
            SL, "_run_audit", lambda: (0, {"status": "ok", "deltas": [], "note": "n", "tracked": 7, "new_candidates": 0})
        )
        posted = {}

        async def fake_post(text, *, alert):
            posted["text"] = text
            posted["alert"] = alert

        import app.worker._async as A

        def run(coro):
            import asyncio

            asyncio.run(coro)

        monkeypatch.setattr(A, "run_async", run)
        monkeypatch.setattr(SL, "_post", fake_post)
        out = SL.run_sidecar_landscape_audit()
        assert out["status"] == "ok"
        assert out["deltas"] == 0
        assert posted["alert"] is False
        assert "clean sweep" in posted["text"]

    def test_deltas_alert(self, monkeypatch):
        monkeypatch.setattr(
            SL,
            "_run_audit",
            lambda: (0, {"status": "ok", "deltas": ["repo X archived"], "note": "n"}),
        )
        posted = {}

        async def fake_post(text, *, alert):
            posted["text"] = text
            posted["alert"] = alert

        import app.worker._async as A

        def run(coro):
            import asyncio

            asyncio.run(coro)

        monkeypatch.setattr(A, "run_async", run)
        monkeypatch.setattr(SL, "_post", fake_post)
        out = SL.run_sidecar_landscape_audit()
        assert out["deltas"] == 1
        assert posted["alert"] is True
        assert "repo X archived" in posted["text"]

    def test_non_ok_status_is_actionable(self, monkeypatch):
        monkeypatch.setattr(
            SL, "_run_audit", lambda: (1, {"status": "exit-1", "deltas": [], "note": None, "_tail": "tail"})
        )
        posted = {}

        async def fake_post(text, *, alert):
            posted["alert"] = alert

        import app.worker._async as A

        def run(coro):
            import asyncio

            asyncio.run(coro)

        monkeypatch.setattr(A, "run_async", run)
        monkeypatch.setattr(SL, "_post", fake_post)
        out = SL.run_sidecar_landscape_audit()
        assert out["status"] == "exit-1"
        assert posted["alert"] is True
