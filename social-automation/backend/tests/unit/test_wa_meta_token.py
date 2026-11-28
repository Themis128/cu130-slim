"""wa_meta_token._live_token — TOK:-prefix parsing hardening.

The skill script lives outside the backend tree, so it is loaded by path.
subprocess.run is mocked; STATE/REPO are redirected to tmp_path so no real
docker call or state file is touched.
"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPT = _REPO_ROOT / ".cursor" / "skills" / "whatsapp-ops" / "scripts" / "wa_meta_token.py"


def _load():
    spec = importlib.util.spec_from_file_location("wa_meta_token", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mod(tmp_path, monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "STATE", str(tmp_path / "state" / "token.txt"))
    monkeypatch.setattr(m, "REPO", str(tmp_path))  # _env_token finds no .env
    return m


def _run_stub(monkeypatch, mod, *, returncode=0, stdout="", stderr=""):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    return calls


def test_live_token_caches_and_returns(mod, tmp_path, monkeypatch):
    _run_stub(monkeypatch, mod, stdout="noise\nTOK:abc123\n")
    assert mod._live_token() == "abc123"
    state = Path(mod.STATE)
    assert state.read_text() == "abc123"
    assert oct(state.stat().st_mode & 0o777) == "0o600"


def test_live_token_empty_tok_value_not_cached(mod, tmp_path, monkeypatch):
    _run_stub(monkeypatch, mod, stdout="TOK:\n")
    assert mod._live_token() == ""
    assert not Path(mod.STATE).exists()


def test_live_token_traceback_output_rejected(mod, tmp_path, monkeypatch):
    _run_stub(
        monkeypatch,
        mod,
        stdout='Traceback (most recent call last):\n  File "x", line 1\nRuntimeError: boom\n',
    )
    assert mod._live_token() == ""
    assert not Path(mod.STATE).exists()


def test_live_token_rejects_nonzero_rc_and_dirty_values(mod, tmp_path, monkeypatch):
    # non-zero rc: even a TOK: line is not trusted
    _run_stub(monkeypatch, mod, returncode=1, stdout="TOK:abc123\n")
    assert mod._live_token() == ""
    assert not Path(mod.STATE).exists()

    # whitespace / error-looking TOK values are rejected
    for bad in ("TOK:has space\n", "TOK:Traceback\n", "TOK:Error: nope\n"):
        _run_stub(monkeypatch, mod, stdout=bad)
        assert mod._live_token() == ""
        assert not Path(mod.STATE).exists()


def test_live_token_no_tok_prefix_fallback_removed(mod, tmp_path, monkeypatch):
    # last-line fallback must not resurrect arbitrary stdout as a token
    _run_stub(monkeypatch, mod, stdout="some random output\nabc123\n")
    assert mod._live_token() == ""
    assert not Path(mod.STATE).exists()
