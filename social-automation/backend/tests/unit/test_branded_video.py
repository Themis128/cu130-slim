"""Tests for app/services/branded_video.py — the company-voice video pipeline.

Covers the TikTok duration-floor math, the invented-metric motif guard,
slide-spec cleaning, and the ffmpeg command construction. The heavy render
path (PIL/ffmpeg) is exercised only where the binaries exist.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.services import branded_video as bv


def test_tiktok_slide_count_clears_60s_floor():
    n = bv.tiktok_slide_count()
    total = bv.DEFAULT_SLIDE_SECONDS * n + bv.DEFAULT_FADE
    assert total >= bv.TIKTOK_MIN_DURATION_S + 2.0
    assert n >= 13


def test_tiktok_slide_count_shorter_slides_need_more():
    n = bv.tiktok_slide_count(slide_seconds=3.0, fade=0.8)
    assert 3.0 * n + 0.8 >= bv.TIKTOK_MIN_DURATION_S + 2.0
    assert n >= 21


@pytest.mark.asyncio
async def test_build_slide_spec_forces_safe_motif_without_chart_data():
    """servers/pricing/rocket without chart_data render invented metrics —
    the guard must rewrite them to a safe motif."""
    fake = {
        "slides": [
            {"title": "Hook", "body": "b", "slide_type": "cover", "motif": "servers", "chart_data": None},
            {"title": "Point", "body": "b", "slide_type": "content", "motif": "pricing", "chart_data": None},
            {"title": "Real stat", "body": "b", "slide_type": "stat", "motif": "servers",
             "chart_data": {"value": "10ms", "label": "session poll"}},  # chart_data present — kept
            {"title": "CTA", "body": "b", "slide_type": "cta", "motif": "nonsense", "chart_data": None},
        ]
    }
    with patch.object(bv, "call_inference", new=AsyncMock(return_value=fake)), \
         patch("app.services.media_spellcheck.correct_text", new=AsyncMock(side_effect=lambda t: t)):
        spec = await bv.build_slide_spec("topic", "copy", db=None, team_id=None, num_slides=4)
    slides = spec["slides"]
    assert slides[0]["motif"] == "chat"   # risky + no chart_data → safe
    assert slides[1]["motif"] == "chat"
    assert slides[2]["motif"] == "servers"  # risky WITH chart_data → allowed
    assert "motif" not in slides[3]  # unknown motif dropped → composer picks


def test_adaptive_slide_pace_math():
    """The vertical duration floor is met by stretching per-slide time, never
    by filler slides: max(4, (60+2 - fade)/n) seconds per slide — no upper
    cap, the 60s owner rule is hard."""
    fade = bv.DEFAULT_FADE
    for n in (4, 8, 13, 20):
        pace = max(4.0, (bv.TIKTOK_MIN_DURATION_S + 2.0 - fade) / n)
        assert pace * n + fade >= bv.TIKTOK_MIN_DURATION_S
    # 13 genuine slides → ~4.7s pace
    assert abs((bv.TIKTOK_MIN_DURATION_S + 2.0 - fade) / 13 - 4.68) < 0.1


@pytest.mark.asyncio
async def test_build_slide_spec_rejects_thin_output():
    with patch.object(bv, "call_inference", new=AsyncMock(return_value={"slides": [{"title": "", "body": "x"}]})), \
         patch("app.services.media_spellcheck.correct_text", new=AsyncMock(side_effect=lambda t: t)):
        with pytest.raises(ValueError, match="too thin"):
            await bv.build_slide_spec("topic", "copy", db=None, team_id=None, num_slides=13)


def test_assemble_requires_two_slides(tmp_path: Path):
    with pytest.raises(ValueError):
        bv.assemble_slideshow([tmp_path / "one.png"], tmp_path / "out.mp4")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on host")
def test_assemble_slideshow_produces_valid_vertical_video(tmp_path: Path):
    pytest.importorskip("PIL")
    from PIL import Image

    pngs = []
    for i in range(3):
        p = tmp_path / f"slide_{i:02d}.png"
        Image.new("RGB", (1080, 1080), (15, 15, 23)).save(p)
        pngs.append(p)
    out = tmp_path / "out.mp4"
    bv.assemble_slideshow(pngs, out, slide_seconds=1.0, fade=0.4, pad=bv.PAD_9x16)
    info = bv.probe_video(out)
    assert info["codec"] == "h264"
    assert info["pix_fmt"] == "yuv420p"
    assert (info["width"], info["height"]) == (1080, 1920)
    assert info["duration"] == pytest.approx(3 * 1.0 + 0.4, abs=1.0)


def test_xfade_offsets_are_cumulative_sums(tmp_path: Path):
    """With variable per-slide durations, xfade offsets must be the cumulative
    sums of the preceding windows — the audio-driven timeline depends on it."""
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd

        class R:
            returncode = 0
            stderr = ""

        # fake the outputs the function expects
        (tmp_path / "out.raw.mp4").write_bytes(b"x")
        return R()

    pngs = []
    for i in range(3):
        p = tmp_path / f"slide_{i:02d}.png"
        p.write_bytes(b"png")
        pngs.append(p)
    with patch.object(bv.subprocess, "run", side_effect=fake_run):
        bv.assemble_slideshow(pngs, tmp_path / "out.mp4", durations=[5.0, 7.5, 4.0], pad=None)
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "offset=5.00" in fc         # first transition after slide 0's window
    assert "offset=12.50" in fc        # second after 5.0+7.5
    # total = 5+7.5+4+fade — output -t must match
    t_idx = captured["cmd"].index("-t")
    assert abs(float(captured["cmd"][t_idx + 1]) - (16.5 + bv.DEFAULT_FADE)) < 0.01


def test_narration_filtergraph_pads_each_line_to_window(tmp_path: Path):
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd

        class R:
            returncode = 0
            stderr = ""

        (tmp_path / "out.raw.mp4").write_bytes(b"x")
        return R()

    pngs = []
    for i in range(2):
        p = tmp_path / f"slide_{i:02d}.png"
        p.write_bytes(b"png")
        pngs.append(p)
    wav = tmp_path / "voice_00.wav"
    wav.write_bytes(b"wav")
    with patch.object(bv.subprocess, "run", side_effect=fake_run):
        bv.assemble_slideshow(pngs, tmp_path / "out.mp4", durations=[6.0, 5.0],
                              narration=[wav, None], pad=None)
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "aresample=44100" in fc and "concat=n=2" in fc
    assert "atrim=0:6.00" in fc  # narration padded to slide window
    assert "[aout]" in fc
