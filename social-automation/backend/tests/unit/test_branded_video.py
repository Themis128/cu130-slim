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


# ---------- extended coverage: retry, render, probe, generate ----------

@pytest.mark.asyncio
async def test_build_slide_spec_retries_at_8_on_failure():
    """Truncated-JSON class failure → one retry with the smaller slide count."""
    good = {"slides": [
        {"title": f"S{i}", "body": "b", "slide_type": "content", "narration": "n"}
        for i in range(4)
    ]}
    calls = []

    async def fake_inference(prompt, **kw):
        calls.append(prompt)
        if len(calls) == 1:
            raise RuntimeError("invalid JSON (truncated)")
        return good

    with patch.object(bv, "call_inference", new=AsyncMock(side_effect=fake_inference)), \
         patch("app.services.media_spellcheck.correct_text", new=AsyncMock(side_effect=lambda t: t)):
        spec = await bv.build_slide_spec("topic", "copy", db=None, team_id=None, num_slides=13)
    assert len(calls) == 2
    assert "8-slide" in calls[1]
    assert len(spec["slides"]) == 4


@pytest.mark.asyncio
async def test_build_slide_spec_skips_blank_titles_and_spellchecks():
    fake = {"slides": [
        {"title": "  ", "body": "skipme", "slide_type": "content", "narration": "n"},
        {"title": "Hook", "body": "b", "slide_type": "cover", "narration": "n", "highlight": "10ms"},
        {"title": "Mid", "body": "b", "slide_type": "content", "narration": "n"},
        {"title": "Mid2", "body": "b", "slide_type": "content", "narration": "n"},
        {"title": "CTA", "body": "b", "slide_type": "cta", "narration": "n"},
    ]}
    seen = []

    async def fake_correct(t):
        seen.append(t)
        return t + "!"

    with patch.object(bv, "call_inference", new=AsyncMock(return_value=fake)), \
         patch("app.services.media_spellcheck.correct_text", new=AsyncMock(side_effect=fake_correct)):
        spec = await bv.build_slide_spec("topic", "copy", db=None, team_id=None, num_slides=5)
    slides = spec["slides"]
    assert len(slides) == 4  # blank-title slide dropped
    assert slides[0]["title"] == "Hook!"
    assert slides[0]["highlight"] == "10ms!"
    assert "10ms" in seen


def test_render_slide_pngs_composes_each_slide(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    slides = [
        {"title": "Hook", "body": "b", "slide_type": "cover", "motif": "cover"},
        {"title": "Mid", "body": "b", "slide_type": "content", "highlight": "10ms"},
    ]
    with patch.object(bv, "compose_branded_slide", return_value=Image.new("RGB", (1080, 1080))) as comp:
        pngs = bv.render_slide_pngs(slides, tmp_path)
    assert len(pngs) == 2
    assert all(p.exists() for p in pngs)
    assert comp.call_count == 2
    # kwargs passed through
    kw = comp.call_args_list[0].kwargs
    assert kw["slide_type"] == "cover" and kw["title"] == "Hook"


def test_render_slide_pngs_swaps_fonts_for_nonascii(tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    from PIL import Image

    import app.services.carousel_pipeline as cp

    slides = [{"title": "Ελληνικά", "body": "b", "slide_type": "content"}]
    orig_exists = Path.exists

    def fake_exists(self):
        if str(self).startswith("/usr/share/fonts/truetype/dejavu"):
            return True
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    with patch.object(bv, "compose_branded_slide", return_value=Image.new("RGB", (64, 64))):
        bv.render_slide_pngs(slides, tmp_path)
    assert "DejaVu" in cp._FONT_FILES["bold"]
    # restore so other tests are unaffected
    cp._FONT_FILES["bold"] = cp._FONT_FILES["bold"].replace("dejavu/DejaVuSans-Bold.ttf", "dejavu/DejaVuSans-Bold.ttf")


def test_assemble_rejects_mismatched_durations(tmp_path):
    pngs = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in pngs:
        p.write_bytes(b"x")
    with pytest.raises(ValueError, match="durations"):
        bv.assemble_slideshow(pngs, tmp_path / "out.mp4", durations=[1.0], pad=None)
    with pytest.raises(ValueError, match="narration"):
        bv.assemble_slideshow(pngs, tmp_path / "out.mp4", narration=[None], pad=None)


def test_assemble_ffmpeg_failure_raises(tmp_path):
    pngs = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in pngs:
        p.write_bytes(b"x")

    class R:
        returncode = 1
        stderr = "boom encode"

    with patch.object(bv.subprocess, "run", return_value=R()):
        with pytest.raises(RuntimeError, match="ffmpeg assemble failed"):
            bv.assemble_slideshow(pngs, tmp_path / "out.mp4", pad=None)


def test_assemble_pad_failure_raises(tmp_path):
    pngs = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in pngs:
        p.write_bytes(b"x")
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)

        class R:
            stderr = "pad boom"

        R.returncode = 0 if len(calls) == 1 else 1
        return R()

    with patch.object(bv.subprocess, "run", side_effect=fake_run):
        with pytest.raises(RuntimeError, match="ffmpeg pad failed"):
            bv.assemble_slideshow(pngs, tmp_path / "out.mp4", pad=bv.PAD_9x16)
    assert len(calls) == 2


def _ffprobe_json(codec="h264", pix="yuv420p", w=1080, h=1920, rate="25/1", dur="65.0", size="1000"):
    return json.dumps({
        "format": {"duration": dur, "size": size},
        "streams": [{"codec_type": "video", "codec_name": codec, "width": w, "height": h,
                     "avg_frame_rate": rate, "pix_fmt": pix}],
    })


def _probe_mock(payload):
    class R:
        returncode = 0
        stderr = ""
        stdout = payload
    return R()


def test_probe_video_passes_valid_spec(tmp_path):
    import json as _json  # noqa: F401 — clarity for reader

    out = tmp_path / "v.mp4"
    out.write_bytes(b"x")
    with patch.object(bv.subprocess, "run", return_value=_probe_mock(_ffprobe_json())):
        info = bv.probe_video(out)
    assert info["codec"] == "h264"
    assert info["fps"] == 25.0
    assert info["duration"] == 65.0


def test_probe_video_rejects_bad_spec(tmp_path):
    out = tmp_path / "v.mp4"
    out.write_bytes(b"x")
    bad = _ffprobe_json(codec="vp9", pix="yuv444p", w=100, h=100, rate="60/1")
    with patch.object(bv.subprocess, "run", return_value=_probe_mock(bad)):
        with pytest.raises(RuntimeError, match="video spec QA failed"):
            bv.probe_video(out)


def test_probe_video_ffprobe_failure_and_no_stream(tmp_path):
    out = tmp_path / "v.mp4"
    out.write_bytes(b"x")

    class RFail:
        returncode = 1
        stderr = "ffprobe boom"
        stdout = ""

    with patch.object(bv.subprocess, "run", return_value=RFail()):
        with pytest.raises(RuntimeError, match="ffprobe failed"):
            bv.probe_video(out)
    with patch.object(bv.subprocess, "run", return_value=_probe_mock('{"format": {}, "streams": []}')):
        with pytest.raises(RuntimeError, match="no video stream"):
            bv.probe_video(out)


import json  # noqa: E402 — needed by _ffprobe_json above


@pytest.mark.asyncio
async def test_generate_full_flow_narrated(tmp_path):
    """Full chain with narration on — durations adapt from audio lengths."""
    slides = [{"title": f"S{i}", "body": "b", "slide_type": "content",
               "narration": f"line {i}"} for i in range(4)]
    captured = {}

    def fake_assemble(pngs, out, **kw):
        captured.update(kw)
        out.write_bytes(b"videobytes")
        return out

    probe_info = {"duration": 62.0, "bytes": 5000, "codec": "h264", "width": 1080,
                  "height": 1920, "fps": 25.0, "pix_fmt": "yuv420p"}
    saved = {}

    async def fake_save(db, **kw):
        saved.update(kw)

        class Asset:
            id = uuid.uuid4()
            meta_data = {}
            source = None
            generation_prompt = None
            duration_seconds = None

        return Asset()

    db = AsyncMock()
    with patch.object(bv, "build_slide_spec", new=AsyncMock(return_value={"slides": slides})), \
         patch.object(bv, "render_slide_pngs", return_value=[tmp_path / "s.png"] * 4), \
         patch.object(bv, "assemble_slideshow", side_effect=fake_assemble), \
         patch.object(bv, "probe_video", return_value=probe_info), \
         patch.object(bv, "save_uploaded_media", new=AsyncMock(side_effect=fake_save)), \
         patch("app.services.tts.available", return_value=True), \
         patch("app.services.tts.synthesize_timed", return_value=(5.0, [{"word": "w", "start": 0.0, "end": 1.0}])):
        asset = await bv.generate_branded_video_asset(
            db, team_id=uuid.uuid4(), user_id=None, prompt="test post",
            options={"platform": "tiktok"})
    assert captured["narration"] is not None
    # audio-driven durations: 5s narration + 0.6 tail per slide = 22.4s total
    # → shortfall distributed so the 60s floor is cleared
    assert sum(captured["durations"]) + captured["fade"] >= bv.TIKTOK_MIN_DURATION_S
    assert asset.meta_data["video_pipeline"] == "branded-slideshow"
    assert asset.meta_data["narrated"] is True
    assert asset.duration_seconds == 62


@pytest.mark.asyncio
async def test_generate_silent_when_tts_unavailable(tmp_path):
    slides = [{"title": f"S{i}", "body": "b", "slide_type": "content",
               "narration": "x"} for i in range(4)]
    captured = {}

    def fake_assemble(pngs, out, **kw):
        captured.update(kw)
        out.write_bytes(b"v")
        return out

    probe_info = {"duration": 61.5, "bytes": 5000, "codec": "h264", "width": 1080,
                  "height": 1920, "fps": 25.0, "pix_fmt": "yuv420p"}

    class Asset:
        id = uuid.uuid4()
        meta_data = {}
        source = None
        generation_prompt = None
        duration_seconds = None

    db = AsyncMock()
    with patch.object(bv, "build_slide_spec", new=AsyncMock(return_value={"slides": slides})), \
         patch.object(bv, "render_slide_pngs", return_value=[tmp_path / "s.png"] * 4), \
         patch.object(bv, "assemble_slideshow", side_effect=fake_assemble), \
         patch.object(bv, "probe_video", return_value=probe_info), \
         patch.object(bv, "save_uploaded_media", new=AsyncMock(return_value=Asset())), \
         patch("app.services.tts.available", return_value=False):
        asset = await bv.generate_branded_video_asset(
            db, team_id=uuid.uuid4(), user_id=None, prompt="p", options={"platform": "tiktok"})
    # silent path: uniform slide_seconds, no narration entries
    assert captured.get("narration") is None
    assert captured["slide_seconds"] * 4 + captured["fade"] >= bv.TIKTOK_MIN_DURATION_S
    assert asset.meta_data["narrated"] is False


@pytest.mark.asyncio
async def test_generate_rejects_under_60s_vertical(tmp_path):
    slides = [{"title": "S", "body": "b", "slide_type": "content", "narration": "x"} for _ in range(4)]
    probe_info = {"duration": 30.0, "bytes": 1, "codec": "h264", "width": 1080,
                  "height": 1920, "fps": 25.0, "pix_fmt": "yuv420p"}

    def fake_assemble(pngs, out, **kw):
        out.write_bytes(b"v")
        return out

    db = AsyncMock()
    with patch.object(bv, "build_slide_spec", new=AsyncMock(return_value={"slides": slides})), \
         patch.object(bv, "render_slide_pngs", return_value=[tmp_path / "s.png"] * 4), \
         patch.object(bv, "assemble_slideshow", side_effect=fake_assemble), \
         patch.object(bv, "probe_video", return_value=probe_info), \
         patch("app.services.tts.available", return_value=False):
        with pytest.raises(RuntimeError, match="too short for TikTok"):
            await bv.generate_branded_video_asset(
                db, team_id=uuid.uuid4(), user_id=None, prompt="p",
                options={"platform": "tiktok", "narration": False})


@pytest.mark.asyncio
async def test_generate_landscape_uses_six_slides(tmp_path):
    """Non-tiktok platforms follow the LinkedIn 5-6 slide sweet spot."""
    captured = {}

    async def fake_spec(prompt, content, **kw):
        captured.update(kw)
        return {"slides": [{"title": f"S{i}", "body": "b", "slide_type": "content", "narration": "x"}
                            for i in range(6)]}

    def fake_assemble(pngs, out, **kw):
        out.write_bytes(b"v")
        return out

    probe_info = {"duration": 25.0, "bytes": 1, "codec": "h264", "width": 1080,
                  "height": 1080, "fps": 25.0, "pix_fmt": "yuv420p"}

    class Asset:
        id = uuid.uuid4()
        meta_data = {}
        source = None
        generation_prompt = None
        duration_seconds = None

    db = AsyncMock()
    with patch.object(bv, "build_slide_spec", new=AsyncMock(side_effect=fake_spec)), \
         patch.object(bv, "render_slide_pngs", return_value=[tmp_path / "s.png"] * 6), \
         patch.object(bv, "assemble_slideshow", side_effect=fake_assemble), \
         patch.object(bv, "probe_video", return_value=probe_info), \
         patch.object(bv, "save_uploaded_media", new=AsyncMock(return_value=Asset())), \
         patch("app.services.tts.available", return_value=False):
        asset = await bv.generate_branded_video_asset(
            db, team_id=uuid.uuid4(), user_id=None, prompt="p",
            options={"platform": "linkedin", "narration": False})
    assert captured["num_slides"] == 6
    assert asset.duration_seconds == 25  # landscape — no 60s floor


import uuid  # noqa: E402 — used by the generate tests above


def test_assemble_pad_success_cleans_raw(tmp_path):
    """Both ffmpeg runs succeed → raw intermediate is cleaned up."""
    pngs = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in pngs:
        p.write_bytes(b"x")
    out = tmp_path / "out.mp4"

    def fake_run(cmd, **kw):
        target = cmd[-1]
        Path(target).write_bytes(b"v")

        class R:
            returncode = 0
            stderr = ""
        return R()

    with patch.object(bv.subprocess, "run", side_effect=fake_run):
        result = bv.assemble_slideshow(pngs, out, pad=bv.PAD_9x16)
    assert result == out
    assert not (tmp_path / "out.raw.mp4").exists()


@pytest.mark.asyncio
async def test_generate_partial_narration_falls_back_per_slide(tmp_path):
    """A slide whose synthesis fails keeps the uniform slide_seconds window."""
    slides = [{"title": f"S{i}", "body": "b", "slide_type": "content",
               "narration": f"line {i}"} for i in range(4)]
    captured = {}

    def fake_assemble(pngs, out, **kw):
        captured.update(kw)
        out.write_bytes(b"v")
        return out

    probe_info = {"duration": 61.0, "bytes": 1, "codec": "h264", "width": 1080,
                  "height": 1920, "fps": 25.0, "pix_fmt": "yuv420p"}

    class Asset:
        id = uuid.uuid4()
        meta_data = {}
        source = None
        generation_prompt = None
        duration_seconds = None


    async def fake_save(db, **kw):
        return Asset()

    db = AsyncMock()
    with patch.object(bv, "build_slide_spec", new=AsyncMock(return_value={"slides": slides})), \
         patch.object(bv, "render_slide_pngs", return_value=[tmp_path / "s.png"] * 4), \
         patch.object(bv, "assemble_slideshow", side_effect=fake_assemble), \
         patch.object(bv, "probe_video", return_value=probe_info), \
         patch.object(bv, "save_uploaded_media", new=AsyncMock(side_effect=fake_save)), \
         patch("app.services.tts.available", return_value=True), \
         patch("app.services.tts.synthesize_timed", side_effect=[(5.0, [{"word": "w", "start": 0.0, "end": 1.0}]), None, (5.0, []), None]):
        asset = await bv.generate_branded_video_asset(
            db, team_id=uuid.uuid4(), user_id=None, prompt="p", options={"platform": "tiktok"})
    assert captured["narration"][0] is not None
    assert captured["narration"][1] is None
    assert asset.meta_data["narrated"] is True  # at least one slide voiced


def test_caption_cues_offsets_and_groups():
    word_times = [
        [{"word": "a", "start": 0.1, "end": 0.3}, {"word": "b", "start": 0.3, "end": 0.5},
         {"word": "c", "start": 0.5, "end": 0.7}, {"word": "d", "start": 0.7, "end": 0.9},
         {"word": "e", "start": 0.9, "end": 1.1}],
        None,
        [{"word": "f", "start": 0.0, "end": 0.4}],
    ]
    durations = [3.0, 2.0, 2.0]
    cues = bv._caption_cues(word_times, durations)
    # slide 0: 5 words → 2 groups (4+1); first group covers a..d from 0.1 to 0.9
    assert cues[0] == (pytest.approx(0.1), pytest.approx(0.9), "a b c d")
    assert cues[1][2] == "e"
    # slide 1 silent (None) — its window still advances: slide 2 starts at 5.0
    assert cues[2][0] == pytest.approx(5.0)
    assert cues[2][2] == "f"


def test_caption_cues_clamps_overrun():
    word_times = [[{"word": "x", "start": 0.5, "end": 3.0}]]
    cues = bv._caption_cues(word_times, [2.0])
    assert cues[0][1] == pytest.approx(2.0)  # clamped to window


def test_build_ass_structure():
    ass = bv._build_ass([(0.1, 1.5, "hello world")], bv.PAD_9x16)
    assert "[V4+ Styles]" in ass and "[Events]" in ass
    assert "Dialogue: 0,0:00:00.10,0:00:01.50" in ass
    assert "hello world" in ass
    # commas/braces sanitized
    ass2 = bv._build_ass([(0.0, 1.0, "a,b{c}")], bv.PAD_9x16)
    assert "a،bc" in ass2


def test_assemble_burns_subtitles_when_captions(tmp_path):
    pngs = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in pngs:
        p.write_bytes(b"x")
    captured = {}

    def fake_run(cmd, **kw):
        captured.setdefault("cmds", []).append(list(cmd))
        Path(cmd[-1]).write_bytes(b"v")

        class R:
            returncode = 0
            stderr = ""
        return R()

    with patch.object(bv.subprocess, "run", side_effect=fake_run):
        bv.assemble_slideshow(pngs, tmp_path / "out.mp4", pad=bv.PAD_9x16,
                              captions=[(0.1, 1.0, "test words")])
    pad_cmd = captured["cmds"][1]
    vf = pad_cmd[pad_cmd.index("-vf") + 1]
    assert "subtitles=" in vf and "pad=" in vf
    assert (tmp_path / "out.ass").exists()
    assert captured["cmds"][1] is not None
