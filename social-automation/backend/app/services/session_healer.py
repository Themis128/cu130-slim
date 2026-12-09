"""Self-healing session manager — keeps every social platform connected.

Runs from the ``heal_sessions`` Celery task (hourly) and on demand via
``POST /api/v1/ops/session-heal``. For each transport layer it probes the
live session, attempts the cheapest recovery path, persists fresh cookies
to Postgres/volumes, and alerts Slack only when human action is required.

Recovery ladder per platform (cheapest → most invasive):

- **linkedin** (sidecar :9225)
    1. Clear the in-memory 429 circuit if stale (>6h past expiry).
    2. ``GET /session`` probe — healthy → export cookies → sync
       ``meta_data.browser_storage_state`` on all linkedin accounts.
    3. Dead → credential ``POST /login`` (``LINKEDIN_EMAIL`` /
       ``LINKEDIN_PASSWORD``). LinkedIn answers with an app push /
       SMS 2FA checkpoint; the page auto-advances when the owner taps
       "Yes" in the LinkedIn app, so we poll briefly then park a
       ``pending_2fa`` flag and alert once. Cross-browser cookie
       transplant does NOT work — LinkedIn fingerprints ``li_at`` and
       revokes it globally when it shows up under a different browser.
- **facebook** (sidecar :9226)
    1. ``GET /session/validate`` deep-check → healthy → export + sync.
    2. Dead → re-inject stored ``browser_storage_state`` (same-browser
       restores are accepted — unlike LinkedIn) → re-validate → alert
       noVNC if still dead.
- **bridge platforms** (facebook, instagram, threads, twitter, tiktok on
  the shared browser-novnc :9223)
    1. ``POST /session/start`` (X-Platform tagged) — the persistent
       profile often still holds cookies; the detection loop flips the
       session to ``done`` within seconds.
    2. Still waiting → platform recovery:
       - ``threads``: Instagram-SSO bootstrap — navigate the IG-SSO login
         variant, click "Continue with Instagram" + the account card.
       - ``instagram``/``twitter``: ``/session/login`` with stored
         credentials from the secret store.
       - ``facebook``/``tiktok``: inject stored cookies
         (``browser_storage_state`` / ``TIKTOK_SESSION_ID``) via
         ``POST /session/cookies`` then navigate-verify.
    3. Still waiting → Slack alert with the noVNC URL (24h cooldown).

Every probe honours the bridge busy-hold protocol (X-Platform header,
409 = contended → skipped this run) and never logs secret material —
cookie names only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.models.social_account import SocialAccount

logger = logging.getLogger(__name__)

# Wake-proxy aware: env vars point at stack-ops in compose so the hourly
# sweep wakes idle-slept containers on connect; direct hostnames have no
# DNS entry while a container is slept.
LINKEDIN_SIDECAR_URL = os.getenv("LINKEDIN_BROWSER_SIDECAR_URL", "http://linkedin-browser-sidecar:9225")
FACEBOOK_SIDECAR_URL = os.getenv("FACEBOOK_BROWSER_SIDECAR_URL", "http://facebook-browser-sidecar:9226")
BRIDGE_URL = os.getenv("BROWSER_BRIDGE_URL", "http://browser-novnc:9223")

_ALERT_TTL = 24 * 3600  # Slack cooldown per platform
_LI_PENDING_KEY = "session_healer:linkedin_pending_2fa"
_ALERT_KEY = "session_healer:alerted:{platform}"

# Bridge platforms and how we verify a logged-in state after navigation.
# login_marker = JS that is truthy ONLY on the logged-out/login page.
BRIDGE_PLATFORMS: dict[str, dict[str, str]] = {
    "facebook": {
        "nav": "https://www.facebook.com/",
        "login_marker": '!!document.querySelector("input[name=email]")',
    },
    "instagram": {
        "nav": "https://www.instagram.com/",
        "login_marker": '!!document.querySelector("input[name=username]")',
    },
    "threads": {
        "nav": "https://www.threads.net/",
        "login_marker": 'location.pathname.includes("/login")',
    },
    "twitter": {
        "nav": "https://x.com/home",
        "login_marker": 'location.pathname.includes("/i/flow/login") || !!document.querySelector("input[autocomplete=username]")',
    },
    "tiktok": {
        "nav": "https://www.tiktok.com/",
        "login_marker": '!!document.querySelector("[data-e2e=login-button]") && !document.querySelector("[data-e2e=profile-icon]")',
    },
    "skool": {
        # Community page redirects to /login or /about when logged out;
        # logged-in it stays on the community/classroom path.
        "nav": "https://www.skool.com/sofia-kakkava-coaching",
        "login_marker": 'location.pathname.startsWith("/login") || location.pathname.endsWith("/about") || !!document.querySelector("input[type=password]")',
    },
}

# Bridge platforms whose site config extracts no cookies — 'done' status
# alone is the logged-in signal (cookies_found stays [] and would
# otherwise never satisfy the poll/healthy checks).
_SESSION_ONLY_PLATFORMS = {"skool"}

THREADS_SSO_URL = "https://www.threads.com/login/?show_toa_choice_screen=false&variant=toa_ig"


async def _get_redis() -> Any:
    import redis.asyncio as aioredis

    return aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)


@asynccontextmanager
async def _worker_db():
    engine = create_async_engine(get_settings().DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _alert(platform: str, text: str) -> None:
    """Slack-alert once per platform per 24h while it stays broken."""
    try:
        r = await _get_redis()
        try:
            if await r.set(_ALERT_KEY.format(platform=platform), "1", nx=True, ex=_ALERT_TTL):
                from app.services.slack_notifications import (
                    post_alert_to_slack,
                    session_heal_buttons,
                )

                alert_text = text[:2000]
                blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": alert_text}}]
                blocks += session_heal_buttons()
                await post_alert_to_slack(alert_text, blocks=blocks)
        finally:
            await r.aclose()
    except Exception:
        logger.debug("session healer alert failed for %s", platform, exc_info=True)


async def _alert_recovered(platform: str, text: str) -> None:
    """Notify once when a previously-broken platform comes back."""
    try:
        r = await _get_redis()
        try:
            had_alert = await r.delete(_ALERT_KEY.format(platform=platform))
            if had_alert:
                from app.services.slack_notifications import post_alert_to_slack

                await post_alert_to_slack(text[:2000])
        finally:
            await r.aclose()
    except Exception:
        logger.debug("session healer recovery notice failed for %s", platform, exc_info=True)


async def _clear_dead_marker(platform: str) -> None:
    """Drop the bridge pollers' verified-dead marker for a recovered platform.

    ``BrowserBridgeClient.ensure_session`` short-circuits on
    ``browser_bridge:dead:{platform}`` after a probe verifies a logged-out
    state. The marker never hides a live session (cheap status checks run
    first), but deleting on a confirmed heal keeps the semantics honest.
    """
    try:
        r = await _get_redis()
        try:
            await r.delete(f"browser_bridge:dead:{platform}")
        finally:
            await r.aclose()
    except Exception:
        logger.debug("dead-marker clear failed for %s", platform, exc_info=True)


async def _secret(name: str) -> str:
    """Read a login credential from the secret store (never logs values)."""
    try:
        from app.services.secret_store import secret_store

        return (await secret_store.get(name)) or ""
    except Exception:
        return ""


def _env(name: str) -> str:
    return os.environ.get(name, "")


# ── DB sync helpers ────────────────────────────────────────────────────────


async def _sync_storage_state(platform: str, storage_state: dict) -> int:
    """Persist a Playwright storage_state to all accounts of a platform."""
    updated = 0
    async with _worker_db() as db:
        result = await db.execute(select(SocialAccount).where(SocialAccount.platform == platform))
        for account in result.scalars().all():
            meta = dict(account.meta_data or {})
            meta["browser_storage_state"] = storage_state
            meta["session_healed_at"] = datetime.now(UTC).isoformat()
            account.meta_data = meta
            flag_modified(account, "meta_data")
            updated += 1
        await db.commit()
    return updated


async def _sync_browser_cookies(platform: str, cookies: dict[str, str]) -> int:
    """Persist a name→value cookie map on all accounts of a platform."""
    from urllib.parse import unquote

    from app.core.security import encrypt_field

    updated = 0
    async with _worker_db() as db:
        result = await db.execute(select(SocialAccount).where(SocialAccount.platform == platform))
        for account in result.scalars().all():
            meta = dict(account.meta_data or {})
            meta["browser_cookies"] = cookies
            meta["session_healed_at"] = datetime.now(UTC).isoformat()
            # Instagram's publish ladder reads private_api_session_id (the
            # aiograpi sidecar credential), not browser_cookies — refresh it
            # from the same extraction so a healed web session also heals
            # private-API publishing. sessionid arrives URL-encoded.
            if platform == "instagram":
                sid = unquote(cookies.get("sessionid") or "")
                if sid:
                    meta["private_api_session_id"] = encrypt_field(sid)
                if cookies.get("csrftoken"):
                    meta["private_api_csrf_token"] = cookies["csrftoken"]
                if cookies.get("ds_user_id"):
                    meta["private_api_ds_user_id"] = cookies["ds_user_id"]
                if account.status == "revoked":
                    account.status = "active"
            account.meta_data = meta
            flag_modified(account, "meta_data")
            updated += 1
        await db.commit()
    return updated


async def _load_storage_state(platform: str) -> dict | None:
    async with _worker_db() as db:
        result = await db.execute(select(SocialAccount).where(SocialAccount.platform == platform))
        for account in result.scalars().all():
            state = (account.meta_data or {}).get("browser_storage_state")
            if state and state.get("cookies"):
                return state
    return None


async def _platforms_with_accounts() -> set[str]:
    async with _worker_db() as db:
        result = await db.execute(select(SocialAccount.platform).where(SocialAccount.status.in_(["active", "expired"])))
        return {row[0] for row in result.all()}


async def _account_username(platform: str) -> str:
    async with _worker_db() as db:
        result = await db.execute(
            select(SocialAccount.username).where(
                SocialAccount.platform == platform,
                SocialAccount.status == "active",
            )
        )
        return result.scalars().first() or ""


# ── LinkedIn sidecar ───────────────────────────────────────────────────────


async def _li_sync_cookies() -> None:
    """Export the live cookie jar and persist to both LinkedIn accounts."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(f"{LINKEDIN_SIDECAR_URL}/debug/all-cookies")
        resp.raise_for_status()
        cookies = resp.json().get("cookies", {})
    if not cookies.get("li_at"):
        return
    cookie_list = [
        {
            "name": n,
            "value": v,
            "domain": ".linkedin.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        }
        for n, v in cookies.items()
    ]
    await _sync_storage_state("linkedin", {"cookies": cookie_list, "origins": []})
    try:
        from app.services.secret_store import secret_store

        await secret_store.set("LINKEDIN_COOKIE", cookies["li_at"], "LinkedIn li_at session cookie (auto-refreshed)")
    except Exception:
        logger.debug("LINKEDIN_COOKIE store update failed", exc_info=True)


async def _li_logged_in() -> bool:
    async with httpx.AsyncClient(timeout=90.0) as client:
        resp = await client.get(f"{LINKEDIN_SIDECAR_URL}/session")
        return bool(resp.json().get("logged_in"))


async def _fetch_li_code_gmail(minutes: int = 15) -> str | None:
    """Pull the newest LinkedIn verification code out of the login mailbox
    (baltzakis.themis@gmail.com) via the Gmail API — same env creds as
    notify_archive. Codes land within seconds of LinkedIn sending them.
    """
    import base64
    import re

    cid = os.environ.get("GMAIL_OAUTH_CLIENT_ID", "")
    secret = os.environ.get("GMAIL_OAUTH_CLIENT_SECRET", "")
    rtok = os.environ.get("GMAIL_REFRESH_TOKEN", "")
    if not (cid and secret and rtok):
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            tok = (
                await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "client_id": cid,
                        "client_secret": secret,
                        "refresh_token": rtok,
                        "grant_type": "refresh_token",
                    },
                )
            ).json()["access_token"]
            auth = {"Authorization": f"Bearer {tok}"}
            lst = (
                await client.get(
                    "https://gmail.googleapis.com/gmail/v1/users/me/messages",
                    params={
                        "q": f"from:linkedin newer_than:{minutes}m",
                        "maxResults": 10,
                    },
                    headers=auth,
                )
            ).json()
            for m in lst.get("messages", []):
                full = (
                    await client.get(
                        f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{m['id']}",
                        params={"format": "full"},
                        headers=auth,
                    )
                ).json()
                subj = " ".join(h.get("value", "") for h in (full.get("payload", {}).get("headers") or []) if h.get("name", "").lower() == "subject")
                if not re.search(r"code|verif|sign.?in|security", subj, re.I):
                    continue

                def _bodies(p):
                    if p.get("mimeType", "").startswith("text/") and p.get("body", {}).get("data"):
                        yield p["body"]["data"]
                    for part in p.get("parts") or []:
                        yield from _bodies(part)

                blob = ""
                for b64 in _bodies(full.get("payload", {})):
                    try:
                        blob += base64.urlsafe_b64decode(b64 + "==").decode("utf-8", "replace")
                    except Exception:
                        pass
                m2 = re.search(r"(?:code|is)[^0-9]{0,40}\b(\d{4,8})\b", blob, re.I) or re.search(r"\b(\d{6})\b", blob)
                if m2:
                    return m2.group(1)
    except Exception as exc:  # noqa: BLE001
        logger.info("linkedin code fetch failed: %s", exc)
    return None


async def _heal_linkedin(stats: dict) -> None:
    # While the scrape throttle is on, do not probe /session (navigates
    # /feed) or attempt credential logins — each hit deepens the flag.
    from app.core.config import get_settings

    if get_settings().LINKEDIN_SCRAPE_PAUSED:
        stats["linkedin"]["status"] = "paused"
        return

    r = await _get_redis()
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            health = (await client.get(f"{LINKEDIN_SIDECAR_URL}/health")).json()

        stats["linkedin"]["sidecar_up"] = health.get("status") == "ok"
        if not stats["linkedin"]["sidecar_up"]:
            stats["linkedin"]["status"] = "sidecar_down"
            await _alert(
                "linkedin",
                "*LinkedIn sidecar is down* — browser automation paused.\n• Fix: `docker compose restart linkedin-browser-sidecar`",
            )
            return

        # Persisted rate-limit circuit is open. Three cases:
        #  - `until` already passed but the file is still on disk → clear it.
        #  - reason contains "session_dead" → the sidecar's recovery nav saw
        #    a login/authwall bounce, so the stored session is dead. POST
        #    /login is allowed while the circuit is open and clears it on
        #    success — skip the session probe (it would 429 anyway) and go
        #    straight to the credential-login ladder below.
        #  - anything else → respect the cooldown; every early probe that
        #    still hits LinkedIn-side throttling re-trips the circuit.
        until = health.get("rate_limit_until")
        reason = health.get("rate_limit_reason") or ""
        session_dead = False
        if health.get("rate_limited"):
            if until and time.time() * 1000 > until:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    await client.post(f"{LINKEDIN_SIDECAR_URL}/session/clear-rate-limit")
                stats["linkedin"]["rate_limit_cleared"] = True
            elif "session_dead" in reason:
                session_dead = True
            else:
                stats["linkedin"]["status"] = "rate_limited"
                return

        if not session_dead and await _li_logged_in():
            stats["linkedin"]["status"] = "healthy"
            await _li_sync_cookies()
            await r.delete(_LI_PENDING_KEY)
            await _alert_recovered("linkedin", "*LinkedIn session is back* — sidecar logged in again.")
            return

        # A previous /login may be sitting on an approved 2FA checkpoint —
        # the probe above already re-checked it, so fall through to login.
        email = _env("LINKEDIN_EMAIL") or await _secret("LINKEDIN_EMAIL")
        password = _env("LINKEDIN_PASSWORD") or await _secret("LINKEDIN_PASSWORD")
        if not email or not password:
            stats["linkedin"]["status"] = "needs_manual_login"
            await _alert(
                "linkedin",
                "*LinkedIn session expired and no credentials are configured* — log in via the sidecar or set LINKEDIN_EMAIL/LINKEDIN_PASSWORD.",
            )
            return

        pending = await r.get(_LI_PENDING_KEY)
        if pending:
            # Already alerted and an /login checkpoint is outstanding —
            # don't re-trigger (each retry sends a new SMS/push).
            stats["linkedin"]["status"] = "pending_2fa"
            return

        # Two-phase login: /login/start walks the post-submit challenge
        # tree (device-approval wall → "verify another way" → method
        # select → send code) and parks on the PIN page with the browser
        # kept alive; /login/verify submits the code on that same page.
        # "email" method routes the code to the login mailbox, which
        # _fetch_li_code_gmail reads via the Gmail API — fully unattended.
        async with httpx.AsyncClient(timeout=150.0) as client:
            resp = await client.post(
                f"{LINKEDIN_SIDECAR_URL}/login/start",
                json={"username": email, "password": password, "method": "email"},
            )
            login = resp.json()

        if login.get("logged_in"):
            stats["linkedin"]["status"] = "recovered"
            await _li_sync_cookies()
            await _alert_recovered(
                "linkedin",
                "*LinkedIn session recovered* — credential login succeeded.",
            )
            return

        if login.get("two_factor_required") or login.get("stage") == "enter_code":
            # A code was sent to the login mailbox — give Gmail a few
            # seconds, fetch it, submit on the parked PIN page.
            verified = False
            for _ in range(4):
                await asyncio.sleep(8)
                code = await _fetch_li_code_gmail()
                if not code:
                    continue
                async with httpx.AsyncClient(timeout=60.0) as client:
                    v = (
                        await client.post(
                            f"{LINKEDIN_SIDECAR_URL}/login/verify",
                            json={"code": code},
                        )
                    ).json()
                if v.get("logged_in"):
                    verified = True
                    break
            if verified:
                stats["linkedin"]["status"] = "recovered"
                await _li_sync_cookies()
                await _alert_recovered(
                    "linkedin",
                    "*LinkedIn session recovered* — email code verified, logged in.",
                )
                return
            # Fallback: LinkedIn may have pushed to a signed-in device —
            # the checkpoint auto-advances if the owner taps "Yes".
            for _ in range(18):
                await asyncio.sleep(5)
                if await _li_logged_in():
                    stats["linkedin"]["status"] = "recovered"
                    await _li_sync_cookies()
                    await _alert_recovered(
                        "linkedin",
                        "*LinkedIn session recovered* — 2FA approved, logged in.",
                    )
                    return
            await r.set(_LI_PENDING_KEY, "1", ex=_ALERT_TTL)
            stats["linkedin"]["status"] = "pending_2fa"
            await _alert(
                "linkedin",
                "*LinkedIn needs a verification step*\n"
                "• A sign-in was attempted — approve it in the LinkedIn mobile app.\n"
                "• The email-code lane tried the login mailbox and found no usable code — share the SMS/code if one arrived.",
            )
            return

        stats["linkedin"]["status"] = "needs_manual_login"
        await _alert(
            "linkedin",
            f"*LinkedIn login failed* — `{str(login.get('error') or login.get('message'))[:200]}`\n• Log in via the sidecar or check stored credentials.",
        )
    except Exception as exc:
        stats["linkedin"]["status"] = "error"
        stats["linkedin"]["error"] = str(exc)[:200]
        logger.warning("LinkedIn heal failed: %s", exc, exc_info=True)
    finally:
        await r.aclose()


# ── Facebook sidecar ───────────────────────────────────────────────────────


async def _heal_facebook_sidecar(stats: dict) -> None:
    slot = stats["facebook_sidecar"]
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.get(f"{FACEBOOK_SIDECAR_URL}/session/validate")
            data = resp.json()

        if data.get("logged_in") and not data.get("profile_picker"):
            slot["status"] = "healthy"
            async with httpx.AsyncClient(timeout=30.0) as client:
                cookies = (await client.get(f"{FACEBOOK_SIDECAR_URL}/profile/cookies")).json()
            jar = cookies.get("cookies", cookies)
            if isinstance(jar, dict) and jar:
                # Never persist i_user — it is Facebook's "acting as Page"
                # switch cookie. If the live browser happens to be in Page
                # context at heal time, syncing it back makes every later
                # set_session restore land on the Page: personal-profile
                # posts then compose as the Page and fail personal-feed
                # verification (2026-12-09 incident).
                cookie_list = [
                    {
                        "name": n,
                        "value": v,
                        "domain": ".facebook.com",
                        "path": "/",
                        "secure": True,
                        "sameSite": "Lax",
                    }
                    for n, v in jar.items()
                    if n != "i_user"
                ]
                slot["accounts_synced"] = await _sync_storage_state("facebook", {"cookies": cookie_list, "origins": []})
            await _alert_recovered("facebook_sidecar", "*Facebook sidecar session is back* — logged in again.")
            return

        # Dead → try re-injecting the stored storage_state (same-browser
        # restores work on Facebook, unlike LinkedIn's fingerprinted li_at).
        state = await _load_storage_state("facebook")
        if state:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    f"{FACEBOOK_SIDECAR_URL}/session",
                    json={"storage_state": state, "verify": True},
                )
                result = resp.json()
            if result.get("logged_in"):
                slot["status"] = "recovered"
                await _alert_recovered(
                    "facebook_sidecar",
                    "*Facebook sidecar session recovered* via stored cookies.",
                )
                return

        slot["status"] = "needs_manual_login"
        await _alert(
            "facebook_sidecar",
            "*Facebook sidecar session is dead* — stored cookies rejected.\n"
            "• Fix: log in via the shared browser bridge (noVNC) so the "
            "persistent profile refreshes, or re-run the session transplant.",
        )
    except Exception as exc:
        slot["status"] = "error"
        slot["error"] = str(exc)[:200]
        logger.warning("Facebook sidecar heal failed: %s", exc, exc_info=True)


# ── Shared browser bridge ──────────────────────────────────────────────────


async def _bridge_call(
    path: str,
    platform: str,
    body: dict | None = None,
    timeout: float = 60.0,
    base_url: str | None = None,
) -> tuple[int, dict]:
    """POST (or GET) a bridge endpoint, tagged with X-Platform.

    ``base_url`` overrides the shared bridge — e.g. the dedicated
    facebook-engagement-browser — without changing default behavior.
    """
    method = "POST" if body is not None else "GET"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.request(
            method,
            f"{base_url or BRIDGE_URL}{path}",
            json=body,
            headers={"X-Platform": platform},
        )
        try:
            return resp.status_code, resp.json()
        except Exception:
            return resp.status_code, {}


async def _bridge_eval(platform: str, expression: str) -> Any:
    code, data = await _bridge_call("/session/evaluate", platform, {"expression": expression}, timeout=30.0)
    if code == 200:
        return data.get("result")
    return None


async def _bridge_poll_done(platform: str, seconds: int = 45) -> bool:
    """Wait for the bridge detection loop to flip the session to done."""
    for _ in range(seconds // 3):
        _, status = await _bridge_call("/session/status", platform, timeout=15.0)
        if (
            status.get("platform") == platform
            and status.get("status") in ("active", "done")
            and (status.get("cookies_found") or platform in _SESSION_ONLY_PLATFORMS)
        ):
            return True
        await asyncio.sleep(3)
    return False


async def _bridge_extract(platform: str) -> bool:
    code, data = await _bridge_call("/session/extract", platform, {}, timeout=60.0)
    found = data.get("cookies_found") or list((data.get("cookies") or {}).keys())
    # Session-only platforms extract zero cookies by design — 'done' is
    # the signal, nothing to sync.
    session_only = platform in _SESSION_ONLY_PLATFORMS
    if code == 200 and (found or session_only):
        cookies = data.get("cookies") or {}
        if cookies:
            await _sync_browser_cookies(platform, cookies)
        return True
    return False


async def _bridge_verify_not_login(platform: str) -> bool:
    """Navigate the platform home and confirm we are NOT on a login page."""
    nav = BRIDGE_PLATFORMS[platform]["nav"]
    code, _ = await _bridge_call("/session/navigate", platform, {"url": nav}, timeout=90.0)
    if code != 200:
        return False
    await asyncio.sleep(3)
    marker = await _bridge_eval(platform, BRIDGE_PLATFORMS[platform]["login_marker"])
    return marker is False  # marker truthy means still on the login page


async def _bootstrap_threads_via_instagram() -> bool:
    """Drive the Threads IG-SSO flow: login → Continue with Instagram →
    account card → feed. Requires a live instagram session in the same
    shared browser profile."""
    code, _ = await _bridge_call(
        "/session/navigate",
        "threads",
        {"url": THREADS_SSO_URL},
        timeout=90.0,
    )
    if code != 200:
        return False
    await asyncio.sleep(5)
    # Dismiss a cookie banner if present, then click the SSO button.
    await _bridge_eval(
        "threads",
        "(()=>{const b=[...document.querySelectorAll('button')].find(x=>/allow|accept|decline optional/i.test(x.textContent));if(b)b.click();return true})()",
    )
    await asyncio.sleep(2)
    code, _ = await _bridge_call(
        "/session/click",
        "threads",
        {"selector": "div[role=button],button,a", "text": "Continue with Instagram"},
        timeout=30.0,
    )
    if code != 200:
        return False
    await asyncio.sleep(6)
    # SSO page renders the Instagram account card — click it.
    text = await _bridge_eval("threads", "document.body.innerText.slice(0,500)")
    if not text or "Threads" not in str(text):
        return False
    code, _ = await _bridge_call(
        "/session/click",
        "threads",
        {"selector": "div[role=button]", "text": "Continue to Threads"},
        timeout=30.0,
    )
    if code != 200:
        # Fallback: click the account card (shows the IG handle).
        username = await _account_username("instagram") or "instagram"
        code, _ = await _bridge_call(
            "/session/click",
            "threads",
            {"selector": "div[role=button],button,a", "text": username.lstrip("@")},
            timeout=30.0,
        )
        if code != 200:
            return False
    await asyncio.sleep(8)
    marker = await _bridge_eval("threads", BRIDGE_PLATFORMS["threads"]["login_marker"])
    return marker is False


async def _bridge_login(platform: str, username: str, password: str) -> bool:
    """Credential login through the bridge's /session/login handler.

    The endpoint fills username/password on the *current* page — callers
    must already have ``/session/start``ed the platform so its login page
    is loaded.
    """
    code, data = await _bridge_call(
        "/session/login",
        platform,
        {"username": username, "password": password},
        timeout=180.0,
    )
    if code != 200:
        return False
    status = str(data.get("status") or "")
    return status in ("logged_in", "active", "done") or bool(data.get("logged_in"))


async def _bridge_inject_cookies(
    platform: str,
    cookies: list[dict],
    base_url: str | None = None,
) -> bool:
    code, data = await _bridge_call("/session/cookies", platform, {"cookies": cookies}, timeout=30.0, base_url=base_url)
    return code == 200 and bool(data.get("added") or data.get("status") == "ok")


async def _recover_bridge_platform(platform: str) -> bool:
    """Platform-specific recovery after a session/start left us waiting."""
    if platform == "threads":
        return await _bootstrap_threads_via_instagram()

    if platform == "facebook":
        state = await _load_storage_state("facebook")
        if state and state.get("cookies"):
            if await _bridge_inject_cookies(platform, state["cookies"]):
                return await _bridge_verify_not_login(platform)
        return False

    if platform == "tiktok":
        session_id = await _secret("TIKTOK_SESSION_ID")
        if session_id:
            ok = await _bridge_inject_cookies(
                platform,
                [{"name": "sessionid", "value": session_id, "domain": ".tiktok.com", "path": "/", "secure": True}],
            )
            if ok:
                return await _bridge_verify_not_login(platform)
        return False

    if platform == "instagram":
        username = _env("INSTAGRAM_USERNAME") or await _secret("INSTAGRAM_USERNAME")
        password = _env("INSTAGRAM_PASSWORD") or await _secret("INSTAGRAM_PASSWORD")
        if username and password:
            return await _bridge_login(platform, username, password)
        return False

    if platform == "twitter":
        password = _env("TWITTER_LOGIN_PASSWORD") or await _secret("TWITTER_LOGIN_PASSWORD")
        username = await _account_username("twitter")
        if username and password:
            return await _bridge_login(platform, username.lstrip("@"), password)
        return False

    if platform == "skool":
        username = await _secret("SKOOL_EMAIL")
        password = await _secret("SKOOL_PASSWORD")
        if username and password:
            return await _bridge_login(platform, username, password)
        return False

    return False


async def _heal_bridge_platform(platform: str, stats: dict) -> None:
    slot = stats.setdefault(platform, {})
    try:
        # Current session already belongs to this platform and is done.
        _, status = await _bridge_call("/session/status", platform, timeout=15.0)
        if (
            status.get("platform") == platform
            and status.get("status") in ("active", "done")
            and (status.get("cookies_found") or platform in _SESSION_ONLY_PLATFORMS)
        ):
            slot["status"] = "healthy"
            await _clear_dead_marker(platform)
            return

        # A different platform's session is mid-flight on the shared bridge
        # (start/navigate/extract can hold it for minutes) — report contended
        # instead of forcing /session/start and serializing into timeouts.
        other = str(status.get("platform") or "")
        busy_state = str(status.get("status") or "")
        if other and other != platform and busy_state not in ("active", "done", "idle", ""):
            if busy_state == "error":
                # A dead session still owns the slot: the bridge released its
                # busy-hold on the error transition, but _state['platform']
                # stays set — without this stop every other platform reports
                # contended forever (CLO-18). Stop it, then fall through and
                # try /session/start for ourselves.
                await _bridge_call("/session/stop", other, {}, timeout=30.0)
                _, status = await _bridge_call("/session/status", platform, timeout=15.0)
                other = str(status.get("platform") or "")
                busy_state = str(status.get("status") or "")
                if other and other != platform and busy_state not in ("active", "done", "idle", ""):
                    slot["status"] = "contended"
                    slot["detail"] = f"bridge busy with {other} ({busy_state})"
                    return
            else:
                slot["status"] = "contended"
                slot["detail"] = f"bridge busy with {other} ({busy_state})"
                return

        code, started = await _bridge_call("/session/start", platform, {"platform": platform}, timeout=60.0)
        if code == 409:
            slot["status"] = "contended"
            return
        if code >= 400:
            slot["status"] = "error"
            slot["error"] = str(started)[:200]
            return

        # The persistent profile may already hold cookies — the detection
        # loop flips waiting → done within seconds in that case.
        if await _bridge_poll_done(platform):
            if await _bridge_extract(platform):
                slot["status"] = "healthy"
                await _clear_dead_marker(platform)
                await _alert_recovered(platform, f"*{platform.title()} bridge session is back* — logged in again.")
                return

        # Still waiting → attempt platform-specific recovery.
        if await _recover_bridge_platform(platform):
            await asyncio.sleep(3)
            if await _bridge_poll_done(platform, seconds=20):
                await _bridge_extract(platform)
                slot["status"] = "recovered"
                await _clear_dead_marker(platform)
                await _alert_recovered(
                    platform,
                    f"*{platform.title()} bridge session recovered* automatically.",
                )
                return
            # Recovery flow succeeded but detection hasn't flipped yet —
            # verify explicitly before giving up.
            if await _bridge_verify_not_login(platform):
                await _bridge_extract(platform)
                slot["status"] = "recovered"
                await _clear_dead_marker(platform)
                await _alert_recovered(
                    platform,
                    f"*{platform.title()} bridge session recovered* automatically.",
                )
                return

        slot["status"] = "needs_manual_login"
        await _alert(
            platform,
            f"*{platform.title()} browser session needs a manual login*\n"
            "• Open the noVNC viewer and log in: http://localhost:6080/novnc/vnc.html\n"
            f"• Platform: `{platform}` — the bridge will detect and persist the session.",
        )
    except Exception as exc:
        slot["status"] = "error"
        # ReadTimeout et al. stringify to "" — record the type so the digest
        # shows a diagnosable error instead of an empty string.
        slot["error"] = str(exc)[:200] or type(exc).__name__
        logger.warning("Bridge heal failed for %s: %s", platform, exc, exc_info=True)


# ── Orchestrator ───────────────────────────────────────────────────────────


async def heal_all_sessions() -> dict[str, Any]:
    """Sweep all browser transports and heal what can be healed."""
    stats: dict[str, Any] = {
        "linkedin": {},
        "facebook_sidecar": {},
        "checked_at": datetime.now(UTC).isoformat(),
    }

    # Distributed lock — overlapping heal runs would fight over the shared
    # bridge and double-fire LinkedIn /login (each sends a fresh push/SMS).
    r = await _get_redis()
    try:
        if not await r.set("session_healer:lock", "1", nx=True, ex=1500):
            stats["skipped"] = "another heal run in progress"
            return stats
    finally:
        await r.aclose()

    try:
        accounts = await _platforms_with_accounts()

        if "linkedin" in accounts:
            await _heal_linkedin(stats)
        if "facebook" in accounts:
            await _heal_facebook_sidecar(stats)

        for platform in ("facebook", "instagram", "threads", "twitter", "tiktok"):
            if platform in accounts:
                await _heal_bridge_platform(platform, stats)

        # Skool has no social_accounts row — it only feeds the VEC watcher.
        # Heal last (never ahead of publish lanes) and only when creds exist,
        # so a logged-out classroom self-recovers instead of alerting.
        if await _secret("SKOOL_EMAIL") and await _secret("SKOOL_PASSWORD"):
            await _heal_bridge_platform("skool", stats)
    finally:
        try:
            r = await _get_redis()
            await r.delete("session_healer:lock")
            await r.aclose()
        except Exception:
            pass

    stats["unhealthy"] = [
        k
        for k, v in stats.items()
        if isinstance(v, dict)
        and v.get("status")
        in (
            "needs_manual_login",
            "pending_2fa",
            "sidecar_down",
            "error",
        )
    ]
    logger.info("Session heal complete: %s", stats)
    return stats
