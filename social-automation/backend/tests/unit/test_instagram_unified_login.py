"""Unit tests for app.services.instagram_unified_login — Unified Login error paths.

The service module talks to Meta Graph through an injected async http
client; tests swap it for a prefix-routed fake. No network, no database.
"""

import time
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from app.api import auth
from app.core.security import verify_oauth_state
from app.services import instagram_unified_login as ul
from app.services.instagram_unified_login import UnifiedLoginError, UnifiedLoginResult

FB = "https://graph.facebook.com/v26.0"


def _settings(**kw):
    base = {
        "FACEBOOK_CLIENT_ID": "fbid",
        "FACEBOOK_CLIENT_SECRET": "fbsecret",
        "FACEBOOK_REDIRECT_URI": "https://x/cb",
        "INSTAGRAM_CONFIG_ID": "cfg123",
        "INSTAGRAM_FALLBACK_ACCOUNT_IDS": "",
    }
    base.update(kw)
    return SimpleNamespace(**base)


class _Resp:
    def __init__(self, status=200, payload=None, bad_json=False):
        self.status_code = status
        self._payload = payload
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


class _HTTP:
    """Prefix-routed fake async http client; callables receive params."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, params=None):
        self.calls.append(url)
        for prefix, resp in sorted(self.routes.items(), key=lambda item: len(item[0]), reverse=True):
            if url.startswith(prefix):
                return resp(params or {}) if callable(resp) else resp
        return _Resp(404, {"error": {"message": "not found"}})


class TestConfigAndAuthorizeUrl:
    pytestmark = pytest.mark.asyncio

    def test_unified_login_configured(self):
        assert ul.unified_login_configured(_settings()) is True
        assert ul.unified_login_configured(_settings(INSTAGRAM_CONFIG_ID="")) is False
        assert ul.unified_login_configured(_settings(FACEBOOK_CLIENT_ID=None)) is False

    def test_build_authorization_url_missing_config_raises(self):
        with pytest.raises(UnifiedLoginError, match="not configured"):
            ul.build_authorization_url(_settings(INSTAGRAM_CONFIG_ID="  "), state="s1")
        with pytest.raises(UnifiedLoginError, match="not configured"):
            ul.build_authorization_url(_settings(FACEBOOK_CLIENT_ID=""), state="s1")

    def test_build_authorization_url_success(self):
        url = ul.build_authorization_url(_settings(), state="st-1")
        assert url.startswith(ul.UNIFIED_LOGIN_DIALOG)
        assert "config_id=cfg123" in url
        assert "state=st-1" in url
        assert "override_default_response_type=true" in url
        assert "prompt=login" in url
        assert "scope=" not in url


class TestGraphJsonErrors:
    pytestmark = pytest.mark.asyncio

    async def test_non_json_response_raises(self):
        http = _HTTP({f"{FB}/me": _Resp(200, bad_json=True)})
        with pytest.raises(UnifiedLoginError, match="non-JSON"):
            await ul.get_system_user(http, access_token="t")

    async def test_graph_error_dict_raises(self):
        http = _HTTP({f"{FB}/me": _Resp(200, {"error": {"message": "bad token"}})})
        with pytest.raises(UnifiedLoginError, match="bad token"):
            await ul.get_system_user(http, access_token="t")

    async def test_4xx_without_error_body_raises(self):
        http = _HTTP({f"{FB}/me": _Resp(500, {})})
        with pytest.raises(UnifiedLoginError, match="HTTP 500"):
            await ul.get_system_user(http, access_token="t")

    async def test_non_dict_payload_raises(self):
        http = _HTTP({f"{FB}/me": _Resp(200, [1, 2, 3])})
        with pytest.raises(UnifiedLoginError, match="unexpected payload"):
            await ul.get_system_user(http, access_token="t")


class TestExchangeAndInspect:
    pytestmark = pytest.mark.asyncio

    async def test_exchange_code_missing_token_raises(self):
        http = _HTTP({f"{FB}/oauth/access_token": _Resp(200, {"token_type": "bearer"})})
        with pytest.raises(UnifiedLoginError, match="did not return an access token"):
            await ul.exchange_code(http, code="c", redirect_uri="https://x/cb", settings=_settings())

    async def test_inspect_token_invalid_raises(self):
        http = _HTTP({f"{FB}/debug_token": _Resp(200, {"data": {"is_valid": False}})})
        with pytest.raises(UnifiedLoginError, match="invalid Unified Login token"):
            await ul.inspect_access_token(http, access_token="t", settings=_settings())

    async def test_inspect_token_wrong_app_raises(self):
        http = _HTTP(
            {f"{FB}/debug_token": _Resp(200, {"data": {"is_valid": True, "app_id": "other-app"}})}
        )
        with pytest.raises(UnifiedLoginError, match="different Meta app"):
            await ul.inspect_access_token(http, access_token="t", settings=_settings())


class TestDiscovery:
    pytestmark = pytest.mark.asyncio

    async def test_assigned_accounts_paginates_and_dedupes(self):
        def paged(params):
            if params.get("after") == "cur-1":
                return _Resp(200, {"data": [{"id": "ig-1", "username": "a"}, {"id": "ig-2", "username": "b"}]})
            return _Resp(
                200,
                {
                    "data": [{"id": "ig-1", "username": "a"}],
                    "paging": {"cursors": {"after": "cur-1"}, "next": "next-page"},
                },
            )

        http = _HTTP({f"{FB}/me/assigned_instagram_accounts": paged})
        accounts = await ul.get_assigned_instagram_accounts(http, access_token="t")
        assert [a["id"] for a in accounts] == ["ig-1", "ig-2"]

    async def test_hydration_failure_becomes_warning(self):
        http = _HTTP(
            {
                f"{FB}/me/assigned_instagram_accounts": _Resp(200, {"data": [{"id": "ig-dead"}]}),
                f"{FB}/ig-dead": _Resp(400, {"error": {"message": "no access"}}),
            }
        )
        hydrated, warnings = await ul.discover_instagram_accounts(http, access_token="t", settings=_settings())
        assert hydrated == []
        assert warnings == ["could not read Instagram account ig-dead"]

    async def test_fallback_ids_probed_and_hydrated(self):
        http = _HTTP(
            {
                f"{FB}/me/assigned_instagram_accounts": _Resp(200, {"data": []}),
                f"{FB}/17890000000000001": _Resp(200, {"id": "17890000000000001", "username": "cloudless.gr"}),
            }
        )
        settings = _settings(INSTAGRAM_FALLBACK_ACCOUNT_IDS="17890000000000001, notanid")
        hydrated, warnings = await ul.discover_instagram_accounts(http, access_token="t", settings=settings)
        assert [a["username"] for a in hydrated] == ["cloudless.gr"]
        assert "assigned_instagram_accounts empty" in warnings[0]

    def test_select_account_empty_raises(self):
        with pytest.raises(UnifiedLoginError, match="no accessible Instagram accounts"):
            ul.select_instagram_account([])

    def test_select_account_preferred_username(self):
        accounts = [{"id": "1", "username": "first"}, {"id": "2", "username": "second"}]
        assert ul.select_instagram_account(accounts, preferred_username="@Second")["id"] == "2"
        assert ul.select_instagram_account(accounts, preferred_username="missing")["id"] == "1"
        assert ul.select_instagram_account(accounts)["id"] == "1"


class TestCompleteLogin:
    pytestmark = pytest.mark.asyncio

    def _routes(self, debug_data):
        return {
            f"{FB}/debug_token": _Resp(200, {"data": debug_data}),
            f"{FB}/me/assigned_instagram_accounts": _Resp(200, {"data": [{"id": "ig-1", "username": "cloudless.gr"}]}),
            f"{FB}/me": _Resp(200, {"id": "sys-1", "name": "sys user"}),
            f"{FB}/ig-1": _Resp(200, {"id": "ig-1", "username": "cloudless.gr"}),
        }

    async def test_missing_system_user_raises(self):
        debug = {"is_valid": True, "app_id": "fbid", "scopes": ["instagram_basic"]}
        http = _HTTP(self._routes(debug))
        with pytest.raises(UnifiedLoginError, match="Could not read the Meta system user"):
            await ul.complete_unified_login(
                http, code="c", redirect_uri="https://x/cb", settings=_settings(), access_token="t", system_user={}
            )

    async def test_complete_login_result_metadata(self):
        debug = {
            "is_valid": True,
            "app_id": "fbid",
            "user_id": "sys-1",
            "expires_at": 0,
            "scopes": ["instagram_basic", "instagram_manage_engagement"],
        }
        http = _HTTP(self._routes(debug))
        result = await ul.complete_unified_login(
            http, code="c", redirect_uri="https://x/cb", settings=_settings(), access_token="t"
        )
        assert result.system_user_id == "sys-1"
        assert result.selected_account["username"] == "cloudless.gr"
        assert result.expires_in is None
        meta = result.account_metadata()
        assert meta["login_type"] == "unified_login"
        assert meta["permissions_state"] == "complete"
        assert meta["assigned_instagram_accounts"] == [{"id": "ig-1", "username": "cloudless.gr"}]

    async def test_missing_basic_scope_warns(self):
        debug = {"is_valid": True, "app_id": "fbid", "user_id": "sys-1", "scopes": []}
        http = _HTTP(self._routes(debug))
        result = await ul.complete_unified_login(
            http, code="c", redirect_uri="https://x/cb", settings=_settings(), access_token="t"
        )
        assert "instagram_basic missing" in result.warnings[-1]


class TestAuthorizeEndpoint:
    pytestmark = pytest.mark.asyncio

    async def test_unified_authorize_unconfigured_400(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "")
        monkeypatch.setattr(auth.settings, "INSTAGRAM_CONFIG_ID", "")
        with pytest.raises(HTTPException) as e:
            await auth.instagram_unified_authorize(uuid.uuid4(), SimpleNamespace())
        assert e.value.status_code == 400

    async def test_unified_authorize_build_error_maps_400(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "INSTAGRAM_CONFIG_ID", "cfg123")

        def _boom(settings, *, state):
            raise UnifiedLoginError("Instagram Unified Login is not configured")

        monkeypatch.setattr(auth, "build_ig_unified_authorization_url", _boom)
        with pytest.raises(HTTPException) as e:
            await auth.instagram_unified_authorize(uuid.uuid4(), SimpleNamespace())
        assert e.value.status_code == 400
        assert "not configured" in e.value.detail

    async def test_unified_authorize_preferred_username_lands_in_state(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "INSTAGRAM_CONFIG_ID", "cfg123")
        out = await auth.instagram_unified_authorize(
            uuid.uuid4(), SimpleNamespace(), preferred_username="@Cloudless.gr"
        )
        state = parse_qs(urlsplit(out["authorization_url"]).query)["state"][0]
        payload = verify_oauth_state(state)
        assert payload["u"] == "cloudless.gr"
        assert payload["p"] == "instagram-unified"


class TestResultProperties:
    def test_expires_in_returns_remaining_seconds(self):
        result = UnifiedLoginResult(
            access_token="t",
            scopes=[],
            expires_at=int(time.time()) + 3600,
            system_user_id="sys-1",
            system_user_name="sys",
            client_business_id=None,
            assigned_accounts=[],
            selected_account={},
            config_id="cfg",
        )
        assert 3500 < result.expires_in <= 3600


class TestDiscoveryEdgeCases:
    pytestmark = pytest.mark.asyncio

    async def test_discover_skips_duplicate_and_empty_account_ids(self):
        http = _HTTP(
            {
                f"{FB}/me/assigned_instagram_accounts": _Resp(
                    200, {"data": [{"id": "ig-1"}, {"id": "ig-1"}, {"username": "noid"}]}
                ),
                f"{FB}/ig-1": _Resp(200, {"id": "ig-1", "username": "cloudless.gr"}),
            }
        )
        hydrated, _warnings = await ul.discover_instagram_accounts(http, access_token="t", settings=_settings())
        assert [a["username"] for a in hydrated] == ["cloudless.gr"]
        hydrate_hits = [c for c in http.calls if c.startswith(f"{FB}/ig-1")]
        assert len(hydrate_hits) == 1


class TestCompleteLoginEdgeCases:
    pytestmark = pytest.mark.asyncio

    async def test_exchange_code_runs_when_access_token_not_supplied(self):
        debug = {
            "is_valid": True,
            "app_id": "fbid",
            "user_id": "sys-1",
            "expires_at": 0,
            "scopes": ["instagram_basic"],
        }
        http = _HTTP(
            {
                f"{FB}/oauth/access_token": _Resp(200, {"access_token": "tok"}),
                f"{FB}/debug_token": _Resp(200, {"data": debug}),
                f"{FB}/me/assigned_instagram_accounts": _Resp(
                    200, {"data": [{"id": "ig-1", "username": "cloudless.gr"}]}
                ),
                f"{FB}/me": _Resp(200, {"id": "sys-1", "name": "sys user"}),
                f"{FB}/ig-1": _Resp(200, {"id": "ig-1", "username": "cloudless.gr"}),
            }
        )
        result = await ul.complete_unified_login(http, code="c", redirect_uri="https://x/cb", settings=_settings())
        assert result.access_token == "tok"
        assert result.system_user_id == "sys-1"


class TestFacebookTokenScopesHelper:
    pytestmark = pytest.mark.asyncio

    async def test_returns_introspected_scopes_when_debug_succeeds(self, monkeypatch):
        async def _inspect(http, *, access_token, settings):
            return {"scopes": ["instagram_basic", "instagram_manage_engagement"]}

        monkeypatch.setattr(auth, "inspect_facebook_access_token", _inspect)
        scopes, verified = await auth._facebook_token_scopes(object(), "t", ["legacy"])
        assert verified is True
        assert scopes == ["instagram_basic", "instagram_manage_engagement"]

    async def test_empty_debug_scopes_falls_back_unverified(self, monkeypatch):
        async def _inspect(http, *, access_token, settings):
            return {"scopes": []}

        monkeypatch.setattr(auth, "inspect_facebook_access_token", _inspect)
        scopes, verified = await auth._facebook_token_scopes(object(), "t", ["legacy"])
        assert scopes == ["legacy"] and verified is False
