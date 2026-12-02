"""Instagram API with Unified Login helpers.

Meta's Unified Login flow uses Facebook Login for Business with a
``config_id`` instead of a legacy OAuth ``scope`` list. The consent screen
returns an authorization code; exchanging it yields a Business Integration
System User access token. That token's ``/me`` is the system user, so
Instagram assets must be discovered through ``me/assigned_instagram_accounts``
rather than the Facebook Page surfaces used by the legacy onboarding flow.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from app.services.meta_graph import facebook_graph_url

UNIFIED_LOGIN_DIALOG = "https://www.facebook.com/dialog/oauth"
ENGAGEMENT_PERMISSION = "instagram_manage_engagement"


class UnifiedLoginError(RuntimeError):
    """A Meta Unified Login response is missing or invalid."""


@dataclass(slots=True)
class UnifiedLoginResult:
    access_token: str
    scopes: list[str]
    expires_at: int
    system_user_id: str
    system_user_name: str
    client_business_id: str | None
    assigned_accounts: list[dict[str, Any]]
    selected_account: dict[str, Any]
    config_id: str
    warnings: list[str] = field(default_factory=list)

    @property
    def expires_in(self) -> int | None:
        if not self.expires_at:
            return None
        return max(0, int(self.expires_at) - int(time.time()))

    def account_metadata(self) -> dict[str, Any]:
        return {
            "login_type": "unified_login",
            "token_kind": "business_integration_system_user",
            "config_id": self.config_id,
            "client_business_id": self.client_business_id,
            "system_user_id": self.system_user_id,
            "system_user_name": self.system_user_name,
            "scopes_verified": True,
            "permissions_state": (
                "complete" if ENGAGEMENT_PERMISSION in self.scopes else f"missing_{ENGAGEMENT_PERMISSION}"
            ),
            "assigned_instagram_accounts": [
                {"id": str(a.get("id") or ""), "username": a.get("username") or ""}
                for a in self.assigned_accounts
                if a.get("id")
            ],
            "unified_login_warnings": self.warnings,
        }


def _setting(settings: Any, name: str, default: str = "") -> str:
    return str(getattr(settings, name, default) or "").strip()


def unified_login_configured(settings: Any) -> bool:
    return bool(_setting(settings, "INSTAGRAM_CONFIG_ID") and _setting(settings, "FACEBOOK_CLIENT_ID"))


def build_authorization_url(settings: Any, *, state: str) -> str:
    """Build the Facebook Login for Business dialog URL.

    ``override_default_response_type=true`` is required for system-user token
    configurations: it makes the explicit ``response_type=code`` win over the
    configuration's implicit-grant default. ``prompt=login`` keeps both the
    Instagram and Facebook credential choices visible instead of silently
    continuing as an already logged-in Facebook profile.
    """
    client_id = _setting(settings, "FACEBOOK_CLIENT_ID")
    config_id = _setting(settings, "INSTAGRAM_CONFIG_ID")
    redirect_uri = _setting(settings, "FACEBOOK_REDIRECT_URI")
    if not client_id or not config_id:
        raise UnifiedLoginError("Instagram Unified Login is not configured")
    query = urlencode(
        {
            "client_id": client_id,
            "config_id": config_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "override_default_response_type": "true",
            "display": "popup",
            "prompt": "login",
            "state": state,
        }
    )
    return f"{UNIFIED_LOGIN_DIALOG}?{query}"


async def _graph_json(http: Any, path_or_url: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
    url = path_or_url if path_or_url.startswith("http") else facebook_graph_url(path_or_url)
    resp = await http.get(url, params={k: v for k, v in (params or {}).items() if v is not None})
    try:
        data = resp.json()
    except ValueError as exc:
        raise UnifiedLoginError(f"Meta Graph returned non-JSON (HTTP {resp.status_code})") from exc
    error = data.get("error") if isinstance(data, dict) else None
    if resp.status_code >= 400 or error:
        message = (error or {}).get("message") or f"Meta Graph API error (HTTP {resp.status_code})"
        raise UnifiedLoginError(str(message)[:400])
    if not isinstance(data, dict):
        raise UnifiedLoginError("Meta Graph returned an unexpected payload")
    return data


async def exchange_code(http: Any, *, code: str, redirect_uri: str, settings: Any) -> str:
    payload = await _graph_json(
        http,
        "oauth/access_token",
        params={
            "client_id": _setting(settings, "FACEBOOK_CLIENT_ID"),
            "client_secret": _setting(settings, "FACEBOOK_CLIENT_SECRET"),
            "redirect_uri": redirect_uri,
            "code": code,
        },
    )
    token = str(payload.get("access_token") or "")
    if not token:
        raise UnifiedLoginError("Meta did not return an access token")
    return token


async def inspect_access_token(http: Any, *, access_token: str, settings: Any) -> dict[str, Any]:
    app_id = _setting(settings, "FACEBOOK_CLIENT_ID")
    app_secret = _setting(settings, "FACEBOOK_CLIENT_SECRET")
    payload = await _graph_json(
        http,
        "debug_token",
        params={"input_token": access_token, "access_token": f"{app_id}|{app_secret}"},
    )
    data = payload.get("data") or {}
    if not data.get("is_valid"):
        raise UnifiedLoginError("Meta returned an invalid Unified Login token")
    if app_id and str(data.get("app_id") or "") != app_id:
        raise UnifiedLoginError("Unified Login token belongs to a different Meta app")
    return data


async def get_system_user(http: Any, *, access_token: str) -> dict[str, Any]:
    return await _graph_json(
        http,
        "me",
        params={"fields": "id,name,client_business_id", "access_token": access_token},
    )


async def get_assigned_instagram_accounts(http: Any, *, access_token: str) -> list[dict[str, Any]]:
    accounts: list[dict[str, Any]] = []
    seen: set[str] = set()
    after: str | None = None
    while True:
        payload = await _graph_json(
            http,
            "me/assigned_instagram_accounts",
            params={
                "fields": "id,username",
                "limit": 100,
                "after": after,
                "access_token": access_token,
            },
        )
        for account in payload.get("data") or []:
            account_id = str(account.get("id") or "")
            if account_id and account_id not in seen:
                seen.add(account_id)
                accounts.append(account)
        after = ((payload.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (payload.get("paging") or {}).get("next"):
            break
    return accounts


async def hydrate_instagram_account(http: Any, *, access_token: str, account_id: str) -> dict[str, Any]:
    return await _graph_json(
        http,
        str(account_id),
        params={
            "fields": "id,username,name,profile_picture_url",
            "access_token": access_token,
        },
    )


async def discover_instagram_accounts(http: Any, *, access_token: str, settings: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Discover assigned IG accounts, with the same-portfolio fallback probe.

    Meta can leave ``assigned_instagram_accounts`` empty when the app and the
    Instagram asset are in the same business portfolio. In that case the token
    may still read explicitly configured account ids; probing them is read-only
    and failures simply mean the token cannot access that asset.
    """
    warnings: list[str] = []
    assigned = await get_assigned_instagram_accounts(http, access_token=access_token)
    if not assigned:
        fallback_ids = [
            part.strip()
            for part in _setting(settings, "INSTAGRAM_FALLBACK_ACCOUNT_IDS").split(",")
            if part.strip().isdigit()
        ]
        for account_id in fallback_ids:
            assigned.append({"id": account_id})
        if fallback_ids:
            warnings.append("assigned_instagram_accounts empty; probed configured fallback account ids")

    hydrated: list[dict[str, Any]] = []
    seen: set[str] = set()
    for account in assigned:
        account_id = str(account.get("id") or "")
        if not account_id or account_id in seen:
            continue
        seen.add(account_id)
        try:
            hydrated.append(await hydrate_instagram_account(http, access_token=access_token, account_id=account_id))
        except UnifiedLoginError:
            # A fallback id the token cannot read is not fatal; assigned-account
            # hydration failures are treated the same because the remaining
            # accounts may still be usable.
            warnings.append(f"could not read Instagram account {account_id}")
    return hydrated, warnings


def select_instagram_account(
    accounts: list[dict[str, Any]],
    *,
    preferred_username: str | None = None,
) -> dict[str, Any]:
    if not accounts:
        raise UnifiedLoginError("Unified Login granted no accessible Instagram accounts")
    if preferred_username:
        want = preferred_username.lstrip("@").lower()
        for account in accounts:
            if str(account.get("username") or "").lower() == want:
                return account
    return accounts[0]


async def complete_unified_login(
    http: Any,
    *,
    code: str,
    redirect_uri: str,
    settings: Any,
    preferred_username: str | None = None,
    access_token: str | None = None,
    system_user: dict[str, Any] | None = None,
) -> UnifiedLoginResult:
    if access_token is None:
        access_token = await exchange_code(http, code=code, redirect_uri=redirect_uri, settings=settings)
    debug = await inspect_access_token(http, access_token=access_token, settings=settings)
    if system_user is None:
        system_user = await get_system_user(http, access_token=access_token)
    system_user_id = str(system_user.get("id") or debug.get("user_id") or "")
    if not system_user_id:
        raise UnifiedLoginError("Could not read the Meta system user for this token")
    accounts, warnings = await discover_instagram_accounts(http, access_token=access_token, settings=settings)
    selected = select_instagram_account(accounts, preferred_username=preferred_username)
    scopes = [str(s) for s in (debug.get("scopes") or []) if str(s)]
    if "instagram_basic" not in scopes:
        warnings.append("instagram_basic missing from verified token scopes")
    return UnifiedLoginResult(
        access_token=access_token,
        scopes=scopes,
        expires_at=int(debug.get("expires_at") or 0),
        system_user_id=system_user_id,
        system_user_name=str(system_user.get("name") or "Instagram system user"),
        client_business_id=system_user.get("client_business_id"),
        assigned_accounts=accounts,
        selected_account=selected,
        config_id=_setting(settings, "INSTAGRAM_CONFIG_ID"),
        warnings=warnings,
    )
