"""Focused unit tests for scripts/instagram_reauth.py lane selection."""

import importlib.util
from pathlib import Path


def _load(monkeypatch):
    path = Path(__file__).parents[2] / "scripts" / "instagram_reauth.py"
    spec = importlib.util.spec_from_file_location("instagram_reauth_script_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reauth_defaults_to_legacy_onboarding(monkeypatch):
    module = _load(monkeypatch)
    monkeypatch.delenv("INSTAGRAM_CONFIG_ID", raising=False)
    assert module._authorize_path() == module.LEGACY_AUTHORIZE_PATH
    assert not module._using_unified_login()


def test_reauth_prefers_unified_when_configured(monkeypatch):
    module = _load(monkeypatch)
    monkeypatch.setenv("INSTAGRAM_CONFIG_ID", "cfg123")
    assert module._authorize_path() == module.UNIFIED_AUTHORIZE_PATH
    assert module._using_unified_login()


def test_invoke_callback_uses_facebook_callback_path(monkeypatch):
    module = _load(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return {}

    monkeypatch.setattr(module, "_get", fake_get)
    assert module._invoke_callback("http://localhost:8083/api/v1/auth/oauth/facebook/callback?code=c&state=s")
    assert calls == [f"{module.API}{module.CALLBACK_PATH}?code=c&state=s"]


def test_graph_probe_base_routes_login_types(monkeypatch):
    module = _load(monkeypatch)
    assert module._graph_probe_base("tok", "unified_login") == "https://graph.facebook.com/v26.0"
    assert module._graph_probe_base("tok", "fb_onboarding") == "https://graph.facebook.com/v26.0"
    assert module._graph_probe_base("tok", "business_login") == "https://graph.instagram.com/v26.0"
    assert module._graph_probe_base("EAA-token", None) == "https://graph.facebook.com/v26.0"
    assert module._graph_probe_base("IG-token", None) == "https://graph.instagram.com/v26.0"


def test_meta_dict_accepts_dict_and_json_text(monkeypatch):
    module = _load(monkeypatch)
    assert module._meta_dict({"login_type": "unified_login"})["login_type"] == "unified_login"
    assert module._meta_dict('{"login_type":"business_login"}')["login_type"] == "business_login"
    assert module._meta_dict("not-json") == {}
    assert module._meta_dict(None) == {}
