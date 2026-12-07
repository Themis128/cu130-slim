Output from command in shell a851e9:
"""Cloudless branded slideshow video — the company-voice video pipeline.

Derived from the LinkedIn Company Page media strategy (see the
``branded-video-pipeline`` skill): corporate-voice video is PIL brand-composed
slides assembled by ffmpeg — zero GPU, ~1 minute end-to-end, correct spelling
guaranteed, cloudless.gr branding baked into every frame. AI video (ComfyUI
Wan2.2) stays reserved for visual accents; the company message never depends
on a 35-minute GPU render.

This module is the in-process backend counterpart of the proven manual script
``.devin/skills/branded-video-pipeline/scripts/gen_branded_video.py`` — same
encode contract (H.264 yuv420p, silent AAC, +faststart, zoompan+xfade), same
slide composer (``compose_branded_slide``), plus the TikTok adaptations:

- vertical 9:16 output (square slides padded onto a brand-dark 1080x1920 canvas)
- ≥60s duration floor (hard owner rule for TikTok — 13 slides × 5s ≈ 65s)
- slide copy anchored on the company angles: cost savings, reliability wins,
  self-hosted vs SaaS, real engineering outcomes — real numbers only.

The publish path muxes the music bed (``_apply_music_bed`` in publishing.py),
so the render ships a silent AAC track on purpose.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import tempfile
import uuid
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.content import MediaAsset
from app.services.carousel_pipeline import compose_branded_slide
from app.services.inference import call_inference
from app.services.media_storage import save_uploaded_media
from app.services.plain_english import PLAIN_ENGLISH_RULES

logger = logging.getLogger(__name__)

# Encode contract — mirrors gen_branded_video.py / image_to_video.py.
SLIDE_SIZE = 1080  # square compose canvas
PAD_9x16 = "1080:1920:0:420:color=0x0f0f17"  # TikTok vertical canvas, brand dark
DEFAULT_SLIDE_SECONDS = 5.0
DEFAULT_FADE = 0.8
DEFAULT_FPS = 25
# TikTok hard owner rule: videos must be ≥60s. 13 slides × 5s + 0.8 fade = 65.8s.
TIKTOK_MIN_DURATION_S = 60.0
TIKTOK_DEFAULT_SLIDES = 13

# Motifs whose built-in stat cards are invented metrics when chart_data is
# empty (the branded-video-pipeline skill's documented trap). Force-safe.
_RISKY_MOTIFS = {"servers", "pricing", "rocket"}
_SAFE_MOTIFS = {"cover", "chat", "stat", "calendar", "cta", "compare"}


def tiktok_slide_count(slide_seconds: float = DEFAULT_SLIDE_SECONDS, fade: float = DEFAULT_FADE) -> int:
    """Slides needed so slide_seconds*n + fade ≥ 60s (the TikTok floor)."""
    n = TIKTOK_DEFAULT_SLIDES
    while slide_seconds * n + fade < TIKTOK_MIN_DURATION_S + 2.0:
        n += 1
    return n


async def build_slide_spec(
    topic: str,
    content: str,
    *,
    db: AsyncSession | None,
    team_id,
    num_slides: int | None = None,
    platform: str = "tiktok",
) -> dict:
    """LLM-build the slide spec for a branded video from the post copy.

    Company-anchored by construction: the angles are the LinkedIn Company
    Page corporate-value set (cost savings, reliability, self-hosted vs SaaS,
    real engineering outcomes), the numbers must come from the source copy,
    and the final slide carries the funnel CTA.
    """
    n = num_slides or tiktok_slide_count()  # target count for the LLM prompt
    prompt = f"""Turn this post copy into a {n}-slide vertical video storyboard for cloudless.gr TikTok.

SOURCE COPY:
\"\"\"
{(content or topic)[:2500]}
\"\"\"

ANGLE (mandatory): corporate value — cloud/server cost savings, reliability wins,
self-hosted vs SaaS comparisons, real engineering outcomes. Write for the TikTok
#TechTok audience: a small-business owner or dev scrolling the FYP.

SLIDE RULES:
- Slide 1 (cover): the HOOK — max 8 words, the scroll-stopper. Number or pain question.
- narration (REQUIRED per slide): the exact spoken line for the voiceover —
  conversational, 8-25 words, plain English, different wording from the on-screen
  title (the voice ADDS to the slide, never reads it). Slide 1 narration speaks the
  hook keyword in the first 2 seconds. No hashtags, no URLs except the final CTA slide
  which says the domain once. TikTok is sound-ON: the narration carries the story.
- One clear idea per slide, plain English. Max 10 words per title.
- body: max 80 chars, one concrete detail — never a restatement of the title.
- highlight: a real number or very short phrase from the SOURCE COPY (or null).
- REAL NUMBERS ONLY: never invent a statistic. If the copy has no number for a
  slide, use a qualitative highlight instead. No "85% reduction" style filler.
- slide_type: cover (first), content (middle), stat (when a real number exists), cta (last).
- The LAST slide is the CTA: title = the action, highlight = cloudless.gr/contact or
  social.cloudless.gr/pricing — whichever the source copy points at.
- UNIQUENESS: no two slides share the same idea. No filler.
- motif: pick from cover/chat/stat/calendar/cta/compare — NEVER servers/pricing/rocket
  unless you also supply chart_data with real numbers from the copy.
- chart_data: optional. stat slides → {{"value": "<real number>", "label": "<what it means>"}};
  compare slides → {{"items": [{{"label": "Before", "value": "..."}}, {{"label": "After", "value": "..."}}]}};
  calendar slides → {{"heading": "...", "steps": [{{"when": "...", "what": "..."}}]}}.

{PLAIN_ENGLISH_RULES}

Return JSON only:
- slides: array of exactly {n} objects with title, body, highlight, slide_type, motif, chart_data"""

    schema = {
        "type": "object",
        "properties": {
            "slides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "highlight": {"type": ["string", "null"]},
                        "slide_type": {"type": "string"},
                        "motif": {"type": "string"},
                        "chart_data": {"type": ["object", "null"]},
                        "narration": {"type": "string"},
                    },
                    "required": ["title", "body", "slide_type", "narration"],
                },
            },
        },
        "required": ["slides"],
    }
    try:
        spec = await call_inference(
            prompt,
            provider_name="dmr",
            db=db,
            team_id=team_id,
            schema=schema,
            allow_fallback=True,
            platform=platform,
        )
    except Exception as exc:  # noqa: BLE001
        # Long structured outputs are the known fragile class (truncated JSON
        # on the CF fallback). The platform's own remediation: smaller slide
        # count. One retry at 8 slides, then give up — the render never
        # proceeds on garbage.
        logger.warning("[branded-video] slide spec gen failed (%s) — retrying at 8 slides", str(exc)[:120])
        retry_prompt = prompt.replace(f"{n}-slide", "8-slide").replace(f"exactly {n}", "exactly 8")
        spec = await call_inference(
            retry_prompt,
            provider_name="dmr",
            db=db,
            team_id=team_id,
            schema=schema,
            allow_fallback=True,
            platform=platform,
        )
    # DMR/CF structured output is shape-unstable: the model may return the
    # slides array bare, wrapped in {"slides": [...]}, or inside an
    # unexpected single-key envelope. Normalize all of them to a list.
    slides: list = []
    if isinstance(spec, list):
        slides = spec
    elif isinstance(spec, dict):
        cand = spec.get("slides")
        slides = cand if isinstance(cand, list) else next(
            (v for v in spec.values() if isinstance(v, list)), []
        )
    # Spell-correct before render — pixels can't be fixed afterwards.
    from app.services.media_spellcheck import correct_text

    cleaned = []
    for slide in slides[: max(n, 3)]:
        if not isinstance(slide, dict) or not (slide.get("title") or "").strip():
            continue
        # Invented-metric guard: risky motif without chart_data → force-safe motif.
        motif = (slide.get("motif") or "").strip().lower()
        if motif in _RISKY_MOTIFS and not slide.get("chart_data"):
            slide["motif"] = "stat" if slide.get("slide_type") == "stat" else "chat"
        elif motif and motif not in _SAFE_MOTIFS and motif not in _RISKY_MOTIFS:
            slide.pop("motif", None)  # unknown motif — let the composer pick by position
        for field in ("title", "body", "highlight"):
            if slide.get(field):
                slide[field] = await correct_text(slide[field])
        # narration is spoken, not rendered — spellcheck would reword the
        # conversational script into written English, so it stays untouched.
        cleaned.append(slide)
    if len(cleaned) < 4:
        raise ValueError(f"slide spec too thin ({len(cleaned)} usable slides)")
    return {"slides": cleaned}


def render_slide_pngs(slides: list[dict], workdir: Path) -> list[Path]:
    """Render the spec to PNGs with the PIL brand composer (no GPU)."""
    import app.services.carousel_pipeline as _cp

    # WorkSans lacks Greek/Cyrillic glyphs → DejaVu for non-ASCII copy
    # (same fix gen_branded_video.py applies inside the container).
    if any(ord(c) > 127 for c in json.dumps(slides, ensure_ascii=False)):
        dj = "/usr/share/fonts/truetype/dejavu/"
        if Path(dj).exists():
            _cp._FONT_FILES["bold"] = dj + "DejaVuSans-Bold.ttf"
            _cp._FONT_FILES["semibold"] = dj + "DejaVuSans.ttf"
            _cp._FONT_FILES["regular"] = dj + "DejaVuSans.ttf"
    pngs: list[Path] = []
    for i, s in enumerate(slides):
        img = compose_branded_slide(
            None,
            index=i,
            total=len(slides),
            slide_type=s.get("slide_type", "content"),
            title=s.get("title", ""),
            body=s.get("body", ""),
            highlight=s.get("highlight"),
            motif=s.get("motif"),
            chart_data=s.get("chart_data"),
        )
        p = workdir / f"slide_{i:02d}.png"
        img.save(p)
        pngs.append(p)
    return pngs


def _ass_ts(seconds: float) -> str:
    cs = int(round((seconds - int(seconds)) * 100))
    s = int(seconds)
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}.{cs:02d}"


def _build_ass(captions: list[tuple[float, float, str]], pad: str) -> str:
    """Word-group captions as ASS. Groups of ≤4 words per cue — the TikTok
    subtitle rhythm. Bottom-center on the vertical canvas's lower padding band."""
    w = int(pad.split(":")[0]) if pad else 1080
    font = max(48, int(w * 0.055))
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: " + str(w) + "\nPlayResY: " + (pad.split(":")[1] if pad else "1080") + "\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,DejaVu Sans,{font},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,"
        f"1,0,0,0,100,100,0,0,1,{max(3, font // 12)},0,2,40,40,{font * 2},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for start, end, text in captions:
        safe = (text or "").replace("\n", " ").replace(",", "\u060c" if False else "،").strip()
        # commas are structural in ASS — swap for a lookalike Arabic comma; braces stripped
        safe = safe.replace("{", "").replace("}", "")
        if safe:
            lines.append(f"Dialogue: 0,{_ass_ts(start)},{_ass_ts(end)},Cap,,0,0,0,,{safe}")
    return header + "\n".join(lines) + "\n"


def assemble_slideshow(
    pngs: list[Path],
    out_path: Path,
    *,
    slide_seconds: float = DEFAULT_SLIDE_SECONDS,
    durations: list[float] | None = None,
    narration: list[Path | None] | None = None,
    fade: float = DEFAULT_FADE,
    fps: int = DEFAULT_FPS,
    size: int = SLIDE_SIZE,
    pad: str | None = PAD_9x16,
    captions: list[tuple[float, float, str]] | None = None,
) -> Path:
    """ffmpeg zoompan+xfade slideshow — same encode contract as the proven script.

    Runs locally: the media worker image ships ffmpeg. Two audio modes:

    - ``narration`` given (per-slide wav paths, None entries = silence): the
      voiceover track — each slide's narration padded with silence to exactly
      its display window, concatenated in order. The publish path ducks the
      music bed under it downstream.
    - otherwise a silent AAC track (platforms want a stream present).

    ``durations`` overrides uniform ``slide_seconds`` for audio-driven timing:
    slide i displays for durations[i] seconds. xfade offsets are the cumulative
    sums, so the math degenerates to the uniform case when all entries match.
    """
    n = len(pngs)
    if n < 2:
        raise ValueError("slideshow needs >= 2 slides")
    if durations is None:
        durations = [slide_seconds] * n
    if len(durations) != n:
        raise ValueError("durations must match slide count")
    narration = narration or [None] * n
    if len(narration) != n:
        raise ValueError("narration list must match slide count")

    # Single-frame inputs, NO -loop: zoompan expands each still to its frame
    # count by design; looping the input would multiply frame counts.
    inputs: list[str] = []
    for p in pngs:
        inputs += ["-i", str(p)]
    # wav inputs follow the png inputs; track slide idx -> ffmpeg input index.
    wav_index: dict[int, int] = {}
    order = 0
    for i, wav in enumerate(narration):
        if wav is not None:
            wav_index[i] = n + order
            order += 1
            inputs += ["-i", str(wav)]

    fc: list[str] = []
    prev = "v0"
    cumulative = 0.0
    for i in range(n):
        per = durations[i] + fade
        frames = max(1, int(per * fps))
        fc.append(
            f"[{i}:v]scale={size * 2}:{size * 2},zoompan="
            f"z='min(1+0.0012*on,1.14)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={frames}:s={size}x{size}:fps={fps},format=yuv420p[v{i}]"
        )
    for i in range(1, n):
        cumulative += durations[i - 1]
        out_tag = "vout" if i == n - 1 else f"x{i}"
        fc.append(f"[{prev}][v{i}]xfade=transition=fade:duration={fade}:offset={cumulative:.2f}[{out_tag}]")
        prev = out_tag
    total = sum(durations) + fade

    has_voice = bool(wav_index)
    if has_voice:
        # Per-slide narration padded with silence to exactly the slide window,
        # concatenated in window order; final pad covers the closing fade tail.
        audio_parts: list[str] = []
        for i in range(n):
            tag = f"a{i}"
            if i in wav_index:
                fc.append(f"[{wav_index[i]}:a]aresample=44100,aformat=channel_layouts=stereo,apad,atrim=0:{durations[i]:.2f}[{tag}]")
            else:
                fc.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{durations[i]:.2f}[{tag}]")
            audio_parts.append(f"[{tag}]")
        fc.append("".join(audio_parts) + f"concat=n={n}:v=0:a=1[avoice]")
        fc.append(f"[avoice]apad,atrim=0:{total:.2f}[aout]")
    else:
        fc.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{total:.2f}[aout]")

    raw = out_path.with_suffix(".raw.mp4") if pad else out_path
    cmd = (
        ["ffmpeg", "-y"]
        + inputs
        + [
            "-filter_complex",
            ";".join(fc),
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            "-t",
            f"{total:.2f}",
            str(raw),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg assemble failed: {(proc.stderr or '')[-800:]}")
    if pad:
        vf = f"pad={pad}"
        if captions:
            # TikTok sound-on style: burned word-group captions, bottom-center,
            # chunky bold white with a dark outline. Written as ASS because
            # drawtext-per-word filtergraphs explode combinatorially.
            ass = out_path.with_suffix(".ass")
            ass.write_text(_build_ass(captions, pad), encoding="utf-8")
            vf += f",subtitles={ass.name}:fontsdir=/usr/share/fonts"
        pcmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(raw),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        pproc = subprocess.run(pcmd, capture_output=True, text=True, timeout=300, cwd=out_path.parent)
        if pproc.returncode != 0:
            raise RuntimeError(f"ffmpeg pad failed: {(pproc.stderr or '')[-800:]}")
        raw.unlink(missing_ok=True)
    return out_path


def _caption_cues(word_times: list[list[dict] | None], durations: list[float], group: int = 4) -> list[tuple[float, float, str]]:
    """Offset per-slide word timestamps by each slide's window start and
    group into ≤4-word cues — the sound-on TikTok caption rhythm."""
    cues: list[tuple[float, float, str]] = []
    window_start = 0.0
    for words, dur in zip(word_times, durations, strict=False):
        if words:
            for g in range(0, len(words), group):
                chunk = words[g : g + group]
                start = window_start + chunk[0]["start"]
                end = window_start + chunk[-1]["end"]
                # never let a cue overrun the slide window
                end = min(end, window_start + dur)
                if end > start:
                    cues.append((start, end, " ".join(w["word"] for w in chunk)))
        window_start += dur
    return cues


def probe_video(path: Path) -> dict:
    """ffprobe QA — codec/pixfmt/duration/dims. Raises on spec violation."""
    proc = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {(proc.stderr or '')[-300:]}")
    probe = json.loads(proc.stdout or "{}")
    vs = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), None)
    if not vs:
        raise RuntimeError("ffprobe: no video stream")
    fmt = probe.get("format") or {}
    num, den = (int(x) for x in (vs.get("avg_frame_rate") or "0/1").split("/"))
    info = {
        "duration": float(fmt.get("duration") or 0),
        "bytes": int(fmt.get("size") or 0),
        "codec": vs.get("codec_name"),
        "width": vs.get("width"),
        "height": vs.get("height"),
        "fps": num / den if den else 0.0,
        "pix_fmt": vs.get("pix_fmt"),
    }
    problems = []
    if info["codec"] != "h264":
        problems.append(f"codec {info['codec']}")
    if info["pix_fmt"] != "yuv420p":
        problems.append(f"pix_fmt {info['pix_fmt']}")
    if not (360 <= (info["width"] or 0) <= 4096 and 360 <= (info["height"] or 0) <= 4096):
        problems.append(f"dims {info['width']}x{info['height']}")
    if info["fps"] > 30.5:
        problems.append(f"fps {info['fps']:.1f}")
    if problems:
        raise RuntimeError("video spec QA failed: " + ", ".join(problems))
    return info


async def generate_branded_video_asset(
    db: AsyncSession,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID | None,
    prompt: str,
    content: str | None = None,
    options: dict | None = None,
) -> MediaAsset:
    """Full chain: copy → slide spec → PNGs → vertical MP4 → MediaAsset.

    ``prompt`` is the post instruction/topic; ``content`` the generated post
    copy the slides must stay faithful to. Returns the persisted MediaAsset.
    """
    options = options or {}
    platform = options.get("platform") or "tiktok"
    vertical = platform == "tiktok" or bool(options.get("vertical"))
    slide_seconds = float(options.get("slide_seconds") or DEFAULT_SLIDE_SECONDS)
    fade = float(options.get("fade") or DEFAULT_FADE)
    fps = int(options.get("fps") or DEFAULT_FPS)

    num_slides = options.get("num_slides")
    if not num_slides:
        # TikTok vertical must clear the 60s owner floor; landscape/square
        # company video follows the LinkedIn 15-30s sweet spot (5-6 slides).
        num_slides = tiktok_slide_count(slide_seconds, fade) if vertical else 6

    spec = await build_slide_spec(
        prompt,
        content or prompt,
        db=db,
        team_id=team_id,
        num_slides=num_slides,
        platform=platform,
    )
    slides = spec["slides"]
    if vertical:
        # Adaptive pace: however many genuine slides the copy yielded, stretch
        # or compress per-slide time so the total ALWAYS clears the 60s floor
        # (never filler slides — duplication is forbidden). Floor of 4s per
        # slide — faster gets unreadable; no upper cap because the 60s owner
        # rule is hard and a long Ken Burns slide beats a rejected video.
        slide_seconds = max(4.0, (TIKTOK_MIN_DURATION_S + 2.0 - fade) / len(slides))

    # Narration: TikTok is sound-ON — the voiceover is the story carrier and
    # the slide text is the visual anchor. Kokoro runs on CPU (zero GPU
    # contention); when the local TTS is unavailable the video degrades to the
    # silent path instead of failing. Narration can be disabled per-call.
    narration_on = bool(options.get("narration", True))

    def _render() -> tuple[bytes, dict, bool]:
        with tempfile.TemporaryDirectory(prefix="bv_") as td:
            workdir = Path(td)
            pngs = render_slide_pngs(slides, workdir)
            out = workdir / "out.mp4"

            narration_paths: list[Path | None] = [None] * len(slides)
            durations: list[float] | None = None
            voiced = False
            word_times: list[list[dict] | None] = [None] * len(slides)
            if narration_on:
                from app.services import tts

                if tts.available():
                    pad_tail = 0.6  # breathing room after each spoken line
                    durations = []
                    for i, s in enumerate(slides):
                        line = (s.get("narration") or "").strip()
                        wav = workdir / f"voice_{i:02d}.wav"
                        timed = tts.synthesize_timed(line, wav) if line else None
                        if timed:
                            secs, words = timed
                            narration_paths[i] = wav
                            durations.append(secs + pad_tail)
                            word_times[i] = words
                        else:
                            durations.append(slide_seconds)
                    voiced = any(p is not None for p in narration_paths)
                else:
                    logger.info("[branded-video] TTS unavailable — silent render")

            if voiced and durations is not None:
                if vertical:
                    # Audio-driven timing must still clear the 60s owner floor:
                    # distribute the shortfall as even silence padding — natural
                    # breathing room between spoken segments, never filler slides.
                    total = sum(durations) + fade
                    shortfall = (TIKTOK_MIN_DURATION_S + 2.0) - total
                    if shortfall > 0:
                        extra = shortfall / len(durations)
                        durations = [d + extra for d in durations]
                captions = _caption_cues(word_times, durations)
                assemble_slideshow(
                    pngs,
                    out,
                    durations=durations,
                    narration=narration_paths,
                    fade=fade,
                    fps=fps,
                    pad=PAD_9x16 if vertical else None,
                    captions=captions or None,
                )
            else:
                assemble_slideshow(
                    pngs,
                    out,
                    slide_seconds=slide_seconds,
                    fade=fade,
                    fps=fps,
                    pad=PAD_9x16 if vertical else None,
                )
            info = probe_video(out)
            return out.read_bytes(), info, voiced

    data, info, voiced = await asyncio.to_thread(_render)
    duration = info["duration"]
    if vertical and duration < TIKTOK_MIN_DURATION_S:
        raise RuntimeError(f"branded video too short for TikTok: {duration:.1f}s < {TIKTOK_MIN_DURATION_S}s")

    asset = await save_uploaded_media(
        db,
        team_id=team_id,
        user_id=user_id,
        original_filename=f"branded-video-{uuid.uuid4().hex[:8]}.mp4",
        content=data,
        mime_type="video/mp4",
        alt_text=options.get("alt_text") or f"Cloudless branded video: {prompt[:120]}",
        tags=options.get("tags") or ["branded-video", "slideshow", platform],
        width=info["width"],
        height=info["height"],
    )
    asset.source = "branded-slideshow"
    asset.generation_prompt = prompt[:2000]
    asset.duration_seconds = int(round(duration))
    meta = dict(asset.meta_data or {})
    meta["video_pipeline"] = "branded-slideshow"
    meta["narrated"] = voiced
    meta["slide_count"] = len(slides)
    meta["probe"] = info
    asset.meta_data = meta
    await db.commit()
    logger.info(
        "[branded-video] asset %s: %d slides, %.1fs, %dx%d, %.2fMB",
        asset.id,
        len(slides),
        duration,
        info["width"],
        info["height"],
        info["bytes"] / 1e6,
    )
    return asset


Exit code: 0

`| head -40` was parsed out (40 of 628 total lines shown).