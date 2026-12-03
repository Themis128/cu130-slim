"""Unit tests for app.api.auth — login lockout, refresh rotation, 2FA,
password reset, OAuth authorize/callback dispatch, and LinkedIn org sync.

Route functions are invoked directly with a fake AsyncSession; Redis and
external HTTP are faked/patched. No network, no database.
"""

import base64
import hashlib
import hmac
import json
import struct
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from fastapi.security import OAuth2PasswordRequestForm
from starlette.requests import Request as StarletteRequest

from app.api import auth
from app.core.security import (
    create_access_token,
    create_refresh_token,
    create_reset_token,
    decode_token,
    hash_password,
    sign_oauth_state,
)
from app.models.social_account import SocialAccount
from app.models.user import Team, TeamMember, User, UserRole

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRedis:
    def __init__(self, store=None, fail=False):
        self.store = dict(store or {})
        self.ttls = {}
        self.fail = fail
        self.sets = []

    def _boom(self):
        if self.fail:
            raise ConnectionError("redis down")

    async def get(self, key):
        self._boom()
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self._boom()
        self.store[key] = value
        self.sets.append((key, value, ex))

    async def incr(self, key):
        self._boom()
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    async def expire(self, key, ttl):
        self._boom()
        self.ttls[key] = ttl
        return True

    async def ttl(self, key):
        self._boom()
        return self.ttls.get(key, 120)

    async def delete(self, key):
        self._boom()
        self.store.pop(key, None)


class _Scalars:
    def __init__(self, items):
        self._items = list(items)

    def first(self):
        return self._items[0] if self._items else None

    def all(self):
        return list(self._items)

    def __iter__(self):
        return iter(self._items)


class _Result:
    def __init__(self, value):
        self._v = value

    def scalar_one_or_none(self):
        if isinstance(self._v, list):
            return self._v[0] if self._v else None
        return self._v

    def scalars(self):
        v = self._v if isinstance(self._v, list) else ([self._v] if self._v else [])
        return _Scalars(v)


class FakeDB:
    def __init__(self, users=(), memberships=(), teams=(), team_ids=(), accounts=(), posts=(), media=(), snapshots=()):
        self.users = list(users)
        self.memberships = list(memberships)
        self.teams = list(teams)
        self.team_ids = list(team_ids)
        self.accounts = list(accounts)
        self.posts = list(posts)
        self.media = list(media)
        self.snapshots = list(snapshots)
        self.added = []
        self.deleted = []
        self.commits = 0
        self.flushes = 0
        self._team_get = {t.id: t for t in self.teams}

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0].get("entity")
        col = stmt.column_descriptions[0].get("name")
        params = set(stmt.compile().params.values())
        if entity is User:
            for u in self.users:
                if u.id in params or (u.email and u.email in params):
                    return _Result(u)
            return _Result(None)
        if entity is TeamMember:
            matched = [m for m in self.memberships if m.team_id in params or m.user_id in params or not params]
            # login/refresh team resolution selects Team.id — scalars().first()
            if col == "id":
                return _Result(self.team_ids)
            return _Result(matched)
        if entity is Team:
            if col == "id":
                return _Result(self.team_ids)
            matched = [t for t in self.teams if t.owner_id in params or t.id in params or not params]
            return _Result(matched)
        if entity is SocialAccount:
            matched = [a for a in self.accounts if a.team_id in params or a.account_id in params or not params]
            return _Result(matched)
        if entity is not None and getattr(entity, "__name__", "") == "Post":
            return _Result(self.posts)
        if entity is not None and getattr(entity, "__name__", "") == "MediaAsset":
            return _Result(self.media)
        if entity is not None and getattr(entity, "__name__", "") == "PostAnalyticsSnapshot":
            return _Result(self.snapshots)
        return _Result(None)

    async def get(self, model, key):
        if model is Team:
            return self._team_get.get(key)
        for u in self.users:
            if u.id == key:
                return u
        return None

    def add(self, obj):
        self.added.append(obj)
        if isinstance(obj, User) and obj not in self.users:
            self.users.append(obj)
        if isinstance(obj, Team):
            self.teams.append(obj)
            self._team_get[obj.id] = obj
        if isinstance(obj, TeamMember):
            self.memberships.append(obj)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        pass

    async def delete(self, obj):
        self.deleted.append(obj)


def _request(path="/x") -> Request:
    return StarletteRequest(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
            "client": ("127.0.0.1", 12345),
        }
    )


def _user(**kw) -> User:
    u = User(
        id=kw.get("id", uuid.uuid4()),
        email=kw.get("email", "u@x.io"),
        password_hash=kw.get("password_hash", hash_password("pw123456")),
        name=kw.get("name", "U"),
        timezone=kw.get("timezone", "UTC"),
    )
    u.two_factor_enabled = kw.get("two_factor_enabled", False)
    u.two_factor_secret = kw.get("two_factor_secret")
    u.notification_preferences = kw.get("notification_preferences")
    u.avatar_url = kw.get("avatar_url")
    u.onboarding_completed = kw.get("onboarding_completed", False)
    u.created_at = kw.get("created_at", datetime.now(UTC))
    return u


def _form(username="u@x.io", password="pw123456") -> OAuth2PasswordRequestForm:
    return OAuth2PasswordRequestForm(
        grant_type="password",
        username=username,
        password=password,
        scope="",
    )


def _totp(secret: str, timestep_offset: int = 0) -> str:
    padding = "=" * (8 - len(secret) % 8) if len(secret) % 8 else ""
    key = base64.b32decode(secret + padding)
    ts = (int(time.time()) // 30) + timestep_offset
    h = hmac.new(key, struct.pack(">Q", ts), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = struct.unpack(">I", h[o : o + 4])[0] & 0x7FFFFFFF
    return str(code % 1000000).zfill(6)


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    """Disable slowapi checks — tests exercise handler logic, not the limiter."""
    try:
        monkeypatch.setattr(auth.limiter, "enabled", False)
    except AttributeError:
        monkeypatch.setattr(auth.limiter, "_enabled", False)


@pytest.fixture
def redis_store(monkeypatch):
    """Swap _redis_client for an in-memory FakeRedis; returns the instance."""
    store = FakeRedis()

    async def fake():
        return store

    monkeypatch.setattr(auth, "_redis_client", fake)
    return store


# ---------------------------------------------------------------------------
# Lockout helpers
# ---------------------------------------------------------------------------


class TestLoginLockout:
    pytestmark = pytest.mark.asyncio

    async def test_fail_key_normalizes_email(self):
        assert auth._login_fail_key("  Foo@Bar.COM ") == "auth:login_fail:foo@bar.com"

    async def test_lockout_zero_when_no_failures(self, redis_store):
        assert await auth._login_lockout_remaining("a@b.c") == 0

    async def test_lockout_zero_below_max(self, redis_store):
        redis_store.store[auth._login_fail_key("a@b.c")] = str(auth._LOGIN_MAX_FAILURES - 1)
        assert await auth._login_lockout_remaining("a@b.c") == 0

    async def test_lockout_returns_ttl_at_max(self, redis_store):
        key = auth._login_fail_key("a@b.c")
        redis_store.store[key] = str(auth._LOGIN_MAX_FAILURES)
        redis_store.ttls[key] = 321
        assert await auth._login_lockout_remaining("a@b.c") == 321

    async def test_lockout_falls_back_to_default_ttl(self, redis_store):
        key = auth._login_fail_key("a@b.c")
        redis_store.store[key] = "99"
        redis_store.ttls[key] = -1
        assert await auth._login_lockout_remaining("a@b.c") == auth._LOGIN_LOCKOUT_S

    async def test_lockout_fails_open_on_redis_error(self, monkeypatch):
        async def dead():
            return FakeRedis(fail=True)

        monkeypatch.setattr(auth, "_redis_client", dead)
        assert await auth._login_lockout_remaining("a@b.c") == 0

    async def test_record_failure_increments_and_sets_expiry_once(self, redis_store):
        key = auth._login_fail_key("a@b.c")
        await auth._record_login_failure("a@b.c")
        assert redis_store.store[key] == "1"
        assert redis_store.ttls[key] == auth._LOGIN_LOCKOUT_S
        redis_store.ttls.clear()
        await auth._record_login_failure("a@b.c")
        assert redis_store.store[key] == "2"
        assert key not in redis_store.ttls  # expiry only on first failure

    async def test_record_failure_survives_redis_error(self, monkeypatch):
        async def dead():
            return FakeRedis(fail=True)

        monkeypatch.setattr(auth, "_redis_client", dead)
        await auth._record_login_failure("a@b.c")  # must not raise

    async def test_clear_failures(self, redis_store):
        key = auth._login_fail_key("a@b.c")
        redis_store.store[key] = "5"
        await auth._clear_login_failures("a@b.c")
        assert key not in redis_store.store

    async def test_clear_failures_survives_redis_error(self, monkeypatch):
        async def dead():
            return FakeRedis(fail=True)

        monkeypatch.setattr(auth, "_redis_client", dead)
        await auth._clear_login_failures("a@b.c")  # must not raise


# ---------------------------------------------------------------------------
# Refresh-token rotation
# ---------------------------------------------------------------------------


class TestRefreshRotation:
    pytestmark = pytest.mark.asyncio

    async def test_replay_returns_cached_pair(self, redis_store):
        pair = auth.TokenResponse(access_token="a1", refresh_token="r1")
        redis_store.store["auth:rt_rotated:j1"] = pair.model_dump_json()
        out = await auth._replay_rotated_refresh("j1")
        assert out.access_token == "a1" and out.refresh_token == "r1"

    async def test_replay_burned_jti_raises_401(self, redis_store):
        redis_store.store["auth:rt_used:j2"] = "1"
        with pytest.raises(HTTPException) as e:
            await auth._replay_rotated_refresh("j2")
        assert e.value.status_code == 401

    async def test_replay_unknown_jti_returns_none(self, redis_store):
        assert await auth._replay_rotated_refresh("j3") is None

    async def test_replay_fails_open_on_redis_error(self, monkeypatch):
        async def dead():
            return FakeRedis(fail=True)

        monkeypatch.setattr(auth, "_redis_client", dead)
        assert await auth._replay_rotated_refresh("j4") is None

    async def test_record_rotation_writes_both_keys(self, redis_store):
        pair = auth.TokenResponse(access_token="a", refresh_token="r")
        exp = int(datetime.now(UTC).timestamp()) + 3600
        await auth._record_refresh_rotation("j5", pair, exp)
        keys = {k for k, _, _ in redis_store.sets}
        assert "auth:rt_rotated:j5" in keys and "auth:rt_used:j5" in keys
        grace = next(s for s in redis_store.sets if s[0].endswith("rotated:j5"))
        assert grace[2] == auth._REFRESH_GRACE_S

    async def test_record_rotation_survives_redis_error(self, monkeypatch):
        async def dead():
            return FakeRedis(fail=True)

        monkeypatch.setattr(auth, "_redis_client", dead)
        pair = auth.TokenResponse(access_token="a", refresh_token="r")
        await auth._record_refresh_rotation("j6", pair, 0)  # must not raise


# ---------------------------------------------------------------------------
# Scope + account-type helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_linkedin_scopes_base(self, monkeypatch):
        monkeypatch.setattr(auth, "get_settings", lambda: type("S", (), {"LINKEDIN_EXTRA_SCOPES": ""})())
        scopes = auth._linkedin_scopes()
        for s in ("openid", "profile", "email", "w_member_social", "w_organization_social"):
            assert s in scopes

    def test_linkedin_scopes_extra_dedup(self, monkeypatch):
        s = type("S", (), {"LINKEDIN_EXTRA_SCOPES": "r_ads_reporting, openid"})()
        monkeypatch.setattr(auth, "get_settings", lambda: s)
        scopes = auth._linkedin_scopes()
        assert "r_ads_reporting" in scopes
        assert scopes.count("openid") == 1

    def test_granted_scopes_string(self):
        out = auth._granted_scopes({"scope": "tweet.read tweet.write"}, ["x"])
        assert out == ["tweet.read", "tweet.write"]

    def test_granted_scopes_comma_and_list(self):
        assert auth._granted_scopes({"scope": "a,b c"}, []) == ["a", "b", "c"]
        assert auth._granted_scopes({"scope": ["b", "a"]}, []) == ["a", "b"]

    def test_granted_scopes_fallback_to_requested(self):
        assert auth._granted_scopes({}, ["r1"]) == ["r1"]
        assert auth._granted_scopes({"scope": "  "}, ["r1"]) == ["r1"]
        assert auth._granted_scopes("not-a-dict", ["r1"]) == ["r1"]

    def test_platform_account_type_matrix(self):
        assert auth._platform_account_type("linkedin", "x", {}, {}) == ("person", False)
        assert auth._platform_account_type("instagram", "x", {}, {}) == ("business", True)
        assert auth._platform_account_type("whatsapp", "x", {}, {}) == ("business", True)
        assert auth._platform_account_type("tiktok", "x", {}, {}) == ("person", False)
        assert auth._platform_account_type("threads", "x", {}, {}) == ("person", False)

    def test_platform_account_type_facebook_page_vs_user(self):
        ctx = {"fb_info": {"id": "user-1"}}
        assert auth._platform_account_type("facebook", "page-9", {}, ctx) == ("page", True)
        assert auth._platform_account_type("facebook", "user-1", {}, ctx) == ("user", False)
        assert auth._platform_account_type("facebook", "page-9", {}, {}) == ("user", False)

    def test_verify_totp_accepts_current_code(self):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        assert auth._verify_totp(secret, _totp(secret)) is True

    def test_verify_totp_rejects_wrong_code(self):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        bad = "000000" if _totp(secret) != "000000" else "999999"
        assert auth._verify_totp(secret, bad) is False

    def test_verify_totp_rejects_bad_secret(self):
        assert auth._verify_totp("!!!not-base32!!!", "123456") is False

    def test_verify_totp_accepts_adjacent_window(self):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        # code from previous 30s step still verifies within window=1
        assert auth._verify_totp(secret, _totp(secret, -1)) is True


# ---------------------------------------------------------------------------
# Register / login / refresh
# ---------------------------------------------------------------------------


class TestRegister:
    pytestmark = pytest.mark.asyncio

    async def test_duplicate_email_400(self):
        u = _user()
        with pytest.raises(HTTPException) as e:
            await auth.register(_request(), auth.UserCreate(email=u.email, password="x" * 8), FakeDB(users=[u]))
        assert e.value.status_code == 400

    async def test_creates_user_team_member(self):
        db = FakeDB()
        out = await auth.register(
            _request(),
            auth.UserCreate(email="new@x.io", password="pw123456", name="N", discount_code=" save20 "),
            db,
        )
        assert out.email == "new@x.io"
        user = next(o for o in db.added if isinstance(o, User))
        team = next(o for o in db.added if isinstance(o, Team))
        member = next(o for o in db.added if isinstance(o, TeamMember))
        assert team.owner_id == user.id
        assert team.polar_discount_code == "SAVE20"
        assert member.user_id == user.id and member.role == UserRole.OWNER
        assert db.commits == 1


class TestLogin:
    pytestmark = pytest.mark.asyncio

    async def test_locked_out_429(self, redis_store):
        redis_store.store[auth._login_fail_key("u@x.io")] = str(auth._LOGIN_MAX_FAILURES)
        with pytest.raises(HTTPException) as e:
            await auth.login(_request(), _form(), FakeDB(), otp=None)
        assert e.value.status_code == 429

    async def test_bad_credentials_401_and_records_failure(self, redis_store):
        with pytest.raises(HTTPException) as e:
            await auth.login(_request(), _form(password="wrong"), FakeDB(users=[_user()]), otp=None)
        assert e.value.status_code == 401
        assert redis_store.store[auth._login_fail_key("u@x.io")] == "1"

    async def test_unknown_email_401(self, redis_store):
        with pytest.raises(HTTPException) as e:
            await auth.login(_request(), _form("ghost@x.io"), FakeDB(), otp=None)
        assert e.value.status_code == 401

    async def test_2fa_required_returns_marker(self, redis_store):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        u = _user(two_factor_enabled=True, two_factor_secret=secret)
        with pytest.raises(HTTPException) as e:
            await auth.login(_request(), _form(), FakeDB(users=[u]), otp=None)
        assert e.value.detail == "two_factor_required"

    async def test_2fa_bad_code_401(self, redis_store):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        u = _user(two_factor_enabled=True, two_factor_secret=secret)
        bad = "000000" if _totp(secret) != "000000" else "999999"
        with pytest.raises(HTTPException) as e:
            await auth.login(_request(), _form(), FakeDB(users=[u]), otp=bad)
        assert e.value.detail == "Invalid 2FA code"

    async def test_success_returns_tokens_and_team_claim(self, redis_store):
        u = _user()
        team = Team(id=uuid.uuid4(), name="t", owner_id=u.id)
        db = FakeDB(users=[u], team_ids=[team.id])
        out = await auth.login(_request(), _form(), db, otp=None)
        payload = decode_token(out.access_token)
        assert payload["sub"] == str(u.id)
        assert payload["team_id"] == str(team.id)
        assert decode_token(out.refresh_token)["type"] == "refresh"
        assert auth._login_fail_key("u@x.io") not in redis_store.store

    async def test_success_with_valid_2fa(self, redis_store):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        u = _user(two_factor_enabled=True, two_factor_secret=secret)
        out = await auth.login(_request(), _form(), FakeDB(users=[u]), otp=_totp(secret))
        assert out.access_token


class TestRefresh:
    pytestmark = pytest.mark.asyncio

    async def test_invalid_token_401(self):
        with pytest.raises(HTTPException) as e:
            await auth.refresh_token(auth.RefreshRequest(refresh_token="garbage"), FakeDB())
        assert e.value.status_code == 401

    async def test_access_token_rejected(self):
        tok = create_access_token({"sub": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.refresh_token(auth.RefreshRequest(refresh_token=tok), FakeDB())
        assert e.value.status_code == 401

    async def test_replay_returns_cached_pair(self, redis_store):
        u = _user()
        rt = create_refresh_token({"sub": str(u.id)})
        jti = decode_token(rt)["jti"]
        cached = auth.TokenResponse(access_token="cached_a", refresh_token="cached_r")
        redis_store.store[f"auth:rt_rotated:{jti}"] = cached.model_dump_json()
        out = await auth.refresh_token(auth.RefreshRequest(refresh_token=rt), FakeDB(users=[u]))
        assert out.access_token == "cached_a"

    async def test_rotation_issues_new_pair_and_burns_jti(self, redis_store):
        u = _user()
        team_id = uuid.uuid4()
        rt = create_refresh_token({"sub": str(u.id)})
        out = await auth.refresh_token(
            auth.RefreshRequest(refresh_token=rt),
            FakeDB(users=[u], team_ids=[team_id]),
        )
        assert out.access_token != rt
        jti = decode_token(rt)["jti"]
        assert f"auth:rt_used:{jti}" in redis_store.store
        assert decode_token(out.access_token)["team_id"] == str(team_id)

    async def test_unknown_user_401(self, redis_store):
        rt = create_refresh_token({"sub": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.refresh_token(auth.RefreshRequest(refresh_token=rt), FakeDB())
        assert e.value.status_code == 401


# ---------------------------------------------------------------------------
# Profile / team / password routes
# ---------------------------------------------------------------------------


class TestProfileRoutes:
    pytestmark = pytest.mark.asyncio

    async def test_get_me(self):
        u = _user()
        assert await auth.get_me(u) is u

    async def test_switch_team_forbidden_for_non_member(self):
        u = _user()
        with pytest.raises(HTTPException) as e:
            await auth.switch_team(auth.SwitchTeamRequest(team_id=uuid.uuid4()), u, FakeDB())
        assert e.value.status_code == 403

    async def test_switch_team_issues_team_scoped_token(self):
        u = _user()
        team_id = uuid.uuid4()
        m = TeamMember(team_id=team_id, user_id=u.id, role=UserRole.EDITOR)
        out = await auth.switch_team(
            auth.SwitchTeamRequest(team_id=team_id),
            u,
            FakeDB(memberships=[m]),
        )
        payload = decode_token(out.access_token)
        assert payload["team_id"] == str(team_id)

    async def test_update_profile_fields(self):
        u = _user()
        db = FakeDB()
        out = await auth.update_profile(
            auth.UpdateProfileRequest(
                full_name="New Name",
                avatar_url="https://x/a.png",
                timezone="Europe/Athens",
                onboarding_completed=True,
            ),
            u,
            db,
        )
        assert u.name == "New Name" and u.timezone == "Europe/Athens"
        assert u.onboarding_completed is True and db.commits == 1
        assert out is u

    async def test_change_password_wrong_current_400(self):
        u = _user()
        with pytest.raises(HTTPException) as e:
            await auth.change_password(
                auth.ChangePasswordRequest(current_password="nope", new_password="new12345"),
                u,
                FakeDB(),
            )
        assert e.value.status_code == 400

    async def test_change_password_success(self):
        u = _user()
        db = FakeDB()
        await auth.change_password(
            auth.ChangePasswordRequest(current_password="pw123456", new_password="brand-new-pw"),
            u,
            db,
        )
        from app.core.security import verify_password

        assert verify_password("brand-new-pw", u.password_hash)


# ---------------------------------------------------------------------------
# 2FA routes
# ---------------------------------------------------------------------------


class TestTwoFactor:
    pytestmark = pytest.mark.asyncio

    async def test_setup_returns_secret_and_uri(self):
        u = _user()
        db = FakeDB()
        out = await auth.setup_2fa(u, db)
        assert out.secret and out.secret in out.qr_uri
        assert out.qr_uri.startswith("otpauth://totp/SocialAuto:")
        assert u.two_factor_secret == out.secret and db.commits == 1

    async def test_verify_requires_setup_first(self):
        u = _user()
        with pytest.raises(HTTPException) as e:
            await auth.verify_2fa(auth.TwoFactorVerifyRequest(code="123456"), u, FakeDB())
        assert e.value.status_code == 400

    async def test_verify_enables_with_valid_code(self):
        u = _user()
        db = FakeDB()
        setup = await auth.setup_2fa(u, db)
        out = await auth.verify_2fa(
            auth.TwoFactorVerifyRequest(code=_totp(setup.secret)),
            u,
            db,
        )
        assert out["enabled"] is True and u.two_factor_enabled is True

    async def test_verify_rejects_bad_code(self):
        u = _user(two_factor_secret=base64.b32encode(b"12345678901234567890").decode().rstrip("="))
        bad = "000000" if _totp(u.two_factor_secret) != "000000" else "999999"
        with pytest.raises(HTTPException) as e:
            await auth.verify_2fa(auth.TwoFactorVerifyRequest(code=bad), u, FakeDB())
        assert e.value.status_code == 400

    async def test_disable_requires_password(self):
        u = _user(two_factor_enabled=True)
        with pytest.raises(HTTPException):
            await auth.disable_2fa(
                auth.TwoFactorDisableRequest(current_password="wrong"),
                u,
                FakeDB(),
            )
        assert u.two_factor_enabled is True

    async def test_disable_clears_secret(self):
        u = _user(two_factor_enabled=True, two_factor_secret="ABC")
        out = await auth.disable_2fa(
            auth.TwoFactorDisableRequest(current_password="pw123456"),
            u,
            FakeDB(),
        )
        assert out["enabled"] is False
        assert u.two_factor_enabled is False and u.two_factor_secret is None


# ---------------------------------------------------------------------------
# Notification preferences
# ---------------------------------------------------------------------------


class TestNotificationPrefs:
    pytestmark = pytest.mark.asyncio

    async def test_defaults(self):
        out = await auth.get_notification_preferences(_user())
        assert out.email_new_post is True and out.email_analytics is False
        assert out.push_new_post is True and out.push_scheduled is False

    async def test_custom_values(self):
        u = _user(notification_preferences={"email_analytics": True, "push_new_post": False})
        out = await auth.get_notification_preferences(u)
        assert out.email_analytics is True and out.push_new_post is False

    async def test_update_persists(self):
        u = _user()
        db = FakeDB()
        out = await auth.update_notification_preferences(
            auth.NotificationPreferencesRequest(email_analytics=True, push_scheduled=True),
            u,
            db,
        )
        assert u.notification_preferences["email_analytics"] is True
        assert out.push_scheduled is True and db.commits == 1


# ---------------------------------------------------------------------------
# Export / delete / password reset
# ---------------------------------------------------------------------------


class TestExportDeleteReset:
    pytestmark = pytest.mark.asyncio

    async def test_export_no_team_returns_empty(self, monkeypatch):
        u = _user()
        tok = create_access_token({"sub": str(u.id)})

        async def no_team(db, user):
            return None

        import app.api.deps as deps

        monkeypatch.setattr(deps, "get_user_team", no_team)
        out = await auth.export_user_data(u, FakeDB(), tok)
        assert out["posts"] == [] and out["accounts"] == []

    async def test_export_with_team_payload(self, monkeypatch):
        u = _user()
        team = Team(id=uuid.uuid4(), name="t", owner_id=u.id)
        post = type(
            "P",
            (),
            {
                "id": uuid.uuid4(),
                "content_text": "hi",
                "status": "published",
                "created_at": datetime.now(UTC),
                "scheduled_at": None,
            },
        )()
        acct = SocialAccount(team_id=team.id, platform="linkedin", account_id="1", username="@x", display_name="X", status="active")
        tok = create_access_token({"sub": str(u.id), "team_id": str(team.id)})
        m = TeamMember(team_id=team.id, user_id=u.id, role=UserRole.OWNER)
        db = FakeDB(memberships=[m], teams=[team], posts=[post], accounts=[acct])
        out = await auth.export_user_data(u, db, tok)
        assert out["posts"][0]["content_text"] == "hi"
        assert out["accounts"][0]["platform"] == "linkedin"
        assert out["user"]["email"] == u.email

    async def test_delete_account_wrong_password(self):
        u = _user()
        with pytest.raises(HTTPException):
            await auth.delete_account(auth.DeleteAccountRequest(password="nope"), u, FakeDB())

    async def test_delete_account_removes_everything(self):
        u = _user()
        team = Team(id=uuid.uuid4(), name="t", owner_id=u.id)
        m = TeamMember(team_id=team.id, user_id=u.id, role=UserRole.OWNER)
        db = FakeDB(memberships=[m], teams=[team])
        await auth.delete_account(auth.DeleteAccountRequest(password="pw123456"), u, db)
        assert team in db.deleted and m in db.deleted and u in db.deleted
        assert db.commits == 1

    async def test_forgot_password_never_enumerates(self):
        out = await auth.forgot_password(
            _request(),
            auth.ForgotPasswordRequest(email="ghost@x.io"),
            FakeDB(),
        )
        assert "reset link" in out["message"]

    async def test_forgot_password_known_email(self, monkeypatch):
        u = _user()
        sent = []

        async def fake_send(user, link):
            sent.append(link)

        import asyncio as _a

        real_create_task = _a.create_task
        monkeypatch.setattr(_a, "create_task", lambda coro: (sent.append(coro), real_create_task(coro))[1])
        out = await auth.forgot_password(
            _request(),
            auth.ForgotPasswordRequest(email=u.email),
            FakeDB(users=[u]),
        )
        assert "reset link" in out["message"]

    async def test_reset_password_invalid_token_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.reset_password(
                _request(),
                auth.ResetPasswordRequest(token="bad", new_password="x" * 8),
                FakeDB(),
            )
        assert e.value.status_code == 400

    async def test_reset_password_success(self):
        u = _user()
        tok = create_reset_token({"sub": str(u.id), "email": u.email})
        db = FakeDB(users=[u])
        out = await auth.reset_password(
            _request(),
            auth.ResetPasswordRequest(token=tok, new_password="newpass99"),
            db,
        )
        from app.core.security import verify_password

        assert verify_password("newpass99", u.password_hash)
        assert "reset" in out["message"].lower()


# ---------------------------------------------------------------------------
# OAuth authorize
# ---------------------------------------------------------------------------


class TestOAuthAuthorize:
    pytestmark = pytest.mark.asyncio

    async def test_unconfigured_platform_400(self, monkeypatch):
        empty = type("C", (), {"client_id": "", "client_secret": ""})()
        monkeypatch.setattr(auth, "threads_client", empty)
        monkeypatch.setattr(auth.settings, "THREADS_REDIRECT_URI", "https://x/cb")
        with pytest.raises(HTTPException) as e:
            await auth.oauth_authorize("threads", uuid.uuid4(), _user())
        assert e.value.status_code == 400 and "not configured" in e.value.detail

    async def test_linkedin_missing_secret_400(self, monkeypatch):
        c = type("C", (), {"client_id": "lid", "client_secret": ""})()
        monkeypatch.setattr(auth, "linkedin_client", c)
        monkeypatch.setattr(auth.settings, "LINKEDIN_REDIRECT_URI", "https://x/cb")
        with pytest.raises(HTTPException) as e:
            await auth.oauth_authorize("linkedin", uuid.uuid4(), _user())
        assert "LINKEDIN_CLIENT_SECRET" in e.value.detail

    async def test_twitter_authorize_carries_pkce(self, monkeypatch):
        captured = {}

        class FakeClient:
            client_id = "tid"
            client_secret = "tsec"

            async def get_authorization_url(self, redirect_uri, **kw):
                captured.update(kw)
                return "https://x.com/auth?x=1"

        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        team_id = uuid.uuid4()
        out = await auth.oauth_authorize("twitter", team_id, _user())
        assert out["authorization_url"].startswith("https://x.com")
        assert captured["code_challenge"] and captured["code_challenge_method"] == "S256"
        from app.core.security import verify_oauth_state

        state = verify_oauth_state(captured["state"])
        assert state["t"] == str(team_id) and state["cv"]

    async def test_tiktok_authorize_uses_client_key(self, monkeypatch):
        captured = {}

        class FakeClient:
            client_id = "ttkey"
            client_secret = "ttsec"

            async def get_authorization_url(self, redirect_uri, **kw):
                captured.update(kw)
                return "https://tiktok/auth"

        monkeypatch.setattr(auth, "tiktok_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TIKTOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "TIKTOK_CLIENT_KEY", "ttkey")
        await auth.oauth_authorize("tiktok", uuid.uuid4(), _user())
        extras = captured["extras_params"]
        assert extras["client_key"] == "ttkey"
        assert "," in extras["scope"] and "video.publish" in extras["scope"]
        assert captured["scope"] is None  # library must not join scopes

    async def test_instagram2_authorize_delegates(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "INSTAGRAM2_CLIENT_ID", "ig2id")
        monkeypatch.setattr(auth.settings, "INSTAGRAM2_REDIRECT_URI", "https://x/cb")
        out = await auth.oauth_authorize("instagram2", uuid.uuid4(), _user())
        assert "instagram_business_basic" in out["authorization_url"]

    async def test_instagram_onboarding_delegates(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        out = await auth.oauth_authorize("instagram-onboarding", uuid.uuid4(), _user())
        assert "IG_API_ONBOARDING" in out["authorization_url"] or "instagram_basic" in out["authorization_url"]


# ---------------------------------------------------------------------------
# OAuth callback dispatch + error paths
# ---------------------------------------------------------------------------


class TestOAuthCallback:
    pytestmark = pytest.mark.asyncio

    async def test_error_param_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state="x", db=FakeDB(), error="denied", error_description="no")
        assert "denied" in e.value.detail

    async def test_missing_code_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state=sign_oauth_state({"t": str(uuid.uuid4())}), db=FakeDB())
        assert "No authorization code" in e.value.detail

    async def test_tampered_state_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state="deadbeef", db=FakeDB(), code="c")
        assert "tampered" in e.value.detail

    async def test_instagram_onboarding_wrong_path_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("instagram-onboarding", state="x", db=FakeDB(), code="c")
        assert e.value.status_code == 400

    async def test_token_exchange_failure_400(self, monkeypatch):
        class BadClient:
            async def get_access_token(self, *a, **kw):
                raise RuntimeError("provider down")

        monkeypatch.setattr(auth, "twitter_client", BadClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state=state, db=FakeDB(), code="c")
        assert "Token exchange failed" in e.value.detail


class _FakeAsyncHTTPClient:
    """Async-context httpx.AsyncClient stand-in routing URLs to responses."""

    def __init__(self, routes, *a, **kw):
        self.routes = routes
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kw):
        self.calls.append(url)
        for prefix, resp in sorted(self.routes.items(), key=lambda item: len(item[0]), reverse=True):
            if url.startswith(prefix):
                return resp
        return _FakeResp(404, {})

    async def post(self, url, **kw):
        return await self.get(url, **kw)


@pytest.fixture
def _silence_connect_email(monkeypatch):
    async def fake_send(owner, platform):
        return True

    import app.services.email_templates as et

    monkeypatch.setattr(et, "send_account_connected_email", fake_send)


class TestOAuthCallbackHappyPath:
    pytestmark = pytest.mark.asyncio

    async def test_twitter_callback_creates_account(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, code, redirect_uri, code_verifier=None):
                return {"access_token": "at", "refresh_token": "rt", "scope": "tweet.read tweet.write offline.access", "expires_in": 7200}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.x.com/2/users/me": _FakeResp(
                    200,
                    {
                        "data": {"id": "42", "username": "tbaltzakis", "name": "T", "profile_image_url": "p"},
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        owner = _user()
        db = FakeDB(users=[owner])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("twitter", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "twitter" and acct.account_id == "42"
        assert acct.status == "active" and acct.scopes == ["offline.access", "tweet.read", "tweet.write"]
        assert acct.token_expires_at is not None

    async def test_linkedin_callback_creates_person_and_syncs_orgs(
        self,
        monkeypatch,
        _silence_connect_email,
    ):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, code, redirect_uri, code_verifier=None):
                return {"access_token": "li_at", "refresh_token": "li_rt", "expires_in": 5000}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.linkedin.com/v2/userinfo": _FakeResp(
                    200,
                    {
                        "sub": "li-sub-1",
                        "email": "u@x.io",
                        "given_name": "T",
                        "family_name": "B",
                    },
                ),
                "https://api.linkedin.com/rest/organizationAcls": _FakeResp(
                    200,
                    {
                        "elements": [{"organization": "urn:li:organization:777", "role": "ADMINISTRATOR"}],
                    },
                ),
                "https://api.linkedin.com/rest/organizations/777": _FakeResp(
                    200,
                    {
                        "localizedName": "Cloudless.gr",
                        "vanityName": "cloudless-gr",
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "linkedin_client", FakeClient())
        monkeypatch.setattr(auth.settings, "LINKEDIN_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        owner = _user()
        db = FakeDB(users=[owner])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("linkedin", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        accounts = [a for a in db.added if isinstance(a, SocialAccount)]
        person = next(a for a in accounts if a.account_id == "li-sub-1")
        org = next(a for a in accounts if a.account_id == "777")
        assert person.account_type == "person" and org.is_business is True
        assert org.display_name == "Cloudless.gr"

    async def test_linkedin_callback_userinfo_failure_400(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "li_at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.linkedin.com/v2/userinfo": _FakeResp(500, {"err": "down"}),
            }
        )
        monkeypatch.setattr(auth, "linkedin_client", FakeClient())
        monkeypatch.setattr(auth.settings, "LINKEDIN_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("linkedin", state=state, db=FakeDB(), code="c")
        assert "LinkedIn profile fetch failed" in e.value.detail

    async def test_twitter_callback_402_explains_credits(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.x.com/2/users/me": _FakeResp(402, {"detail": "credits depleted"}),
            }
        )
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state=state, db=FakeDB(), code="c")
        assert "402" in e.value.detail and "credits" in e.value.detail

    async def test_existing_account_updates_tokens(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            team_id=team_id,
            platform="twitter",
            account_id="42",
            username="old",
            status="expired",
            meta_data={},
        )

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "new_at", "expires_in": 7200}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.x.com/2/users/me": _FakeResp(
                    200,
                    {
                        "data": {"id": "42", "username": "tbaltzakis", "name": "T"},
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(accounts=[existing])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("twitter", state=state, db=db, code="c")
        assert "connected" in out["message"]
        assert existing.status == "active" and existing.username == "tbaltzakis"


# ---------------------------------------------------------------------------
# Instagram onboarding / business-login authorize
# ---------------------------------------------------------------------------


class TestInstagramFlows:
    pytestmark = pytest.mark.asyncio

    async def test_onboarding_authorize_not_configured(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "")
        with pytest.raises(HTTPException) as e:
            await auth.instagram_onboarding_authorize(uuid.uuid4(), _user())
        assert e.value.status_code == 400

    async def test_onboarding_authorize_url(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        team_id = uuid.uuid4()
        out = await auth.instagram_onboarding_authorize(team_id, _user())
        url = out["authorization_url"]
        assert "facebook.com/dialog/oauth" in url and "IG_API_ONBOARDING" in url
        assert "display=page" in url

    async def test_instagram2_authorize_not_configured(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "INSTAGRAM2_CLIENT_ID", "")
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_authorize(uuid.uuid4(), _user())
        assert e.value.status_code == 400

    async def test_instagram2_authorize_url(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "INSTAGRAM2_CLIENT_ID", "ig2id")
        monkeypatch.setattr(auth.settings, "INSTAGRAM2_REDIRECT_URI", "https://x/cb")
        out = await auth.instagram2_authorize(uuid.uuid4(), _user())
        url = out["authorization_url"]
        assert "instagram.com/oauth/authorize" in url
        assert "instagram_business_content_publish" in url

    async def test_instagram2_callback_error_400(self):
        with pytest.raises(HTTPException):
            await auth.instagram2_callback(state="x", db=FakeDB(), error="err", error_description="d")

    async def test_instagram2_callback_bad_state_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_callback(state="tampered", db=FakeDB(), code="c")
        assert e.value.status_code == 400


# ---------------------------------------------------------------------------
# WhatsApp OAuth authorize (Facebook Login + WABA discovery on callback)
# ---------------------------------------------------------------------------


class TestWhatsAppAuthorize:
    pytestmark = pytest.mark.asyncio

    async def test_whatsapp_authorize_not_configured(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "")
        with pytest.raises(HTTPException) as e:
            await auth.whatsapp_authorize(uuid.uuid4(), _user())
        assert e.value.status_code == 400
        assert "FACEBOOK_CLIENT_ID" in e.value.detail

    async def test_whatsapp_authorize_url_and_signed_state(self, monkeypatch):
        from urllib.parse import parse_qs, urlparse

        from app.core.security import verify_oauth_state

        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb?a=b")
        team_id = uuid.uuid4()
        out = await auth.whatsapp_authorize(team_id, _user())
        url = out["authorization_url"]
        assert url.startswith("https://www.facebook.com/dialog/oauth")
        assert "client_id=fbid" in url
        # redirect_uri is percent-encoded (safe='')
        assert "redirect_uri=https%3A%2F%2Fx%2Fcb%3Fa%3Db" in url
        assert "response_type=code" in url
        assert "whatsapp_business_management" in url
        assert "whatsapp_business_messaging" in url
        assert "business_management" in url
        assert "pages_show_list" in url
        assert "display=page" in url
        state = parse_qs(urlparse(url).query)["state"][0]
        assert verify_oauth_state(state) == {"t": str(team_id), "p": "whatsapp"}

    async def test_oauth_authorize_dispatches_whatsapp(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        out = await auth.oauth_authorize("whatsapp", uuid.uuid4(), _user())
        assert "whatsapp_business_management" in out["authorization_url"]


# ---------------------------------------------------------------------------
# LinkedIn org sync
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeHTTP:
    """Routes URL prefixes to canned responses."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, **kw):
        self.calls.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return _FakeResp(404, {})


class TestLinkedInOrgSync:
    pytestmark = pytest.mark.asyncio

    async def test_sync_upserts_org_accounts(self):
        team_id = uuid.uuid4()
        http = _FakeHTTP(
            {
                "https://api.linkedin.com/rest/organizationAcls": _FakeResp(
                    200,
                    {
                        "elements": [
                            {"organization": "urn:li:organization:777", "role": "ADMINISTRATOR"},
                            {"organization": "bad-urn", "role": "ADMINISTRATOR"},
                        ],
                    },
                ),
                "https://api.linkedin.com/rest/organizations/777": _FakeResp(
                    200,
                    {
                        "localizedName": "Cloudless.gr",
                        "vanityName": "cloudless-gr",
                    },
                ),
            }
        )
        db = FakeDB()
        out = await auth._sync_linkedin_organizations(
            db=db,
            team_id=team_id,
            access_token="at",
            refresh_token="rt",
            scopes=["openid"],
            http=http,
        )
        assert len(out) == 1
        acct = out[0]
        assert acct.platform == "linkedin" and acct.account_id == "777"
        assert acct.display_name == "Cloudless.gr"
        assert acct.account_type == "organization" and acct.is_business is True
        assert acct.meta_data["author_urn"] == "urn:li:organization:777"
        assert db.flushes == 1

    async def test_sync_updates_existing_account(self):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            team_id=team_id,
            platform="linkedin",
            account_id="777",
            username="old",
            display_name="Old",
            status="expired",
            account_type="organization",
            is_business=False,
            meta_data={},
        )
        http = _FakeHTTP(
            {
                "https://api.linkedin.com/rest/organizationAcls": _FakeResp(
                    200,
                    {
                        "elements": [{"organization": "urn:li:organization:777", "role": "ADMINISTRATOR"}],
                    },
                ),
                "https://api.linkedin.com/rest/organizations/777": _FakeResp(200, {"name": "New Name"}),
            }
        )
        db = FakeDB(accounts=[existing])
        out = await auth._sync_linkedin_organizations(
            db=db,
            team_id=team_id,
            access_token="at2",
            refresh_token=None,
            scopes=["s"],
            http=http,
        )
        assert out[0] is existing
        assert existing.display_name == "New Name"
        assert existing.status == "active" and existing.is_business is True

    async def test_sync_empty_when_no_acls(self):
        http = _FakeHTTP(
            {
                "https://api.linkedin.com/rest/organizationAcls": _FakeResp(200, {"elements": []}),
                "https://api.linkedin.com/v2/organizationAcls": _FakeResp(200, {"elements": []}),
            }
        )
        out = await auth._sync_linkedin_organizations(
            db=FakeDB(),
            team_id=uuid.uuid4(),
            access_token="at",
            refresh_token=None,
            scopes=[],
            http=http,
        )
        assert out == []


# ---------------------------------------------------------------------------
# TikTokOAuth2 — client_key wire format
# ---------------------------------------------------------------------------


class TestTikTokOAuth:
    pytestmark = pytest.mark.asyncio

    async def test_get_access_token_sends_client_key(self, monkeypatch):
        captured = {}

        class FakeHTTPX:
            def build_request(self, method, url, data=None, headers=None):
                captured["data"] = data
                return ("req", url)

        client = auth.TikTokOAuth2(
            "tt_key",
            "tt_secret",
            authorize_endpoint="https://auth",
            access_token_endpoint="https://token",
            name="tiktok",
        )
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def fake_httpx():
            yield FakeHTTPX()

        async def fake_send(c, request, auth=None, exc_class=None):
            return type("R", (), {"json": lambda s: {"access_token": "at"}, "text": "{}", "status_code": 200, "headers": {}})()

        monkeypatch.setattr(client, "get_httpx_client", fake_httpx)
        monkeypatch.setattr(client, "send_request", fake_send)
        monkeypatch.setattr(client, "get_json", lambda resp, exc_class=None: resp.json())
        token = await client.get_access_token("code123", "https://cb")
        assert captured["data"]["client_key"] == "tt_key"
        assert captured["data"]["grant_type"] == "authorization_code"
        assert token["access_token"] == "at"

    async def test_refresh_token_raises_on_error_envelope(self, monkeypatch):
        """TikTok returns HTTP 200 + {"error": ...} with no access_token —
        refresh_token must raise with the real reason, not return a
        token dict that downstream code misreads as 'no access_token'."""
        from contextlib import asynccontextmanager

        class FakeHTTPX:
            def build_request(self, method, url, data=None, headers=None):
                return ("req", url)

        client = auth.TikTokOAuth2(
            "tt_key",
            "tt_secret",
            authorize_endpoint="https://auth",
            access_token_endpoint="https://token",
            refresh_token_endpoint="https://token",
            name="tiktok",
        )

        @asynccontextmanager
        async def fake_httpx():
            yield FakeHTTPX()

        payload = {"error": "invalid_grant", "error_description": "refresh token expired"}

        async def fake_send(c, request, auth=None, exc_class=None):
            return type("R", (), {"json": lambda s: payload, "text": "{}", "status_code": 200, "headers": {}})()

        monkeypatch.setattr(client, "get_httpx_client", fake_httpx)
        monkeypatch.setattr(client, "send_request", fake_send)
        monkeypatch.setattr(client, "get_json", lambda resp, exc_class=None: resp.json())
        with pytest.raises(Exception, match="refresh token expired"):
            await client.refresh_token("rt")

    async def test_refresh_token_returns_token_on_success(self, monkeypatch):
        from contextlib import asynccontextmanager

        class FakeHTTPX:
            def build_request(self, method, url, data=None, headers=None):
                return ("req", url)

        client = auth.TikTokOAuth2(
            "tt_key",
            "tt_secret",
            authorize_endpoint="https://auth",
            access_token_endpoint="https://token",
            refresh_token_endpoint="https://token",
            name="tiktok",
        )

        @asynccontextmanager
        async def fake_httpx():
            yield FakeHTTPX()

        async def fake_send(c, request, auth=None, exc_class=None):
            return type(
                "R",
                (),
                {"json": lambda s: {"access_token": "at2", "refresh_token": "rt2"}, "text": "{}", "status_code": 200, "headers": {}},
            )()

        monkeypatch.setattr(client, "get_httpx_client", fake_httpx)
        monkeypatch.setattr(client, "send_request", fake_send)
        monkeypatch.setattr(client, "get_json", lambda resp, exc_class=None: resp.json())
        token = await client.refresh_token("rt")
        assert token["access_token"] == "at2"


class TestOAuthCallbackMorePlatforms:
    pytestmark = pytest.mark.asyncio

    async def test_threads_callback_exchanges_long_lived(
        self,
        monkeypatch,
        _silence_connect_email,
    ):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "short_at", "user_id": "tt-1"}

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.threads.net/access_token": _FakeResp(
                    200,
                    {
                        "access_token": "long_at",
                        "expires_in": 5184000,
                    },
                ),
                "https://graph.threads.net/me": _FakeResp(
                    200,
                    {
                        "id": "tt-1",
                        "username": "cloudless.gr",
                        "name": "Cloudless",
                        "threads_profile_picture_url": "pic",
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "threads_client", FakeClient())
        monkeypatch.setattr(auth.settings, "THREADS_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "THREADS_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("threads", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "threads" and acct.username == "cloudless.gr"
        assert "threads_content_publish" in acct.scopes
        assert acct.token_expires_at is not None  # 60-day long-lived expiry

    async def test_threads_callback_ll_exchange_failure_400(
        self,
        monkeypatch,
        _silence_connect_email,
    ):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.threads.net/access_token": _FakeResp(200, {"error": "bad"}),
            }
        )
        monkeypatch.setattr(auth, "threads_client", FakeClient())
        monkeypatch.setattr(auth.settings, "THREADS_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "THREADS_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("threads", state=state, db=FakeDB(), code="c")
        assert "long-lived token exchange failed" in e.value.detail

    async def test_instagram_callback_discovers_business_account(
        self,
        monkeypatch,
        _silence_connect_email,
    ):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "fb_at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.facebook.com/v26.0/me/accounts": _FakeResp(
                    200,
                    {
                        "data": [
                            {
                                "id": "pg-1",
                                "name": "cloudless.gr",
                                "access_token": "page_tok",
                                "instagram_business_account": {
                                    "id": "ig-9",
                                    "ig_id": "ig-9",
                                    "username": "cloudless.gr",
                                    "profile_picture_url": "igpic",
                                    "name": "Cloudless",
                                },
                            }
                        ],
                    },
                ),
                "https://graph.facebook.com/v26.0/me": _FakeResp(
                    200,
                    {
                        "id": "fb-1",
                        "name": "T",
                        "picture": {"data": {"url": "fbpic"}},
                    },
                ),
                "https://graph.facebook.com/v26.0/oauth/access_token": _FakeResp(
                    200,
                    {
                        "access_token": "ll_at",
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "instagram_client", FakeClient())
        monkeypatch.setattr(auth.settings, "INSTAGRAM_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("instagram", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "ig-9" and acct.username == "cloudless.gr"
        assert "instagram_content_publish" in acct.scopes

    async def test_instagram_callback_personal_fallback(
        self,
        monkeypatch,
        _silence_connect_email,
    ):
        # No IG business account on any page or business → falls back to
        # the Facebook identity (personal IG connection).
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "fb_at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.facebook.com/v26.0/me/accounts": _FakeResp(
                    200,
                    {
                        "data": [{"id": "pg-1", "access_token": "pt"}],
                    },
                ),
                "https://graph.facebook.com/v26.0/me/businesses": _FakeResp(
                    200,
                    {
                        "data": [{"id": "biz-1"}],
                    },
                ),
                "https://graph.facebook.com/v26.0/biz-1/instagram_accounts": _FakeResp(
                    200,
                    {
                        "data": [],
                    },
                ),
                "https://graph.facebook.com/v26.0/pg-1/page_backed_instagram_accounts": _FakeResp(
                    200,
                    {
                        "data": [],
                    },
                ),
                "https://graph.facebook.com/v26.0/me": _FakeResp(
                    200,
                    {
                        "id": "fb-7",
                        "name": "Person",
                    },
                ),
                "https://graph.facebook.com/v26.0/oauth/access_token": _FakeResp(
                    200,
                    {
                        "access_token": "ll_at",
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "instagram_client", FakeClient())
        monkeypatch.setattr(auth.settings, "INSTAGRAM_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("instagram", state=state, db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "fb-7" and acct.username == "Person"
        assert "connected" in out["message"]

    async def test_tiktok_callback_scope_gated_fields(
        self,
        monkeypatch,
        _silence_connect_email,
    ):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "tt_at", "open_id": "oid-1", "scope": "user.info.basic user.info.profile video.publish"}

        http = _FakeAsyncHTTPClient(
            {
                "https://open.tiktokapis.com/v2/user/info/": _FakeResp(
                    200,
                    {
                        "data": {
                            "user": {
                                "open_id": "oid-1",
                                "display_name": "Cloudless",
                                "avatar_url": "av",
                                "username": "cloudless.gr",
                            }
                        },
                    },
                ),
            }
        )
        monkeypatch.setattr(auth, "tiktok_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TIKTOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("tiktok", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "tiktok" and acct.account_id == "oid-1"
        assert "video.publish" in acct.scopes
        assert "user.info.stats" not in acct.scopes


class TestOAuthCallbackFacebookWhatsApp:
    pytestmark = pytest.mark.asyncio

    _FB = "https://graph.facebook.com/v26.0"

    def _fb_client(self):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {
                    "access_token": "short_at",
                    "scope": "public_profile,email,pages_show_list",
                }

        return FakeClient()

    def _fb_routes(self, **overrides):
        routes = {
            f"{self._FB}/me/accounts": _FakeResp(200, {"data": []}),
            f"{self._FB}/me/businesses": _FakeResp(200, {"data": []}),
            f"{self._FB}/me": _FakeResp(
                200,
                {
                    "id": "fb-1",
                    "name": "Themis",
                    "email": "t@x.io",
                    "picture": {"data": {"url": "pic"}},
                },
            ),
            f"{self._FB}/oauth/access_token": _FakeResp(200, {"access_token": "ll_at", "expires_in": 5184000}),
        }
        routes.update(overrides)
        return routes

    async def test_facebook_callback_creates_user_and_page_accounts(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        http = _FakeAsyncHTTPClient(
            self._fb_routes(
                **{
                    f"{self._FB}/me/accounts": _FakeResp(
                        200,
                        {
                            "data": [
                                {"id": "pg1", "name": "cloudless.gr", "access_token": "pt1", "category": "App"},
                                {"id": "pg2", "name": "Blog", "access_token": "pt2"},
                            ]
                        },
                    ),
                }
            )
        )
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("facebook", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        accounts = [a for a in db.added if isinstance(a, SocialAccount)]
        user_acct = next(a for a in accounts if a.account_id == "fb-1")
        pages = [a for a in accounts if a.account_id in ("pg1", "pg2")]
        assert user_acct.platform == "facebook" and user_acct.account_type == "user"
        assert len(pages) == 2
        assert all(p.account_type == "page" and p.is_business for p in pages)
        assert all(p.parent_account_id == user_acct.id for p in pages)
        assert user_acct.scopes == ["public_profile", "email", "pages_show_list"]
        assert db.commits >= 2  # main commit + pages commit

    async def test_facebook_callback_existing_page_updated(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        existing_page = SocialAccount(
            team_id=team_id,
            platform="facebook",
            account_id="pg1",
            username="old",
            status="revoked",
            meta_data={},
        )
        http = _FakeAsyncHTTPClient(
            self._fb_routes(
                **{
                    f"{self._FB}/me/accounts": _FakeResp(
                        200,
                        {"data": [{"id": "pg1", "name": "cloudless.gr", "access_token": "pt_new"}]},
                    ),
                }
            )
        )
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()], accounts=[existing_page])
        state = sign_oauth_state({"t": str(team_id)})
        await auth.oauth_callback("facebook", state=state, db=db, code="c")
        assert existing_page.status == "active"
        assert existing_page.username == "cloudless.gr"
        assert existing_page.meta_data["page_token"] == "pt_new"
        page_adds = [a for a in db.added if isinstance(a, SocialAccount) and a.account_id == "pg1"]
        assert page_adds == []  # updated, not re-created

    async def test_facebook_callback_me_error_400(self, monkeypatch, _silence_connect_email):
        http = _FakeAsyncHTTPClient(self._fb_routes(**{f"{self._FB}/me": _FakeResp(200, {"error": {"message": "bad token"}})}))
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("facebook", state=state, db=FakeDB(), code="c")
        assert e.value.status_code == 400
        assert "Facebook /me failed" in e.value.detail

    async def test_facebook_ig_onboarding_discovers_ig_account(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        http = _FakeAsyncHTTPClient(
            self._fb_routes(
                **{
                    f"{self._FB}/me/accounts": _FakeResp(
                        200,
                        {
                            "data": [
                                {
                                    "id": "pg1",
                                    "name": "cloudless.gr",
                                    "access_token": "pt1",
                                    "instagram_business_account": {
                                        "id": "ig-9",
                                        "username": "cloudless.gr",
                                        "name": "Cloudless",
                                        "profile_picture_url": "igpic",
                                    },
                                }
                            ]
                        },
                    ),
                }
            )
        )
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id), "p": "instagram-onboarding"})
        out = await auth.oauth_callback("facebook", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "instagram" and acct.account_id == "ig-9"
        assert acct.username == "cloudless.gr"
        assert "instagram_content_publish" in acct.scopes

    async def test_facebook_ig_onboarding_page_backed_fallback(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        http = _FakeAsyncHTTPClient(
            self._fb_routes(
                **{
                    f"{self._FB}/me/accounts": _FakeResp(
                        200,
                        {"data": [{"id": "pg1", "name": "P", "access_token": "pt1"}]},
                    ),
                    f"{self._FB}/pg1/page_backed_instagram_accounts": _FakeResp(
                        200,
                        {"data": [{"id": "ig-pb", "username": "cloudless.gr", "name": "Cloudless"}]},
                    ),
                }
            )
        )
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id), "p": "instagram-onboarding"})
        await auth.oauth_callback("facebook", state=state, db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "instagram" and acct.account_id == "ig-pb"

    async def test_facebook_ig_onboarding_no_ig_400(self, monkeypatch, _silence_connect_email):
        http = _FakeAsyncHTTPClient(
            self._fb_routes(
                **{
                    f"{self._FB}/me/accounts": _FakeResp(200, {"data": [{"id": "pg1", "access_token": "pt"}]}),
                    f"{self._FB}/pg1/page_backed_instagram_accounts": _FakeResp(200, {"data": []}),
                }
            )
        )
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4()), "p": "instagram-onboarding"})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("facebook", state=state, db=FakeDB(), code="c")
        assert "no Instagram Business account" in e.value.detail

    async def test_whatsapp_callback_discovers_waba_and_phones(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        http = _FakeAsyncHTTPClient(
            self._fb_routes(
                **{
                    f"{self._FB}/me/businesses": _FakeResp(200, {"data": [{"id": "biz1", "name": "Cloudless"}]}),
                    f"{self._FB}/biz1/owned_whatsapp_business_accounts": _FakeResp(200, {"data": [{"id": "waba1"}]}),
                    f"{self._FB}/waba1/phone_numbers": _FakeResp(
                        200,
                        {
                            "data": [
                                {
                                    "id": "ph1",
                                    "display_phone_number": "+30 555",
                                    "verified_name": "Cloudless",
                                    "quality_rating": "GREEN",
                                }
                            ]
                        },
                    ),
                }
            )
        )
        monkeypatch.setattr(auth, "facebook_client", self._fb_client())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id), "p": "whatsapp"})
        out = await auth.oauth_callback("facebook", state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "whatsapp"
        assert acct.meta_data["waba_id"] == "waba1"
        assert acct.meta_data["phone_numbers"][0]["id"] == "ph1"
        assert "whatsapp_business_messaging" in acct.scopes
        # No Facebook Page accounts should be created for a WhatsApp connect
        page_adds = [a for a in db.added if isinstance(a, SocialAccount) and a.platform == "facebook" and a.account_type == "page"]
        assert page_adds == []


class TestInstagram2Callback:
    pytestmark = pytest.mark.asyncio

    def _ig2_http(self, ll_post=None, ll_get=None, profile=None):
        """Route token exchange + LL exchange + profile fetch."""
        routes_post = {
            "https://api.instagram.com/oauth/access_token": _FakeResp(200, {"user_id": "ig-42", "access_token": "short_ig"}),
            "https://graph.instagram.com/v26.0/access_token": (ll_post or _FakeResp(200, {"access_token": "ll_ig", "expires_in": 5184000})),
        }
        routes_get = {
            "https://graph.instagram.com/access_token": (ll_get or _FakeResp(200, {"access_token": "ll_ig", "expires_in": 5184000})),
            "https://graph.instagram.com/ig-42": (
                profile or _FakeResp(200, {"id": "ig-42", "username": "cloudless.gr", "account_type": "BUSINESS", "media_count": 12})
            ),
        }

        class _C(_FakeAsyncHTTPClient):
            async def get(self, url, **kw):
                for p, r in routes_get.items():
                    if url.startswith(p):
                        return r
                return _FakeResp(404, {})

            async def post(self, url, **kw):
                for p, r in routes_post.items():
                    if url.startswith(p):
                        return r
                return _FakeResp(404, {})

        return _C({})

    async def test_ig2_happy_creates_business_account(self, monkeypatch, _silence_connect_email):
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: self._ig2_http())
        db = FakeDB()
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        out = await auth.instagram2_callback(state=state, db=db, code="c")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "instagram" and acct.account_id == "ig-42"
        assert acct.username == "cloudless.gr" and acct.is_business
        assert acct.account_type == "business"
        assert acct.meta_data["login_type"] == "business_login"
        assert acct.token_expires_at is not None
        assert "instagram_business_basic" in acct.scopes

    async def test_ig2_ll_fallback_get_attempt(self, monkeypatch, _silence_connect_email):
        # POST attempt fails → documented GET attempt succeeds
        http = self._ig2_http(
            ll_post=_FakeResp(404, {"error": {"message": "does not exist"}}),
        )
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB()
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        out = await auth.instagram2_callback(state=state, db=db, code="c")
        assert "connected successfully" in out["message"]

    async def test_ig2_ll_exchange_total_failure_502(self, monkeypatch, _silence_connect_email):
        http = self._ig2_http(
            ll_post=_FakeResp(500, {"error": {"message": "x"}}),
            ll_get=_FakeResp(500, {"error": {"message": "y"}}),
        )
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_callback(state=state, db=FakeDB(), code="c")
        assert e.value.status_code == 502
        assert "long-lived token exchange failed" in e.value.detail

    async def test_ig2_existing_account_meta_scrub(self, monkeypatch, _silence_connect_email):
        from app.core.security import encrypt_token

        existing = SocialAccount(
            team_id=uuid.uuid4(),
            platform="instagram",
            account_id="ig-42",
            username="old",
            status="revoked",
            access_token_enc=encrypt_token("x"),
            meta_data={"instagram_token_status": "expired", "reconnect_required": True},
        )
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: self._ig2_http())
        db = FakeDB(accounts=[existing])
        state = sign_oauth_state({"t": str(existing.team_id)})
        await auth.instagram2_callback(state=state, db=db, code="c")
        assert existing.status == "active" and existing.username == "cloudless.gr"
        assert "instagram_token_status" not in existing.meta_data
        assert "reconnect_required" not in existing.meta_data
        assert "instagram_token_expires_at" in existing.meta_data

    async def test_ig2_no_code_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_callback(state="x", db=FakeDB(), code=None)
        assert e.value.status_code == 400

    async def test_ig2_bad_state_400(self):
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_callback(state="bogus", db=FakeDB(), code="c")
        assert e.value.status_code == 400


class TestLinkedInSyncOrgs:
    pytestmark = pytest.mark.asyncio

    async def test_no_account_404(self):
        db = FakeDB()
        with pytest.raises(HTTPException) as e:
            await auth.linkedin_sync_orgs(db=db, current_user=_user())
        assert e.value.status_code == 404

    async def test_happy_path(self, monkeypatch):
        from app.core.security import encrypt_token

        acct = SocialAccount(
            team_id=uuid.uuid4(),
            platform="linkedin",
            account_id="li-1",
            access_token_enc=encrypt_token("tok"),
            refresh_token_enc=encrypt_token("rt"),
            scopes=["rw_organization_admin"],
            meta_data={"account_type": "person"},
        )
        http = _FakeAsyncHTTPClient(
            {
                "https://api.linkedin.com/rest/organizationAcls": _FakeResp(200, {"elements": []}),
            }
        )
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        synced_acct = SimpleNamespace(id=uuid.uuid4(), display_name="Org", account_id="777")
        monkeypatch.setattr(auth, "_sync_linkedin_organizations", AsyncMock(return_value=[synced_acct]))
        db = FakeDB(accounts=[acct])
        db.execute = AsyncMock(return_value=_Result([acct]))
        out = await auth.linkedin_sync_orgs(db=db, current_user=_user())
        assert out["synced"] == 1
        assert out["organizations"][0]["display_name"] == "Org"
        assert out["raw_acl_response"] == {"elements": []}

    async def test_acl_error_propagates(self, monkeypatch):
        from app.core.security import encrypt_token

        acct = SocialAccount(
            team_id=uuid.uuid4(),
            platform="linkedin",
            account_id="li-1",
            access_token_enc=encrypt_token("tok"),
            meta_data={},
        )
        http = _FakeAsyncHTTPClient(
            {
                "https://api.linkedin.com/rest/organizationAcls": _FakeResp(401, {"message": "expired"}),
            }
        )
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(accounts=[acct])
        db.execute = AsyncMock(return_value=_Result([acct]))
        with pytest.raises(HTTPException) as e:
            await auth.linkedin_sync_orgs(db=db, current_user=_user())
        assert e.value.status_code == 401


class TestRbacHelpers:
    pytestmark = pytest.mark.asyncio

    async def test_get_user_role(self):
        db = FakeDB()
        db.execute = AsyncMock(return_value=_Result(UserRole.ADMIN))
        assert await auth.get_user_role(_user(), db) == UserRole.ADMIN
        db.execute = AsyncMock(return_value=_Result(None))
        assert await auth.get_user_role(_user(), db) == UserRole.VIEWER

    async def test_require_role_allows_and_denies(self):
        checker = auth.require_role(auth.UserRole.EDITOR)
        db = FakeDB()
        u = _user()
        db.execute = AsyncMock(return_value=_Result(auth.UserRole.ADMIN))
        assert await checker(current_user=u, db=db) is u
        db.execute = AsyncMock(return_value=_Result(auth.UserRole.VIEWER))
        with pytest.raises(HTTPException) as e:
            await checker(current_user=u, db=db)
        assert e.value.status_code == 403

    async def test_log_action_writes_audit(self):
        db = FakeDB()
        db.execute = AsyncMock(return_value=_Result(uuid.uuid4()))
        await auth.log_action(db, user=_user(), action="login", resource_type="session", detail="ok", ip_address="1.2.3.4")
        assert len(db.added) == 1
        entry = db.added[0]
        assert entry.action == "login" and entry.user_email == "u@x.io"

    async def test_log_action_no_team_noop(self):
        db = FakeDB()
        db.execute = AsyncMock(return_value=_Result(None))
        await auth.log_action(db, user=_user(), action="x", resource_type="y")
        assert db.added == []


class TestMetaDataDeletion:
    pytestmark = pytest.mark.asyncio

    def _signed(self, payload, secret="appsecret"):
        import base64 as b64
        import hashlib as hl
        import hmac as hm

        body = b64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
        sig = b64.urlsafe_b64encode(hm.new(secret.encode(), body.encode(), hl.sha256).digest()).rstrip(b"=").decode()
        return f"{sig}.{body}"

    def _req(self, payload, secret="appsecret"):
        body = json.dumps({"signed_request": self._signed(payload, secret)})
        r = AsyncMock()
        r.body = AsyncMock(return_value=body.encode())
        return r

    async def test_invalid_payload_400(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", "s")
        r = AsyncMock()
        r.body = AsyncMock(return_value=b"not-json")
        with pytest.raises(HTTPException) as e:
            await auth.meta_data_deletion_callback(r)
        assert e.value.status_code == 400

    async def test_bad_signature_403(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", "s")
        r = self._req({"user_id": "u1"}, secret="wrong")
        with pytest.raises(HTTPException) as e:
            await auth.meta_data_deletion_callback(r)
        assert e.value.status_code == 403

    async def test_no_user_id_400(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", "appsecret")
        r = self._req({"algorithm": "HMAC-SHA256"})
        with pytest.raises(HTTPException) as e:
            await auth.meta_data_deletion_callback(r)
        assert e.value.status_code == 400

    async def test_happy_deletes_accounts(self, monkeypatch):
        import asyncio

        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", "appsecret")
        acct = SimpleNamespace(id=uuid.uuid4(), team_id=uuid.uuid4(), account_id="u1")
        del_db = FakeDB(accounts=[acct])

        class _Factory:
            async def __aenter__(self):
                return del_db

            async def __aexit__(self, *a):
                return False

        import app.db.session as dbs

        monkeypatch.setattr(dbs, "async_session_maker", lambda: _Factory())
        r = self._req({"user_id": "u1", "page_id": "pg1"})
        out = await auth.meta_data_deletion_callback(r)
        assert out["confirmation_code"].startswith("deleted_")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(del_db.deleted) >= 1


# ---------------------------------------------------------------------------
# Coverage tails — helpers, oauth_callback branches, misc endpoints
# ---------------------------------------------------------------------------


class TestHelperTails:
    pytestmark = pytest.mark.asyncio

    async def test_redis_client_factory(self, monkeypatch):
        import redis.asyncio as aioredis

        sentinel = object()
        monkeypatch.setattr(aioredis, "from_url", lambda url, **kw: sentinel)
        assert await auth._redis_client() is sentinel

    async def test_tiktok_oauth_client_verifier_and_refresh(self, monkeypatch):
        client = auth.tiktok_client
        sent = []
        fake_http = SimpleNamespace(build_request=lambda method, url, data=None, headers=None: data)

        class _Ctx:
            async def __aenter__(self):
                return fake_http

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(client, "get_httpx_client", lambda: _Ctx())

        async def _send(c, req, auth=None, exc_class=None):
            sent.append(req)
            return SimpleNamespace()

        monkeypatch.setattr(client, "send_request", _send)
        monkeypatch.setattr(client, "get_json", lambda r, exc_class=None: {"access_token": "at"})
        tok = await client.get_access_token("code", "uri", code_verifier="v")
        assert tok["access_token"] == "at"
        assert sent[-1]["code_verifier"] == "v"
        await client.refresh_token("rt")
        assert sent[-1]["grant_type"] == "refresh_token"
        assert sent[-1]["refresh_token"] == "rt"

    async def test_get_current_user_paths(self, monkeypatch):
        u = _user()
        db = FakeDB(users=[u])
        monkeypatch.setattr(auth, "decode_token", lambda t: {"type": "access", "sub": str(u.id)})
        assert await auth.get_current_user(token="t", db=db) is u
        for payload in (None, {"type": "access"}, {"type": "access", "sub": str(uuid.uuid4())}):
            monkeypatch.setattr(auth, "decode_token", lambda t, p=payload: p)
            with pytest.raises(HTTPException):
                await auth.get_current_user(token="t", db=db)

    async def test_get_current_user_optional_paths(self, monkeypatch):
        u = _user()
        db = FakeDB(users=[u])
        bearer = StarletteRequest(
            {
                "type": "http",
                "method": "GET",
                "path": "/x",
                "headers": [(b"authorization", b"Bearer tok")],
            }
        )
        assert await auth.get_current_user_optional(_request(), db) is None
        monkeypatch.setattr(auth, "decode_token", lambda t: None)
        assert await auth.get_current_user_optional(bearer, db) is None
        monkeypatch.setattr(auth, "decode_token", lambda t: {"type": "access"})
        assert await auth.get_current_user_optional(bearer, db) is None
        monkeypatch.setattr(auth, "decode_token", lambda t: {"type": "access", "sub": str(u.id)})
        assert await auth.get_current_user_optional(bearer, db) is u

    async def test_register_welcome_email_failure(self, monkeypatch):
        import app.services.email_templates as et

        monkeypatch.setattr(
            et,
            "send_welcome_email",
            lambda u: (_ for _ in ()).throw(RuntimeError("mail down")),
        )
        db = FakeDB()
        out = await auth.register(
            _request(),
            auth.UserCreate(email="w@x.io", password="pw123456", name="N"),
            db,
        )
        assert out.email == "w@x.io"

    async def test_update_profile_email(self):
        u = _user()
        await auth.update_profile(auth.UpdateProfileRequest(email="n@y.io"), u, FakeDB())
        assert u.email == "n@y.io"

    async def test_forgot_password_cors_fallback_and_debug(self, monkeypatch):
        u = _user()
        monkeypatch.setattr(auth.settings, "CORS_ORIGINS_STR", "https://app.x.io")
        sent = []
        import asyncio as _a

        monkeypatch.setattr(_a, "create_task", lambda coro: sent.append(coro))
        import app.services.email_templates as et

        async def fake_send(user, link):
            sent.append(link)

        monkeypatch.setattr(et, "send_password_reset_email", fake_send)
        monkeypatch.setattr(auth.settings, "DEBUG", True)
        out = await auth.forgot_password(_request(), auth.ForgotPasswordRequest(email=u.email), FakeDB(users=[u]))
        assert "debug_token" in out
        await sent[0]  # run the captured email coroutine
        assert sent[1].startswith("https://app.x.io/reset-password")

    async def test_forgot_password_email_send_failure(self, monkeypatch):
        import app.services.email_templates as et

        monkeypatch.setattr(
            et,
            "send_password_reset_email",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("smtp down")),
        )
        u = _user()
        monkeypatch.setattr(auth.settings, "DEBUG", False)
        out = await auth.forgot_password(_request(), auth.ForgotPasswordRequest(email=u.email), FakeDB(users=[u]))
        assert "reset link" in out["message"]

    async def test_reset_password_user_gone_400(self):
        tok = create_reset_token({"sub": str(uuid.uuid4()), "email": "x@y.io"})
        with pytest.raises(HTTPException) as e:
            await auth.reset_password(
                _request(),
                auth.ResetPasswordRequest(token=tok, new_password="newpass99"),
                FakeDB(),
            )
        assert e.value.status_code == 400

    async def test_sync_linkedin_orgs_edges(self):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            id=uuid.uuid4(),
            team_id=team_id,
            platform="linkedin",
            account_id="555",
            username=None,
            status="active",
            account_type="organization",
            access_token_enc=auth.encrypt_token("old"),
            scopes=[],
            meta_data={},
        )
        elements = [
            {"organization": "urn:li:organization:"},
            {"organization": "urn:li:organization:999"},
            {"organization": "urn:li:organization:555"},
        ]

        class _R:
            def __init__(self, status=200, data=None):
                self.status_code = status
                self._d = data or {}

            def json(self):
                return self._d

        class _H:
            async def get(self, url, **kw):
                if "organizationAcls" in url:
                    return _R(200, {"elements": elements})
                if "organizations/999" in url:
                    return _R(404)
                return _R(200, {"name": {"localized": {"en_US": "Org Five"}}})

        db = FakeDB(accounts=[existing])
        out = await auth._sync_linkedin_organizations(
            db=db,
            team_id=team_id,
            access_token="at",
            refresh_token="rt",
            scopes=["w_organization_social"],
            http=_H(),
        )
        # FakeDB matches on team_id, so every org element resolves to the
        # same existing account — the update path runs twice.
        assert len(out) == 2
        assert existing.display_name == "Org Five"


class TestOAuthCallbackTails:
    pytestmark = pytest.mark.asyncio

    async def test_instagram2_delegate(self, monkeypatch):
        called = {}

        async def fake_ig2(**kw):
            called.update(kw)
            return {"message": "ok"}

        monkeypatch.setattr(auth, "instagram2_callback", fake_ig2)
        out = await auth.oauth_callback("instagram2", state="s", db=FakeDB(), code="c")
        assert out == {"message": "ok"}
        assert called["state"] == "s"

    async def test_linkedin_org_sync_failure_continues(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.linkedin.com/v2/userinfo": _FakeResp(200, {"sub": "li-1", "email": "u@x.io", "given_name": "T", "family_name": "B"}),
            }
        )
        monkeypatch.setattr(auth, "linkedin_client", FakeClient())
        monkeypatch.setattr(auth.settings, "LINKEDIN_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "_sync_linkedin_organizations", AsyncMock(side_effect=RuntimeError("org sync down")))
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback("linkedin", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        assert "connected successfully" in out["message"]

    async def test_twitter_fetch_generic_400(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient({"https://api.x.com/2/users/me": _FakeResp(500, {})})
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state=state, db=FakeDB(), code="c")
        assert "X profile fetch failed (HTTP 500)" in e.value.detail

    async def test_twitter_no_user_id_400(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient({"https://api.x.com/2/users/me": _FakeResp(200, {"data": {"username": "x"}})})
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("twitter", state=state, db=FakeDB(), code="c")
        assert "no user id" in e.value.detail

    async def test_facebook_default_scopes(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}  # no "scope" → default list

        from app.services.meta_graph import facebook_graph_url as fbu

        http = _FakeAsyncHTTPClient(
            {
                fbu("me/accounts"): _FakeResp(200, {"data": []}),
                fbu("oauth/access_token"): _FakeResp(200, {"access_token": "ll"}),
                fbu("me"): _FakeResp(200, {"id": "fb1", "name": "F"}),
            }
        )
        monkeypatch.setattr(auth, "facebook_client", FakeClient())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "cid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback("facebook", state=sign_oauth_state({"t": str(uuid.uuid4())}), db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert "public_profile" in acct.scopes
        assert "connected successfully" in out["message"]

    async def test_threads_me_falls_back_to_token_user_id(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at", "user_id": "tt-77"}

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.threads.net/access_token": _FakeResp(200, {"access_token": "ll", "expires_in": 100}),
                "https://graph.threads.net/me": _FakeResp(200, {}),
            }
        )
        monkeypatch.setattr(auth, "threads_client", FakeClient())
        monkeypatch.setattr(auth.settings, "THREADS_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "THREADS_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback("threads", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "tt-77"
        assert "connected successfully" in out["message"]

    async def test_threads_me_no_id_no_fallback_400(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}  # no user_id

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.threads.net/access_token": _FakeResp(200, {"access_token": "ll"}),
                "https://graph.threads.net/me": _FakeResp(200, {}),
            }
        )
        monkeypatch.setattr(auth, "threads_client", FakeClient())
        monkeypatch.setattr(auth.settings, "THREADS_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "THREADS_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("threads", state=state, db=FakeDB(), code="c")
        assert e.value.status_code == 400

    async def test_instagram_page_backed_fallback(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        from app.services.meta_graph import facebook_graph_url as fbu

        http = _FakeAsyncHTTPClient(
            {
                fbu("me/accounts"): _FakeResp(200, {"data": [{"id": "p1", "access_token": "pt"}]}),
                fbu("oauth/access_token"): _FakeResp(200, {"access_token": "ll"}),
                fbu("p1/page_backed_instagram_accounts"): _FakeResp(200, {"data": [{"id": "ig9", "username": "cl", "name": "Cloudless"}]}),
                fbu("me"): _FakeResp(200, {"id": "fb1", "name": "F"}),
            }
        )
        monkeypatch.setattr(auth, "instagram_client", FakeClient())
        monkeypatch.setattr(auth.settings, "INSTAGRAM_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "cid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback("instagram", state=sign_oauth_state({"t": str(uuid.uuid4())}), db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "ig9"
        assert "connected successfully" in out["message"]

    async def test_instagram_business_manager_fallback(self, monkeypatch, _silence_connect_email):
        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        from app.services.meta_graph import facebook_graph_url as fbu

        http = _FakeAsyncHTTPClient(
            {
                fbu("me/accounts"): _FakeResp(200, {"data": [{"id": "p1"}]}),
                fbu("me/businesses"): _FakeResp(200, {"data": [{"id": "b1"}]}),
                fbu("b1/instagram_accounts"): _FakeResp(200, {"data": [{"id": "ig10", "username": "cl"}]}),
                fbu("oauth/access_token"): _FakeResp(200, {"access_token": "ll"}),
                fbu("p1/page_backed_instagram_accounts"): _FakeResp(200, {"data": []}),
                fbu("me"): _FakeResp(200, {"id": "fb1", "name": "F"}),
            }
        )
        monkeypatch.setattr(auth, "instagram_client", FakeClient())
        monkeypatch.setattr(auth.settings, "INSTAGRAM_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "cid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback("instagram", state=sign_oauth_state({"t": str(uuid.uuid4())}), db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "ig10"
        assert "connected successfully" in out["message"]

    async def test_tiktok_scope_list_and_gated_fields(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "tt_at", "open_id": "oid-9"}

        http = _FakeAsyncHTTPClient(
            {
                "https://open.tiktokapis.com/v2/user/info/": _FakeResp(200, {"data": {"user": {"open_id": "oid-9", "display_name": "C"}}}),
            }
        )
        monkeypatch.setattr(auth, "tiktok_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TIKTOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback(
            "tiktok",
            state=sign_oauth_state({"t": str(team_id)}),
            db=db,
            code="c",
            granted_scopes=["user.info.profile", "user.info.stats"],
        )
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert "user.info.profile" in acct.scopes
        assert "connected successfully" in out["message"]

    async def test_tiktok_scope_string_branch(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "tt_at", "open_id": "oid-8"}

        http = _FakeAsyncHTTPClient(
            {
                "https://open.tiktokapis.com/v2/user/info/": _FakeResp(200, {"data": {"user": {"open_id": "oid-8", "display_name": "C"}}}),
            }
        )
        monkeypatch.setattr(auth, "tiktok_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TIKTOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        out = await auth.oauth_callback(
            "tiktok",
            state=sign_oauth_state({"t": str(team_id)}),
            db=db,
            code="c",
            granted_scopes="custom.scope, video.publish",
        )
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert "custom.scope" in acct.scopes
        assert "connected successfully" in out["message"]

    async def test_tiktok_update_prunes_revoked_scope_meta(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            id=uuid.uuid4(),
            team_id=team_id,
            platform="tiktok",
            account_id="oid-1",
            username="cl",
            status="active",
            account_type="person",
            access_token_enc=auth.encrypt_token("old"),
            meta_data={"follower_count": 5, "bio_description": "b"},
            scopes=[],
        )

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "tt_at", "open_id": "oid-1", "refresh_token": "rtt"}

        http = _FakeAsyncHTTPClient(
            {
                "https://open.tiktokapis.com/v2/user/info/": _FakeResp(200, {"data": {"user": {"open_id": "oid-1", "display_name": "C"}}}),
            }
        )
        monkeypatch.setattr(auth, "tiktok_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TIKTOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()], accounts=[existing])
        out = await auth.oauth_callback("tiktok", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        assert "follower_count" not in existing.meta_data
        assert "bio_description" not in existing.meta_data
        assert "connected successfully" in out["message"]

    async def test_linkedin_update_sets_person_meta(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            id=uuid.uuid4(),
            team_id=team_id,
            platform="linkedin",
            account_id="li-1",
            username="x",
            status="active",
            account_type="person",
            access_token_enc=auth.encrypt_token("old"),
            scopes=[],
            meta_data={},
        )

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.linkedin.com/v2/userinfo": _FakeResp(200, {"sub": "li-1", "email": "u@x.io"}),
            }
        )
        monkeypatch.setattr(auth, "linkedin_client", FakeClient())
        monkeypatch.setattr(auth.settings, "LINKEDIN_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "_sync_linkedin_organizations", AsyncMock(return_value=[]))
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()], accounts=[existing])
        out = await auth.oauth_callback("linkedin", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        assert existing.meta_data["author_urn"] == "urn:li:person:li-1"
        assert "connected successfully" in out["message"]

    async def test_whatsapp_update_meta(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            id=uuid.uuid4(),
            team_id=team_id,
            platform="whatsapp",
            account_id="fb9",
            username="wa",
            status="active",
            account_type="business",
            access_token_enc=auth.encrypt_token("old"),
            scopes=[],
            meta_data={},
        )

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        from app.services.meta_graph import facebook_graph_url as fbu

        http = _FakeAsyncHTTPClient(
            {
                fbu("me/accounts"): _FakeResp(200, {"data": []}),
                fbu("me/businesses"): _FakeResp(200, {"data": [{"id": "b1", "name": "Biz"}]}),
                fbu("b1/owned_whatsapp_business_accounts"): _FakeResp(200, {"data": [{"id": "w1"}]}),
                fbu("w1/phone_numbers"): _FakeResp(200, {"data": [{"id": "pn1", "display_phone_number": "+1"}]}),
                fbu("oauth/access_token"): _FakeResp(200, {"access_token": "ll"}),
                fbu("me"): _FakeResp(200, {"id": "fb9", "name": "F"}),
            }
        )
        monkeypatch.setattr(auth, "facebook_client", FakeClient())
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "cid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()], accounts=[existing])
        state = sign_oauth_state({"t": str(team_id), "p": "whatsapp"})
        out = await auth.oauth_callback("facebook", state=state, db=db, code="c")
        assert existing.meta_data["waba_id"] == "w1"
        assert "connected successfully" in out["message"]

    async def test_instagram_update_meta(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        existing = SocialAccount(
            id=uuid.uuid4(),
            team_id=team_id,
            platform="instagram",
            account_id="ig9",
            username="cl",
            status="active",
            account_type="business",
            access_token_enc=auth.encrypt_token("old"),
            scopes=[],
            meta_data={},
        )

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        from app.services.meta_graph import facebook_graph_url as fbu

        http = _FakeAsyncHTTPClient(
            {
                fbu("me/accounts"): _FakeResp(
                    200,
                    {
                        "data": [
                            {
                                "id": "p1",
                                "access_token": "pt",
                                "instagram_business_account": {"id": "ig9", "username": "cl"},
                            }
                        ]
                    },
                ),
                fbu("oauth/access_token"): _FakeResp(200, {"access_token": "ll"}),
                fbu("me"): _FakeResp(200, {"id": "fb1", "name": "F"}),
            }
        )
        monkeypatch.setattr(auth, "instagram_client", FakeClient())
        monkeypatch.setattr(auth.settings, "INSTAGRAM_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "cid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", "cs")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()], accounts=[existing])
        out = await auth.oauth_callback("instagram", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        assert existing.meta_data["account_type"] is not None
        assert "connected successfully" in out["message"]

    async def test_owner_notification_sent(self, monkeypatch, _silence_connect_email):
        team_id = uuid.uuid4()
        owner = _user(id=team_id)
        owner.notification_preferences = {"email_account_connected": True}

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.x.com/2/users/me": _FakeResp(200, {"data": {"id": "1", "username": "x", "name": "X"}}),
            }
        )
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[owner])
        out = await auth.oauth_callback("twitter", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        assert "connected successfully" in out["message"]

    async def test_owner_notification_failure_tolerated(self, monkeypatch):
        team_id = uuid.uuid4()
        owner = _user(id=team_id)
        owner.notification_preferences = {"email_account_connected": True}
        import app.services.email_templates as et

        monkeypatch.setattr(
            et,
            "send_account_connected_email",
            lambda *a: (_ for _ in ()).throw(RuntimeError("smtp down")),
        )

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://api.x.com/2/users/me": _FakeResp(200, {"data": {"id": "1", "username": "x", "name": "X"}}),
            }
        )
        monkeypatch.setattr(auth, "twitter_client", FakeClient())
        monkeypatch.setattr(auth.settings, "TWITTER_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[owner])
        out = await auth.oauth_callback("twitter", state=sign_oauth_state({"t": str(team_id)}), db=db, code="c")
        assert "connected successfully" in out["message"]


class TestCallbackTails:
    pytestmark = pytest.mark.asyncio

    async def test_instagram2_token_exchange_400(self, monkeypatch):
        http = _FakeAsyncHTTPClient({"https://api.instagram.com/oauth/access_token": _FakeResp(400, {"err": 1})})
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_callback(state=state, db=FakeDB(), code="c")
        assert "token exchange failed" in e.value.detail

    async def test_instagram2_ll_json_failure_502(self, monkeypatch):
        class _RaisingResp:
            status_code = 200
            text = "broken"

            def json(self):
                raise ValueError("not json")

        http = _FakeAsyncHTTPClient(
            {
                "https://api.instagram.com/oauth/access_token": _FakeResp(200, {"user_id": "ig1", "access_token": "at"}),
                "https://graph.instagram.com/v26.0/access_token": _RaisingResp(),
                "https://graph.instagram.com/access_token": _RaisingResp(),
            }
        )
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        monkeypatch.setattr(auth.settings, "INSTAGRAM2_CLIENT_SECRET", "cs")
        state = sign_oauth_state({"t": str(uuid.uuid4())})
        with pytest.raises(HTTPException) as e:
            await auth.instagram2_callback(state=state, db=FakeDB(), code="c")
        assert e.value.status_code == 502

    async def test_linkedin_sync_orgs_decrypt_fail_400(self):
        acct = SocialAccount(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            platform="linkedin",
            account_id="linkedin",
            username="x",
            status="active",
            account_type="person",
            access_token_enc="not-bytes",
            scopes=[],
            meta_data={"account_type": "person"},
        )
        with pytest.raises(HTTPException) as e:
            await auth.linkedin_sync_orgs(db=FakeDB(accounts=[acct]), current_user=_user())
        assert e.value.status_code == 400


class TestDataDeletionTails:
    pytestmark = pytest.mark.asyncio

    @staticmethod
    def _signed(payload, secret="appsecret"):
        body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
        sig = base64.urlsafe_b64encode(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        return f"{sig}.{body}"

    def _req(self, payload, secret="appsecret"):
        body = json.dumps({"signed_request": self._signed(payload, secret)})
        r = AsyncMock()
        r.body = AsyncMock(return_value=body.encode())
        return r

    async def test_no_app_secret_500(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", None)
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", None)
        r = AsyncMock()
        r.body = AsyncMock(return_value=b"{}")
        with pytest.raises(HTTPException) as e:
            await auth.meta_data_deletion_callback(r)
        assert e.value.status_code == 500

    async def test_missing_signed_request_400(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", "s")
        r = AsyncMock()
        r.body = AsyncMock(return_value=b'{"x": 1}')
        with pytest.raises(HTTPException) as e:
            await auth.meta_data_deletion_callback(r)
        assert e.value.status_code == 400

    async def test_page_accounts_deleted(self, monkeypatch):
        import asyncio

        monkeypatch.setattr(auth.settings, "FACEBOOK_APP_SECRET", "appsecret")
        user_acct = SimpleNamespace(id=uuid.uuid4(), team_id=uuid.uuid4(), account_id="u1")
        page_acct = SimpleNamespace(id=uuid.uuid4(), team_id=uuid.uuid4(), account_id="pg1")
        del_db = FakeDB(accounts=[user_acct, page_acct])

        class _Factory:
            async def __aenter__(self):
                return del_db

            async def __aexit__(self, *a):
                return False

        import app.db.session as dbs

        monkeypatch.setattr(dbs, "async_session_maker", lambda: _Factory())
        r = self._req({"user_id": "u1", "page_id": "pg1"})
        await auth.meta_data_deletion_callback(r)
        for _ in range(4):
            await asyncio.sleep(0)
        assert user_acct in del_db.deleted and page_acct in del_db.deleted


class TestInstagramUnifiedLogin:
    pytestmark = pytest.mark.asyncio

    _FB = "https://graph.facebook.com/v26.0"

    def _settings(self, monkeypatch):
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_ID", "fbid")
        monkeypatch.setattr(auth.settings, "FACEBOOK_CLIENT_SECRET", "fbsecret")
        monkeypatch.setattr(auth.settings, "FACEBOOK_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth.settings, "INSTAGRAM_CONFIG_ID", "cfg123")
        monkeypatch.setattr(auth.settings, "INSTAGRAM_FALLBACK_ACCOUNT_IDS", "")

    def _routes(self, *, assigned=None, scopes=None):
        return {
            f"{self._FB}/oauth/access_token": _FakeResp(200, {"access_token": "su_at"}),
            f"{self._FB}/debug_token": _FakeResp(
                200,
                {
                    "data": {
                        "is_valid": True,
                        "app_id": "fbid",
                        "user_id": "sys-1",
                        "expires_at": 0,
                        "scopes": scopes
                        or [
                            "instagram_basic",
                            "instagram_content_publish",
                            "instagram_manage_comments",
                            "instagram_manage_engagement",
                        ],
                    }
                },
            ),
            f"{self._FB}/me/assigned_instagram_accounts": _FakeResp(
                200,
                {"data": assigned if assigned is not None else [{"id": "ig-1", "username": "cloudless.gr"}]},
            ),
            f"{self._FB}/me": _FakeResp(200, {"id": "sys-1", "name": "Cloudless system user", "client_business_id": "biz-1"}),
            f"{self._FB}/ig-1": _FakeResp(
                200,
                {"id": "ig-1", "username": "cloudless.gr", "name": "Cloudless", "profile_picture_url": "igpic"},
            ),
            f"{self._FB}/17890000000000001": _FakeResp(
                200,
                {"id": "17890000000000001", "username": "cloudless.gr", "name": "Cloudless", "profile_picture_url": "igpic"},
            ),
        }

    async def test_authorize_url_uses_config_id_prompt_and_no_scope(self, monkeypatch):
        self._settings(monkeypatch)
        out = await auth.oauth_authorize("instagram-unified", uuid.uuid4(), _user())
        url = out["authorization_url"]
        assert "config_id=cfg123" in url
        assert "prompt=login" in url
        assert "override_default_response_type=true" in url
        assert "response_type=code" in url
        assert "scope=" not in url

    async def test_callback_stores_verified_system_user_scopes_and_account(self, monkeypatch, _silence_connect_email):
        self._settings(monkeypatch)
        http = _FakeAsyncHTTPClient(self._routes())
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        team_id = uuid.uuid4()
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id), "p": "instagram-unified"})
        out = await auth.oauth_callback("facebook", state=state, db=db, code="code-1")
        assert "connected successfully" in out["message"]
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.platform == "instagram"
        assert acct.account_id == "ig-1"
        assert acct.username == "cloudless.gr"
        assert "instagram_manage_engagement" in acct.scopes
        assert acct.token_expires_at is None  # expires_at=0 means non-expiring
        assert acct.meta_data["login_type"] == "unified_login"
        assert acct.meta_data["token_kind"] == "business_integration_system_user"
        assert acct.meta_data["client_business_id"] == "biz-1"
        assert acct.meta_data["scopes_verified"] is True
        assert acct.meta_data["permissions_state"] == "complete"

    async def test_callback_fallback_account_probe_when_assignment_empty(self, monkeypatch, _silence_connect_email):
        self._settings(monkeypatch)
        monkeypatch.setattr(auth.settings, "INSTAGRAM_FALLBACK_ACCOUNT_IDS", "17890000000000001")
        http = _FakeAsyncHTTPClient(self._routes(assigned=[]))
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(uuid.uuid4()), "p": "instagram-unified"})
        await auth.oauth_callback("facebook", state=state, db=db, code="code-1")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "17890000000000001"
        assert "assigned_instagram_accounts empty" in acct.meta_data["unified_login_warnings"][0]

    async def test_callback_missing_engagement_is_not_invented(self, monkeypatch, _silence_connect_email):
        self._settings(monkeypatch)
        http = _FakeAsyncHTTPClient(self._routes(scopes=["instagram_basic"]))
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(uuid.uuid4()), "p": "instagram-unified"})
        await auth.oauth_callback("facebook", state=state, db=db, code="code-1")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.scopes == ["instagram_basic"]
        assert "instagram_manage_engagement" not in acct.scopes
        assert acct.meta_data["permissions_state"] == "missing_instagram_manage_engagement"

    async def test_callback_invalid_debug_token_400(self, monkeypatch):
        self._settings(monkeypatch)
        routes = self._routes()
        routes[f"{self._FB}/debug_token"] = _FakeResp(200, {"data": {"is_valid": False}})
        http = _FakeAsyncHTTPClient(routes)
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        state = sign_oauth_state({"t": str(uuid.uuid4()), "p": "instagram-unified"})
        with pytest.raises(HTTPException) as e:
            await auth.oauth_callback("facebook", state=state, db=FakeDB(), code="code-1")
        assert e.value.status_code == 400
        assert "invalid Unified Login token" in e.value.detail

class TestInstagramCallbackDictPicture:
    pytestmark = pytest.mark.asyncio

    async def test_personal_fallback_reads_picture_data_url(
        self, monkeypatch, _silence_connect_email
    ):
        # No IG business account on pages or businesses; fb_info carries a
        # dict-shaped picture -> the dict branch supplies avatar_url.
        team_id = uuid.uuid4()

        class FakeClient:
            async def get_access_token(self, *a, **kw):
                return {"access_token": "fb_at"}

        http = _FakeAsyncHTTPClient(
            {
                "https://graph.facebook.com/v26.0/me/accounts": _FakeResp(
                    200, {"data": [{"id": "pg-1", "access_token": "pt"}]}
                ),
                "https://graph.facebook.com/v26.0/me/businesses": _FakeResp(
                    200, {"data": [{"id": "biz-1"}]}
                ),
                "https://graph.facebook.com/v26.0/biz-1/instagram_accounts": _FakeResp(
                    200, {"data": []}
                ),
                "https://graph.facebook.com/v26.0/pg-1/page_backed_instagram_accounts": _FakeResp(
                    200, {"data": []}
                ),
                "https://graph.facebook.com/v26.0/me": _FakeResp(
                    200,
                    {
                        "id": "fb-7",
                        "name": "Person",
                        "picture": {"data": {"url": "fbpic"}},
                    },
                ),
                "https://graph.facebook.com/v26.0/oauth/access_token": _FakeResp(
                    200, {"access_token": "ll_at"}
                ),
            }
        )
        monkeypatch.setattr(auth, "instagram_client", FakeClient())
        monkeypatch.setattr(auth.settings, "INSTAGRAM_REDIRECT_URI", "https://x/cb")
        monkeypatch.setattr(auth, "SafeAsyncClient", lambda *a, **kw: http)
        db = FakeDB(users=[_user()])
        state = sign_oauth_state({"t": str(team_id)})
        out = await auth.oauth_callback("instagram", state=state, db=db, code="c")
        acct = next(a for a in db.added if isinstance(a, SocialAccount))
        assert acct.account_id == "fb-7" and acct.avatar_url == "fbpic"
        assert "connected" in out["message"]
