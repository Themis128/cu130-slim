"""Tests for app/services/tts.py — Kokoro narration layer.

All synthesis is mocked at the kokoro_onnx boundary; the wav writing runs
for real through the stdlib wave module.
"""

from __future__ import annotations

import sys
import types
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from app.services import tts


@pytest.fixture(autouse=True)
def reset_kokoro_state(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_kokoro", None)
    monkeypatch.setattr(tts, "_kokoro_failed", False)
    monkeypatch.setattr(tts, "TTS_CACHE_DIR", str(tmp_path / "ttscache"))
    yield


def _fake_kokoro_module(samples=None, rate=24000, create_raises=None, init_raises=None):
    mod = types.ModuleType("kokoro_onnx")

    class Kokoro:
        def __init__(self, *a):
            if init_raises:
                raise init_raises

        def create(self, text, voice=None, speed=None, lang=None):
            if create_raises:
                raise create_raises
            return (samples if samples is not None else np.zeros(rate, dtype=np.float32)), rate

    mod.Kokoro = Kokoro
    return mod


def test_models_present_false_when_missing(tmp_path):
    assert tts.models_present() is False


def test_models_present_true_when_files_large_enough():
    c = tts._cache()
    c.mkdir(parents=True)
    for name in tts._MODEL_FILES:
        (c / name).write_bytes(b"x" * 1_500_000)
    assert tts.models_present() is True
    # undersized file doesn't count
    (c / "voices-v1.0.bin").write_bytes(b"tiny")
    assert tts.models_present() is False


def test_ensure_models_shortcircuits_when_present():
    c = tts._cache()
    c.mkdir(parents=True)
    for name in tts._MODEL_FILES:
        (c / name).write_bytes(b"x" * 1_500_000)
    with patch.object(tts.urllib.request, "urlretrieve", side_effect=AssertionError("must not download")):
        assert tts.ensure_models() is True


def test_ensure_models_downloads_and_renames():
    def fake_retrieve(url, dest):
        Path(dest).write_bytes(b"x" * 1_500_000)

    with patch.object(tts.urllib.request, "urlretrieve", side_effect=fake_retrieve):
        assert tts.ensure_models() is True
    assert not list(tts._cache().glob("*.part"))


def test_ensure_models_failure_returns_false():
    with patch.object(tts.urllib.request, "urlretrieve", side_effect=OSError("network down")):
        assert tts.ensure_models() is False


def test_espeak_ok_binary_and_fallback():
    with patch.object(tts.shutil, "which", return_value="/usr/bin/espeak-ng"):
        assert tts._espeak_ok() is True
    # sys.modules value None forces ImportError on import regardless of
    # whether espeakng_loader is really installed in the test env
    with patch.object(tts.shutil, "which", return_value=None), patch.dict(sys.modules, {"espeakng_loader": None}):
        assert tts._espeak_ok() is False


def test_available_false_without_espeak():
    with patch.object(tts.shutil, "which", return_value=None), patch.dict(sys.modules, {"espeakng_loader": None}):
        assert tts.available() is False


def test_get_kokoro_success_and_cache():
    mod = _fake_kokoro_module()
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        ko = tts._get_kokoro()
        assert ko is not None
        assert tts._get_kokoro() is ko  # cached singleton


def test_get_kokoro_init_failure_throttles_but_retries():
    """No permanent latch: a transient init failure must not silence the
    worker forever. Immediate retry is throttled; after TTS_INIT_RETRY_S
    the init is attempted again."""
    if hasattr(tts._get_kokoro, "_last_fail"):
        delattr(tts._get_kokoro, "_last_fail")
    mod = _fake_kokoro_module(init_raises=RuntimeError("bad onnx"))
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        assert tts._get_kokoro() is None
        first_mark = tts._get_kokoro._last_fail
        assert tts._get_kokoro() is None  # throttled — no new attempt
        assert tts._get_kokoro._last_fail == first_mark
        # simulate the retry window elapsing
        tts._get_kokoro._last_fail = first_mark - tts.TTS_INIT_RETRY_S - 1
        assert tts._get_kokoro() is None  # retried, failed again, re-throttled
        assert tts._get_kokoro._last_fail > first_mark


def test_synthesize_empty_text_returns_none(tmp_path):
    assert tts.synthesize_to_file("   ", tmp_path / "o.wav") is None
    assert tts.synthesize_to_file("", tmp_path / "o.wav") is None


def test_synthesize_no_kokoro_returns_none(tmp_path):
    mod = _fake_kokoro_module(init_raises=RuntimeError("nope"))
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        assert tts.synthesize_to_file("hello world", tmp_path / "o.wav") is None


def test_synthesize_writes_valid_wav(tmp_path):
    rate = 24000
    samples = (np.sin(np.linspace(0, 6.28, rate)) * 0.5).astype(np.float32)
    mod = _fake_kokoro_module(samples=samples, rate=rate)
    out = tmp_path / "voice.wav"
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        secs = tts.synthesize_to_file("hello world", out)
    assert secs == pytest.approx(1.0, abs=0.01)
    with wave.open(str(out), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == rate
        assert w.getnframes() == rate


def test_synthesize_empty_samples_returns_none(tmp_path):
    mod = _fake_kokoro_module(samples=np.array([], dtype=np.float32))
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        assert tts.synthesize_to_file("hello", tmp_path / "o.wav") is None


def test_synthesize_exception_returns_none(tmp_path):
    mod = _fake_kokoro_module(create_raises=RuntimeError("inference exploded"))
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        assert tts.synthesize_to_file("hello", tmp_path / "o.wav") is None


def test_espeak_ok_via_loader_module():
    mod = types.ModuleType("espeakng_loader")
    with patch.object(tts.shutil, "which", return_value=None), patch.dict(sys.modules, {"espeakng_loader": mod}):
        assert tts._espeak_ok() is True


def test_available_true_when_all_present():
    c = tts._cache()
    c.mkdir(parents=True)
    for name in tts._MODEL_FILES:
        (c / name).write_bytes(b"x" * 1_500_000)
    kokoro_mod = types.ModuleType("kokoro_onnx")
    ort_mod = types.ModuleType("onnxruntime")
    with patch.object(tts.shutil, "which", return_value="/usr/bin/espeak-ng"), patch.dict(sys.modules, {"kokoro_onnx": kokoro_mod, "onnxruntime": ort_mod}):
        assert tts.available() is True


def test_available_false_without_onnxruntime():
    kokoro_mod = types.ModuleType("kokoro_onnx")
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __import__

    def fake_import(name, *a, **kw):
        if name == "onnxruntime":
            raise ImportError("no ort")
        return real_import(name, *a, **kw)

    with (
        patch.object(tts.shutil, "which", return_value="/usr/bin/espeak-ng"),
        patch.dict(sys.modules, {"kokoro_onnx": kokoro_mod}),
        patch("builtins.__import__", side_effect=fake_import),
    ):
        assert tts.available() is False


def test_synthesize_timed_returns_word_times(tmp_path):
    class T:
        def __init__(self, s, e):
            self.start = s
            self.end = e
            self.phoneme = "x"

    rate = 24000
    samples = np.zeros(rate, dtype=np.float32)
    mod = types.ModuleType("kokoro_onnx")

    class Kokoro:
        def __init__(self, *a):
            pass

        def create_timed(self, text, voice=None, speed=None, lang=None):
            # phoneme span 0.1 → 1.1s
            return samples, rate, [T(0.1, 0.6), T(0.6, 1.1)]

    mod.Kokoro = Kokoro
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        r = tts.synthesize_timed("hello big world", tmp_path / "o.wav")
    assert r is not None
    secs, words = r
    assert secs == pytest.approx(1.0, abs=0.01)
    assert len(words) == 3
    assert words[0]["start"] == pytest.approx(0.1, abs=0.01)
    assert words[-1]["end"] == pytest.approx(1.1, abs=0.01)
    # proportional shares: "big" shorter span than "hello"
    assert (words[1]["end"] - words[1]["start"]) < (words[0]["end"] - words[0]["start"])


def test_synthesize_timed_failures(tmp_path):
    assert tts.synthesize_timed("", tmp_path / "o.wav") is None
    mod = _fake_kokoro_module(init_raises=RuntimeError("no"))
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        assert tts.synthesize_timed("hi", tmp_path / "o.wav") is None
    bad = types.ModuleType("kokoro_onnx")

    class Kokoro:
        def __init__(self, *a):
            pass

        def create_timed(self, *a, **kw):
            raise RuntimeError("boom")

    bad.Kokoro = Kokoro
    if hasattr(tts._get_kokoro, "_last_fail"):
        delattr(tts._get_kokoro, "_last_fail")
    with patch.dict(sys.modules, {"kokoro_onnx": bad}):
        assert tts.synthesize_timed("hi", tmp_path / "o.wav") is None


def test_synthesize_timed_empty_samples_returns_none(tmp_path):
    mod = types.ModuleType("kokoro_onnx")

    class Kokoro:
        def __init__(self, *a):
            pass

        def create_timed(self, *a, **kw):
            return np.array([], dtype=np.float32), 24000, []

    mod.Kokoro = Kokoro
    if hasattr(tts._get_kokoro, "_last_fail"):
        delattr(tts._get_kokoro, "_last_fail")
    with patch.dict(sys.modules, {"kokoro_onnx": mod}):
        assert tts.synthesize_timed("hello", tmp_path / "o.wav") is None
