#!/usr/bin/env python3
"""HTTP bridge API for the browser-novnc container.

Exposes endpoints that the SocialAuto backend can call to:
  - Start a browser session for any social platform (opens login page)
  - Check session status (waiting / logged_in / cookies extracted)
  - Retrieve extracted cookies
  - Get the noVNC URL for embedding in the frontend iframe

The bridge runs on port 9223 inside the container.
"""

import asyncio
import base64
import contextvars
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    # Patchright: undetected drop-in Playwright (fixes Runtime.enable CDP leak,
    # removes automation flags). Falls back to stock Playwright if missing.
    from patchright.async_api import async_playwright
except ImportError:
    from playwright.async_api import async_playwright
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

COOKIE_DIR = Path(os.environ.get("BRIDGE_COOKIE_DIR", "/app/cookies"))
COOKIE_DIR.mkdir(parents=True, exist_ok=True)


def _safe_path_component(value: str | None, max_length: int = 128) -> str:
    """Reduce an untrusted string to a single safe path component."""
    if not value:
        return "unnamed"
    value = re.sub(r"[\x00-\x1f\\/]+", "_", str(value))
    value = re.sub(r"[^\w.\-]", "_", value)
    value = value.strip("._")
    if value in ("", ".", ".."):
        value = "unnamed"
    return value[:max_length]


def _cookie_file(*parts: str) -> Path:
    """Resolve a path under COOKIE_DIR; raise if it escapes the cookie root."""
    safe_parts = tuple(_safe_path_component(p) for p in parts)
    base = COOKIE_DIR.resolve()
    candidate = Path(base, *safe_parts).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Resolved path {candidate!r} escapes root {base!r}") from exc
    return candidate


def _is_instagram_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
        return host == "instagram.com" or host.endswith(".instagram.com")
    except Exception:
        return False

SITES = {
    "instagram": {
        "url": "https://www.instagram.com/accounts/login/",
        "success_patterns": ["instagram.com/?", "instagram.com/accounts/one_tap_app_login"],
        "cookies": ["sessionid", "csrftoken", "ds_user_id", "ig_did", "mid", "rur"],
    },
    "facebook": {
        "url": "https://www.facebook.com/login",
        "success_patterns": ["facebook.com/?sk=", "facebook.com/home", "facebook.com/?ref="],
        "cookies": ["c_user", "xs", "datr", "fr", "sb", "wd"],
    },
    "linkedin": {
        "url": "https://www.linkedin.com/login",
        "success_patterns": ["linkedin.com/feed", "linkedin.com/in/"],
        "cookies": ["li_at", "JSESSIONID", "liap", "bcookie", "bscookie", "lang"],
    },
    "tiktok": {
        "url": "https://www.tiktok.com/login",
        "success_patterns": ["tiktok.com/foryou", "tiktok.com/following"],
        "cookies": ["sessionid", "sid_tt", "uid_tt", "ttwid", "msToken", "passport_csrf_token"],
    },
    "twitter": {
        "url": "https://x.com/i/flow/login",
        "success_patterns": ["x.com/home", "x.com/compose"],
        "cookies": ["auth_token", "ct0", "twid", "kdt", "guest_id"],
    },
    "threads": {
        "url": "https://www.threads.com/login",
        "success_patterns": ["threads.net/@", "threads.net/home", "threads.com/@", "threads.com/home"],
        "cookies": ["sessionid", "csrftoken", "ds_user_id", "ig_did"],
    },
    "reddit": {
        "url": "https://www.reddit.com/login",
        "success_patterns": ["reddit.com/?", "reddit.com/home", "reddit.com/user/"],
        "cookies": ["reddit_session", "token", "loid", "csv"],
    },
    "youtube": {
        "url": "https://accounts.google.com/v3/signin/identifier?continue=https://www.youtube.com",
        "success_patterns": ["youtube.com/feed", "youtube.com/channel"],
        "cookies": ["SAPISID", "SSID", "HSID", "APISID", "SID", "LOGIN_INFO", "__Secure-3PSID"],
    },
    "pinterest": {
        "url": "https://www.pinterest.com/login/",
        "success_patterns": ["pinterest.com/?", "pinterest.com/home", "pinterest.com/ideas"],
        "cookies": ["_pinterest_sess", "csrftoken", "pinterest_ct", "auth_expires"],
    },
    "tumblr": {
        "url": "https://www.tumblr.com/login",
        "success_patterns": ["tumblr.com/dashboard", "tumblr.com/feed"],
        "cookies": ["pfs", "pfp", "user_props", "logging"],
    },
    "medium": {
        "url": "https://medium.com/m/signin",
        "success_patterns": ["medium.com/me", "medium.com/?source"],
        "cookies": ["sid", "uid", "sess", "__cf_bm"],
    },
    "skool": {
        "url": "https://www.skool.com/login",
        "success_patterns": [
            "skool.com/discovery",
            "skool.com/chats",
            "skool.com/feed",
            "skool.com/sofia",
        ],
        # No cookies needed — the session lives in the persistent
        # browser_profile volume; nothing downstream consumes extracts.
        "cookies": [],
    },
    "discord": {
        "url": "https://discord.com/login",
        "success_patterns": ["discord.com/channels", "discord.com/app"],
        "cookies": ["token", "discord_showcase", "__cfruid"],
    },
    "telegram": {
        "url": "https://web.telegram.org/a/",
        "success_patterns": ["web.telegram.org/a/#"],
        "cookies": ["stel_token", "tg_user", "sph_phone", "sph_hash"],
    },
    "whatsapp": {
        "url": "https://web.whatsapp.com/",
        "success_patterns": ["web.whatsapp.com/?", "web.whatsapp.com/#"],
        "cookies": ["wa_web_prefs", "wa_csrf_token"],
    },
}

# Global state for the active browser session
_state: dict[str, Any] = {
    "platform": None,
    "status": "idle",  # idle, waiting, logged_in, extracting, done, error
    "message": "",
    "playwright": None,
    "browser": None,
    "context": None,
    "page": None,
    "cookies": {},
    "lock": asyncio.Lock(),
    # Cross-platform hijack guard: tagged live-page interactions extend
    # busy_until under busy_owner; foreign-platform and untagged callers
    # get 409 while the hold is active. Untagged calls never set the hold,
    # so they can't lock themselves out — they're just unprotected.
    "busy_until": 0.0,
    "busy_owner": None,
    # When the current session entered "waiting" (login window opened).
    # A waiting session older than WAITING_TIMEOUT is treated as abandoned
    # and can be preempted by another platform's /session/start — otherwise
    # a poller that opens a login page nobody uses would block the browser
    # for the full 10-minute login-detection loop.
    "waiting_since": 0.0,
    # True when the waiting session was started for a human noVNC login —
    # grants INTERACTIVE_WAITING_TIMEOUT instead of WAITING_TIMEOUT.
    "interactive": False,
    # One-shot request flag consumed by _run_browser before navigation.
    "clear_cookies": False,
}


def _release_hold() -> None:
    """Clear the cross-platform busy-hold.

    Called whenever the session leaves an active state (stop, error) so a
    failed session never keeps foreign platforms out. A hold that outlives
    its session starves healer/poller probes for the full hold window and
    turns one dead login into platform-wide contention (CLO-18).
    """
    _state["busy_until"] = 0.0
    _state["busy_owner"] = None


# Seconds a platform keeps exclusive use of the browser after its last
# interaction. Long enough to cover a multi-step compose (navigate, type,
# attach, post) including slow media uploads; short enough that a crashed
# caller frees the browser for pollers within minutes.
BUSY_HOLD_SECONDS = float(os.environ.get("BRIDGE_BUSY_HOLD_SECONDS", "180"))

# Seconds a "waiting" session (login window open, nobody authenticated yet)
# may block other platforms before it is treated as abandoned and can be
# preempted. Must be long enough for a real human/service login via noVNC
# (~1-2 min) plus margin, short enough that a stale poller session can't
# starve publishers for the full 10-minute detection loop.
WAITING_TIMEOUT = float(os.environ.get("BRIDGE_WAITING_TIMEOUT", "300"))

# Interactive sessions (a human is logging in via noVNC) get a much longer
# abandoned-login window — typing creds, solving a captcha, or fetching a
# 2FA code legitimately takes longer than a poller's automated attempt.
# One hour covers long troubleshooting flows; an abandoned session still
# frees itself within the hour.
INTERACTIVE_WAITING_TIMEOUT = float(os.environ.get("BRIDGE_INTERACTIVE_TIMEOUT", "3600"))

# Seconds the login-detection loop waits for a success URL before tearing
# down the browser. Interactive sessions get INTERACTIVE_WAITING_TIMEOUT
# instead — a human doing 2FA/captcha or driving the browser to a
# non-platform site must not have the page killed mid-flow.
LOGIN_DETECT_SECONDS = float(os.environ.get("BRIDGE_LOGIN_DETECT_SECONDS", "600"))

# Busy-hold length for interactive sessions. While a human/agent is
# troubleshooting they pause to read and think — a 180s hold lets a poller
# steal the browser mid-thought. 15 min per interaction is long enough to
# protect real work, short enough that a forgotten session still frees.
INTERACTIVE_BUSY_HOLD = float(os.environ.get("BRIDGE_INTERACTIVE_BUSY_HOLD", "900"))

# Callers identify themselves with the X-Platform header; while the
# busy-hold is active only requests tagged with the owning platform may
# touch the page. Middleware copies the header into this contextvar so
# _ensure_live_page can enforce ownership without endpoint changes.
_req_platform: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "req_platform", default=None
)

app = FastAPI(title="Browser Bridge", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _platform_tag_middleware(request, call_next):
    token = _req_platform.set(request.headers.get("x-platform"))
    try:
        return await call_next(request)
    finally:
        _req_platform.reset(token)


async def _ensure_live_page():
    """Return a live Playwright page, recovering from a closed tab if possible.

    Persistent-context Chromium sometimes drops the active page while the
    context stays alive (daemon keepalive races, tab crashes). Callers used
    to treat a non-None ``_state['page']`` as valid and then hit
    ``Target page, context or browser has been closed``.
    """
    # Busy-hold enforcement: while a platform is actively using the
    # browser, only requests tagged with that platform (X-Platform header)
    # may touch the page. Foreign-platform and untagged calls get 409 —
    # this stops pollers steering the page mid-login/mid-compose.
    req_plat = _req_platform.get()
    busy_owner = _state.get("busy_owner")
    if (
        time.time() < _state.get("busy_until", 0.0)
        and req_plat != busy_owner
        and _state.get("status") != "error"
    ):
        raise HTTPException(
            409, f"Browser busy with {busy_owner or 'another'} session — try again shortly"
        )

    def _touch() -> None:
        if req_plat:
            hold = (
                INTERACTIVE_BUSY_HOLD
                if _state.get("interactive")
                else BUSY_HOLD_SECONDS
            )
            _state["busy_until"] = time.time() + hold
            _state["busy_owner"] = req_plat

    page = _state.get("page")
    if page is not None:
        try:
            if not page.is_closed():
                _touch()
                return page
        except Exception:
            pass

    context = _state.get("context")
    if context is None:
        raise HTTPException(400, "No active browser session")

    try:
        for candidate in list(context.pages):
            try:
                closed = candidate.is_closed()
            except Exception:
                continue
            if closed:
                continue
            _state["page"] = candidate
            _touch()
            return candidate

        page = await context.new_page()
        _state["page"] = page
        _touch()
        return page
    except HTTPException:
        raise
    except Exception as exc:
        _state["page"] = None
        _state["context"] = None
        _state["browser"] = None
        _state["status"] = "idle"
        _state["busy_until"] = 0.0
        _state["busy_owner"] = None
        _state["message"] = f"Browser session died: {exc}"
        raise HTTPException(
            400,
            "Browser session closed — restart via /session/start",
        ) from exc


async def _pick_visible(locator, timeout_ms: int = 10000):
    """Return the first *visible* match for a locator, waiting for mounts.

    React Native Web dialogs (Threads, IG edit sheets) render duplicate
    nodes — a hidden copy often precedes the live one, so ``.first`` can
    hit an element that is permanently disabled/invisible. We poll briefly
    for async mounts, then prefer the first candidate that reports visible.
    """
    deadline = time.time() + timeout_ms / 1000
    while True:
        try:
            count = await locator.count()
        except Exception:
            count = 0
        for i in range(min(count, 10)):
            candidate = locator.nth(i)
            try:
                if await candidate.is_visible():
                    return candidate
            except Exception:
                continue
        if count and time.time() >= deadline:
            return locator.first  # nothing visible — let the caller fail naturally
        if time.time() >= deadline:
            return None
        await asyncio.sleep(0.25)


async def _click_exact_visible_button(page, texts: list[str], timeout_ms: int = 2500):
    """Click a visible button whose trimmed text exactly matches one of texts.

    LinkedIn renders "Sign in with Apple" alongside the actual "Sign in"
    submit. Playwright ``has_text`` is a substring match, so it can pick the
    Apple button first; exact matching avoids that false positive.
    """
    deadline = time.time() + timeout_ms / 1000
    wanted = {t.strip().lower() for t in texts}
    while True:
        try:
            buttons = page.locator('button, div[role="button"]')
            count = await buttons.count()
            for i in range(min(count, 40)):
                candidate = buttons.nth(i)
                try:
                    if not await candidate.is_visible():
                        continue
                    label = (await candidate.inner_text()).strip().lower()
                    if label in wanted:
                        await candidate.click(timeout=3000)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        await asyncio.sleep(0.2)


class StartRequest(BaseModel):
    platform: str
    force: bool = False
    # Human-driven login via noVNC — gets a longer waiting window before the
    # session is treated as abandoned and becomes preemptible by pollers.
    interactive: bool = False
    # Clear only the target platform's cookies before opening its login URL.
    # Expired LinkedIn li_at cookies otherwise produce ERR_TOO_MANY_REDIRECTS
    # before the credential form can render.
    clear_cookies: bool = False


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "novnc_url": "/novnc/vnc.html?autoconnect=1&resize=scale",
        "supported_platforms": list(SITES.keys()),
    }


@app.get("/novnc-url")
async def novnc_url():
    """Return the noVNC web URL for embedding in an iframe.

    Returns a same-origin relative path (/novnc/vnc.html) that is proxied
    by the social-frontend custom server (novnc-server.cjs) to eliminate
    Mixed Content warnings when embedded on https://social.cloudless.gr.
    """
    port = os.environ.get("NOVNC_PORT", "6080")
    return {"url": "/novnc/vnc.html?autoconnect=1&resize=scale", "vnc_port": port}


@app.get("/platforms")
async def list_platforms():
    """List all supported platforms and their target cookies."""
    return {
        platform: {"url": site["url"], "cookies": site["cookies"]}
        for platform, site in SITES.items()
    }


@app.post("/session/start")
async def start_session(req: StartRequest):
    """Start a browser session for a platform — opens the login page.

    Refuses to tear down a browser that is busy with a different platform
    (any live-page interaction extends ``_state['busy_until']``). Callers
    that hit 409 should retry later — this is what stops messenger/social
    pollers from killing an in-flight login or compose. ``force=true``
    overrides the hold for manual recovery.
    """
    async with _state["lock"]:
        platform = req.platform.lower()
        if platform not in SITES:
            raise HTTPException(400, f"Unknown platform: {platform}. Available: {list(SITES.keys())}")

        if _state["status"] in ("waiting", "extracting") and not req.force:
            wait_timeout = (
                INTERACTIVE_WAITING_TIMEOUT if _state.get("interactive") else WAITING_TIMEOUT
            )
            stale_waiting = (
                _state["status"] == "waiting"
                and time.time() - _state.get("waiting_since", 0.0) > wait_timeout
            )
            # Same-platform re-entry during an active login is fine (reuse
            # below); foreign platforms are blocked unless the waiting
            # session is stale — i.e. the login window was abandoned.
            if platform == _state["platform"]:
                return {
                    "platform": _state["platform"],
                    "status": _state["status"],
                    "message": _state["message"],
                    "cookies_found": list(_state["cookies"].keys()),
                    "reused": True,
                }
            if not stale_waiting:
                raise HTTPException(
                    409, f"Session already active for {_state['platform']}"
                )

        busy = (
            (_state["browser"] is not None or _state["context"] is not None)
            and time.time() < _state.get("busy_until", 0.0)
            and _state["status"] != "error"
        )
        busy_owner = _state.get("busy_owner")
        if busy and not req.force:
            if platform != busy_owner and platform != _state["platform"]:
                raise HTTPException(
                    409,
                    f"Browser busy with {busy_owner or _state['platform']} session — try again shortly",
                )
            # Caller already owns the session or the busy-hold — reuse it
            # instead of tearing down the context mid-operation.
            return {
                "platform": _state["platform"],
                "status": _state["status"],
                "message": _state["message"],
                "cookies_found": list(_state["cookies"].keys()),
                "reused": True,
            }

        # Cancel any previous session's background task — otherwise its
        # 10-minute login-detection loop keeps a Chromium alive on the
        # shared profile and the new launch dies with "Opening in
        # existing browser session".
        old_task = _state.get("task")
        if old_task and not old_task.done():
            old_task.cancel()
            try:
                await old_task
            except (asyncio.CancelledError, Exception):
                pass
            _state["task"] = None

        # Close any existing browser
        if _state["context"]:
            try:
                await _state["context"].close()
            except Exception:
                pass
        elif _state["browser"]:
            try:
                await _state["browser"].close()
            except Exception:
                pass
        _state["browser"] = None
        _state["context"] = None
        _state["page"] = None

        site = SITES[platform]
        _state["platform"] = platform
        _state["status"] = "waiting"
        _state["waiting_since"] = time.time()
        _state["interactive"] = bool(req.interactive)
        _state["clear_cookies"] = bool(req.clear_cookies)
        # A tagged caller starting its own session takes an immediate
        # busy-hold — without it the window between this start and the
        # caller's first page interaction is unprotected, letting a
        # poller's /session/start tear down a brand-new session.
        caller = _req_platform.get()
        if caller and caller == platform:
            _state["busy_until"] = time.time() + (
                INTERACTIVE_BUSY_HOLD if req.interactive else BUSY_HOLD_SECONDS
            )
            _state["busy_owner"] = caller
        else:
            _state["busy_until"] = 0.0
            _state["busy_owner"] = None
        _state["message"] = f"Opening {site['url']} — log in via the noVNC viewer"
        _state["cookies"] = {}
        _state["nav_ready"] = False

        # Start browser in background
        _state["task"] = asyncio.create_task(_run_browser(platform))

    # Wait for the startup navigation to finish before returning — callers
    # fire evaluate/navigate immediately after start. Waiting only for a
    # page object is a race: the page exists at about:blank while the
    # platform login navigation is still in flight, so the caller's first
    # navigate aborts it and the session drops into error (observed on the
    # Facebook engagement browser).
    for _ in range(120):
        await asyncio.sleep(0.5)
        nav_ready = _state.get("nav_ready") and _state["page"] is not None
        if nav_ready or _state["status"] == "error":
            break

    return {
        "platform": platform,
        "status": "waiting" if _state["page"] is not None else _state["status"],
        "message": _state["message"],
        "novnc_url": "/novnc/vnc.html?autoconnect=1&resize=scale",
    }


@app.get("/session/status")
async def session_status():
    """Check the current session status."""
    return {
        "platform": _state["platform"],
        "status": _state["status"],
        "message": _state["message"],
        "cookies_found": list(_state["cookies"].keys()),
    }


@app.get("/session/cookies")
async def session_cookies():
    """Retrieve extracted cookies (only after status=done)."""
    if _state["status"] != "done":
        raise HTTPException(400, f"Session not done (current: {_state['status']})")
    return {
        "platform": _state["platform"],
        "cookies": _state["cookies"],
        "all_cookies_file": f"/app/cookies/{_state['platform']}_all_cookies.json",
    }


@app.post("/session/stop")
async def stop_session():
    """Stop the current browser session.

    While a busy-hold is active only the owning platform (X-Platform) may
    stop the session — otherwise any poller could tear down an in-flight
    login or troubleshooting session. Once the hold expires, anyone may stop.
    """
    req_plat = _req_platform.get()
    busy_owner = _state.get("busy_owner")
    if (
        time.time() < _state.get("busy_until", 0.0)
        and req_plat != busy_owner
        and _state.get("status") != "error"
    ):
        raise HTTPException(
            409, f"Browser busy with {busy_owner or 'another'} session — try again shortly"
        )
    async with _state["lock"]:
        if _state["context"]:
            try:
                await _state["context"].close()
            except Exception:
                pass
            _state["context"] = None
            _state["browser"] = None
            _state["page"] = None
        _state["status"] = "idle"
        _state["platform"] = None
        _release_hold()
        _state["message"] = "Session stopped"
        return {"status": "stopped"}


# ── Daemon mode: keep session warm for fast sends ──────────────────────
_keepalive_task: asyncio.Task | None = None
_warm_urls: dict[str, str] = {
    "facebook": "https://www.facebook.com/messages/",
    "messenger": "https://www.facebook.com/messages/",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "linkedin": "https://www.linkedin.com/feed/",
}


@app.post("/session/warm")
async def warm_session(platform: str = "facebook"):
    """Pre-load the platform SPA so subsequent sends are fast (~2s vs ~15s cold).

    Navigates to the platform's main page and keeps the session alive with
    periodic background navigation. Call this once after login to warm the
    session for daemon-mode sends.
    """
    global _keepalive_task
    if _state.get("interactive"):
        raise HTTPException(409, "Interactive session active — warming deferred")
    if not _state["context"] or not _state["page"]:
        raise HTTPException(400, "No active browser session — start one first")
    if _req_platform.get() != platform:
        raise HTTPException(409, "Warm platform must match X-Platform")
    page = await _ensure_live_page()
    target = _warm_urls.get(platform, _warm_urls.get("facebook", "https://www.facebook.com/messages/"))
    try:
        await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        _state["message"] = f"Session warmed for {platform}"
    except Exception as exc:
        _state["message"] = f"Warm failed: {exc}"
    # Start keepalive background task (cancels any existing one)
    if _keepalive_task and not _keepalive_task.done():
        _keepalive_task.cancel()
    _keepalive_task = asyncio.create_task(_keepalive_loop(platform))
    return {"status": "warmed", "platform": platform, "url": target}


async def _keepalive_loop(platform: str):
    """Background task that keeps the session alive by navigating every 5 min."""
    target = _warm_urls.get(platform, "https://www.facebook.com/messages/")
    page = _state.get("page")
    context = _state.get("context")
    while True:
        try:
            await asyncio.sleep(300)  # 5 minutes
            if page is not _state.get("page") or context is not _state.get("context"):
                break
            if _state.get("interactive") or time.time() < _state.get("busy_until", 0.0):
                continue
            if page:
                await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        except asyncio.CancelledError:
            break
        except Exception:
            pass  # Non-fatal — keepalive will retry next cycle


@app.get("/session/daemon-status")
async def daemon_status():
    """Check if daemon mode (keepalive) is active."""
    return {
        "daemon_active": _keepalive_task is not None and not _keepalive_task.done(),
        "platform": _state.get("platform"),
        "status": _state.get("status"),
        "message": _state.get("message"),
    }


@app.post("/session/extract")
async def extract_cookies_now():
    """Manually extract cookies from the currently running browser session.

    Use this after the user has logged in via noVNC but the automatic
    URL detection hasn't triggered.
    """
    if not _state["context"]:
        raise HTTPException(400, "No active browser session")
    if _state["platform"] not in SITES:
        raise HTTPException(400, f"Unknown platform: {_state['platform']}")

    site = SITES[_state["platform"]]
    _state["status"] = "extracting"
    _state["message"] = "Extracting cookies from running browser..."

    # Platform domain for disambiguation — e.g. instagram.com and
    # tiktok.com both set a "sessionid"; flattening by name alone picks
    # whichever cookie happened to come last and can poison the session.
    from urllib.parse import urlparse
    plat_domain = urlparse(site["url"]).hostname or ""
    plat_base = ".".join(plat_domain.split(".")[-2:])  # e.g. tiktok.com

    try:
        cookies = await _state["context"].cookies()
        all_cookies = {c["name"]: c["value"] for c in cookies}
        # Domain-scoped view: only cookies set on the platform's domain
        scoped = {
            c["name"]: c["value"]
            for c in cookies
            if c.get("domain", "").lstrip(".").endswith(plat_base)
        }

        # Save all cookies
        all_file = _cookie_file(f"{_state['platform']}_all_cookies.json")
        all_file.write_text(json.dumps(all_cookies, indent=2))

        # Extract target cookies — prefer the platform-domain value
        found = {}
        for name in site["cookies"]:
            value = scoped.get(name) or all_cookies.get(name)
            if value:
                found[name] = value
                cookie_file = _cookie_file(f"{_state['platform']}_{name}.txt")
                cookie_file.write_text(value)

        # Save storage state
        state_file = _cookie_file(f"{_state['platform']}_storage_state.json")
        await _state["context"].storage_state(path=str(state_file))
        _state["cookies"] = found
        _state["status"] = "done"
        _state["message"] = f"Extracted {len(found)}/{len(site['cookies'])} cookies"

        return {
            "platform": _state["platform"],
            "status": "done",
            "cookies": found,
            "cookies_found": list(found.keys()),
            "message": _state["message"],
        }
    except Exception as e:
        _state["status"] = "error"
        _state["message"] = f"Extraction error: {e}"
        _release_hold()
        # If the context died mid-extraction (TargetClosedError — tab or
        # browser crash), drop the dead refs so the next /session/start
        # launches cleanly instead of reusing a corpse.
        if "closed" in str(e).lower():
            _state["context"] = None
            _state["browser"] = None
            _state["page"] = None
            _release_hold()
        raise HTTPException(500, str(e))


class ProfileUpdateRequest(BaseModel):
    full_name: str | None = None
    biography: str | None = None
    external_url: str | None = None


class NavigateRequest(BaseModel):
    url: str


class LoginRequest(BaseModel):
    username: str
    password: str
    verification_code: str | None = None


@app.post("/session/login")
async def login_session(req: LoginRequest):
    """Fill in login credentials on the current page and submit.

    Works for Instagram, Facebook, LinkedIn, etc. — finds username/password
    fields by common selectors and submits the form.
    """
    page = await _ensure_live_page()

    try:
        # Wait for page to be ready
        await page.wait_for_timeout(2000)

        # Try common username selectors across platforms
        username_selectors = [
            'input[id="username"]',
            'input[name="session_key"]:not([type="hidden"])',
            'input[autocomplete*="username"]',
            'input[name="username"]',
            'input[name="email"]',
            'input[type="email"]',
            'input[inputmode="email"]',
            'input[aria-label="Phone number, username, or email"]',
            'input[aria-label="Username"]',
            'input[aria-label="Email"]',
            'input[id="email"]',
        ]
        password_selectors = [
            'input[id="password"]',
            'input[name="session_password"]:not([type="hidden"])',
            'input[type="password"]',
            'input[autocomplete*="current-password"]',
            'input[name="password"]',
            'input[aria-label="Password"]',
        ]

        # Find and fill username. Modern LinkedIn renders duplicate hidden
        # and visible React inputs with generated ids, so never trust .first.
        username_filled = False
        for sel in username_selectors:
            try:
                el = await _pick_visible(page.locator(sel), timeout_ms=1200)
                if el is not None:
                    await el.fill("")
                    await el.fill(req.username)
                    username_filled = True
                    break
            except Exception:
                continue

        if not username_filled:
            raise HTTPException(400, "Could not find username input field")

        # Find and fill password — same hidden/visible duplicate rule.
        password_filled = False
        for sel in password_selectors:
            try:
                el = await _pick_visible(page.locator(sel), timeout_ms=1200)
                if el is not None:
                    await el.fill("")
                    await el.fill(req.password)
                    password_filled = True
                    break
            except Exception:
                continue

        if not password_filled:
            raise HTTPException(400, "Could not find password input field")

        # Submit the form — try multiple methods
        submitted = False
        # Method 0: exact-match visible localized submit buttons. This avoids
        # LinkedIn's "Sign in with Apple" matching substring selectors.
        submitted = await _click_exact_visible_button(
            page,
            ["Sign in", "Log in", "Log In", "Σύνδεση", "Συνδεθείτε"],
            timeout_ms=1800,
        )
        # Method 1: click submit button
        if not submitted:
            for sel in [
                'button[type="submit"]',
                'button:has-text("Log in")',
                'button:has-text("Log In")',
                'button:has-text("Sign in")',
                'button:has-text("Σύνδεση")',
                'div[role="button"]:has-text("Log in")',
                'div[role="button"]:has-text("Log In")',
        ]:
                try:
                    btn = await _pick_visible(page.locator(sel), timeout_ms=1200)
                    if btn is not None:
                        await btn.click()
                        submitted = True
                        break
                except Exception:
                    continue
        # Method 2: press Enter in the password field
        if not submitted:
            for sel in password_selectors:
                try:
                    el = await _pick_visible(page.locator(sel), timeout_ms=1200)
                    if el is not None:
                        await el.press("Enter")
                        submitted = True
                        break
                except Exception:
                    continue

        if not submitted:
            raise HTTPException(400, "Could not submit login form")

        # Wait for navigation
        await page.wait_for_timeout(5000)

        # Check result
        current_url = page.url
        title = await page.title()

        # Detect login success vs failure
        body_text = await page.inner_text("body")
        is_logged_in = False
        challenge_required = False
        two_factor_required = False
        message = ""

        if "two-factor" in current_url or "2fa" in current_url or "challenge" in current_url:
            if "two-factor" in current_url or "2fa" in current_url:
                two_factor_required = True
                message = "2FA code required"
            else:
                challenge_required = True
                message = "Challenge required — check Instagram app or email"
        elif "login" in current_url and ("incorrect" in body_text.lower() or "invalid" in body_text.lower()):
            message = "Login failed — incorrect credentials"
        elif "login" not in current_url:
            is_logged_in = True
            message = "Login successful"
        else:
            message = f"Unclear status — URL: {current_url}"

        return {
            "status": "logged_in" if is_logged_in else "challenge" if challenge_required else "2fa" if two_factor_required else "unknown",
            "logged_in": is_logged_in,
            "challenge_required": challenge_required,
            "two_factor_required": two_factor_required,
            "url": current_url,
            "title": title,
            "message": message,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Login failed: {e}")


@app.post("/session/navigate")
async def navigate_session(req: NavigateRequest):
    """Navigate the active browser page to a URL."""
    page = await _ensure_live_page()
    try:
        await page.goto(req.url, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        return {"status": "ok", "url": page.url, "title": await page.title()}
    except Exception as e:
        raise HTTPException(500, f"Navigation failed: {e}")


class EvaluateRequest(BaseModel):
    expression: str
    # Optional substring match against frame URLs — evaluates inside the
    # matching iframe instead of the main frame (needed for reCAPTCHA and
    # other embedded challenges).
    frame_url: str | None = None


@app.post("/session/evaluate")
async def evaluate_session(req: EvaluateRequest):
    """Run JavaScript in the active browser page and return the result."""
    page = await _ensure_live_page()
    try:
        target: Any = page
        if req.frame_url:
            target = next(
                (f for f in page.frames if req.frame_url in (f.url or "")),
                None,
            )
            if target is None:
                raise HTTPException(
                    404,
                    f"No frame matching '{req.frame_url}'. "
                    f"Frames: {[f.url[:80] for f in page.frames]}",
                )
        result = await target.evaluate(req.expression)
        return {"status": "ok", "result": result}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Evaluate failed: {e}")


@app.get("/session/screenshot")
async def session_screenshot():
    """Return a PNG screenshot of the current page.

    Driving the browser blind via innerText is slow and error-prone — this
    gives callers (and humans checking on a session) the actual viewport.
    """
    from fastapi import Response

    page = await _ensure_live_page()
    try:
        png = await page.screenshot(type="png")
        return Response(content=png, media_type="image/png")
    except Exception as e:
        raise HTTPException(500, f"Screenshot failed: {e}")


@app.get("/session/page-info")
async def page_info():
    """Return current page URL and title."""
    page = await _ensure_live_page()
    try:
        return {"url": page.url, "title": await page.title()}
    except Exception as e:
        raise HTTPException(500, str(e))


class ClickRequest(BaseModel):
    selector: str
    text: str | None = None


@app.post("/session/click")
async def click_element(req: ClickRequest):
    """Click an element using Playwright's native click (not JS click).

    Use ``selector`` for a CSS selector, or ``text`` to click by text content.
    """
    page = await _ensure_live_page()
    try:
        if req.text:
            # Click by text within the selector
            locator = page.locator(req.selector, has_text=req.text)
        else:
            locator = page.locator(req.selector)
        el = await _pick_visible(locator)
        if el is None:
            raise HTTPException(404, f"Element not found: {req.selector}")
        await el.click(force=True, timeout=10000)
        return {"status": "ok", "clicked": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Click failed: {e}")


class FillRequest(BaseModel):
    selector: str
    value: str


@app.post("/session/fill")
async def fill_field(req: FillRequest):
    """Fill an input field using Playwright's native fill (handles React)."""
    page = await _ensure_live_page()
    try:
        locator = page.locator(req.selector)
        el = await _pick_visible(locator)
        if el is None:
            raise HTTPException(404, f"Element not found: {req.selector}")
        try:
            await el.fill(req.value, timeout=10000)
        except Exception:
            # Some RN-web fields reject programmatic fill — fall back to
            # real keystrokes, which React's synthetic events accept.
            await el.click(timeout=5000)
            await el.press_sequentially(req.value, timeout=10000)
        return {"status": "ok", "filled": True, "value": req.value}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Fill failed: {e}")


class MouseClickRequest(BaseModel):
    x: float
    y: float


@app.post("/session/mouse-click")
async def mouse_click(req: MouseClickRequest):
    """Click at exact viewport coordinates using Playwright mouse."""
    page = await _ensure_live_page()
    try:
        await page.mouse.click(req.x, req.y)
        return {"status": "ok", "clicked": True, "x": req.x, "y": req.y}
    except Exception as e:
        raise HTTPException(500, f"Mouse click failed: {e}")


class FileUploadRequest(BaseModel):
    selector: str
    file_path: str | None = None
    file_base64: str | None = None
    file_name: str | None = None
    click_selector: str | None = None


@app.post("/session/upload")
async def upload_file(req: FileUploadRequest):
    """Upload a file to an input[type=file] element.

    If click_selector is provided, clicks that element first and intercepts
    the resulting filechooser event (needed for Instagram's photo upload).
    Otherwise, uses set_input_files directly on the selector.

    ``file_path`` points inside this container; ``file_base64``+``file_name``
    decodes caller-supplied bytes to a private temp file first — needed when
    the caller (e.g. social-api) has no shared filesystem with the bridge.
    """
    page = await _ensure_live_page()
    file_path = req.file_path
    tmpdir = None
    if req.file_base64:
        tmpdir = tempfile.mkdtemp(prefix="bridge-upload-")
        os.chmod(tmpdir, 0o700)
        # The caller controls file_name — never let it into a filesystem path
        # (CodeQL py/path-injection). Preserve only an allowlisted extension
        # as a constant so platforms can MIME-sniff by suffix.
        ext = os.path.splitext(req.file_name or "")[1].lower()
        if ext == ".png":
            upload_name = "upload.png"
        elif ext in (".jpg", ".jpeg"):
            upload_name = "upload.jpg"
        elif ext == ".webp":
            upload_name = "upload.webp"
        elif ext == ".gif":
            upload_name = "upload.gif"
        elif ext == ".pdf":
            upload_name = "upload.pdf"
        elif ext == ".mp4":
            upload_name = "upload.mp4"
        else:
            upload_name = "upload.bin"
        generated = os.path.join(tmpdir, upload_name)
        with open(generated, "wb") as fh:
            fh.write(base64.b64decode(req.file_base64))
        os.chmod(generated, 0o600)
        file_path = generated
    if not file_path:
        raise HTTPException(422, "file_path or file_base64 is required")
    try:
        if req.click_selector:
            # Set up filechooser listener BEFORE clicking
            async def handle_filechooser(files):
                await page.set_input_files(files, [file_path])

            page.on("filechooser", lambda fc: asyncio.create_task(fc.set_files(file_path)))

            # Click the element that triggers the file picker
            click_el = await _pick_visible(page.locator(req.click_selector))
            if click_el is None:
                raise HTTPException(404, f"Click element not found: {req.click_selector}")
            await click_el.click()
            await page.wait_for_timeout(5000)
            return {"status": "ok", "uploaded": True, "method": "filechooser", "click_selector": req.click_selector, "file": file_path}
        else:
            el = await _pick_visible(page.locator(req.selector))
            if el is None:
                raise HTTPException(404, f"Element not found: {req.selector}")
            await el.set_input_files(file_path)
            return {"status": "ok", "uploaded": True, "method": "set_input_files", "selector": req.selector, "file": file_path}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Upload failed: {e}")
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


class CookieRequest(BaseModel):
    cookies: list[dict]


@app.post("/session/cookies")
async def set_cookies(req: CookieRequest):
    """Add cookies to the browser context (for session injection)."""
    ctx = _state.get("context")
    if not ctx:
        raise HTTPException(400, "No active browser session")
    try:
        await ctx.add_cookies(req.cookies)
        return {"status": "ok", "added": len(req.cookies)}
    except Exception as e:
        raise HTTPException(500, f"Failed to set cookies: {e}")


@app.get("/profile/instagram")
async def get_instagram_profile():
    """Read the Instagram profile of the currently logged-in browser session.

    Navigates to the profile page and scrapes visible data (username, name,
    bio, category, follower counts).  Falls back to the edit page form
    fields if available.
    """
    page = await _ensure_live_page()
    context = _state.get("context")
    if not context:
        raise HTTPException(400, "No active browser session — start one first")

    try:
        # Navigate to own profile — Instagram redirects /accounts/edit/ to
        # login if not authenticated, so we go to the profile page first
        # to confirm we're logged in, then try the edit page.
        if "instagram.com" not in page.url:
            await page.goto("https://www.instagram.com/", wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)

        # Get username — the nav "Profile" link (avatar img inside an <a>)
        # is reliable; the first <h2> on the feed is a promo banner, not
        # the username.
        result = await page.evaluate("""() => {
            let username = '';
            const profImg = document.querySelector('img[alt*="profile picture"], img[alt*="profile photo"]');
            const link = profImg && profImg.closest('a[href]');
            if (link) {
                username = link.getAttribute('href').replace(/\\//g, '');
            }
            if (!username) {
                const navProfile = [...document.querySelectorAll('a[role="link"]')]
                    .find(a => /Profile/i.test(a.innerText || '') && /^\\/[^/]+\\/$/.test(a.getAttribute('href') || ''));
                if (navProfile) username = navProfile.getAttribute('href').replace(/\\//g, '');
            }
            const body = document.body.innerText;
            const lines = body.split('\\n').filter(l => l.trim());
            return { username, body_lines: lines.slice(0, 30) };
        }""")

        username = result.get("username", "")

        # If we have a username, navigate to edit page via natural click
        if username:
            await _navigate_to_edit_profile(page, username)

            # Check if we're on the edit page (not redirected to login)
            if "login" in page.url or "__coig_login" in page.url:
                # Fallback: scrape from profile page
                await page.goto(f"https://www.instagram.com/{username}/", wait_until="domcontentloaded")
                await page.wait_for_timeout(3000)
                scraped = await page.evaluate("""() => {
                    const body = document.body.innerText;
                    const lines = body.split('\\n');
                    return { body_lines: lines.slice(0, 30), raw: body.substring(0, 500) };
                }""")
                return {
                    "platform": "instagram",
                    "username": username,
                    "full_name": "",
                    "biography": "",
                    "external_url": "",
                    "profile_pic_url": "",
                    "scraped": scraped,
                }

            # Read form fields from the edit page
            form_data = await page.evaluate("""() => {
                const getVal = (sel) => {
                    const el = document.querySelector(sel);
                    return el ? el.value || '' : '';
                };
                // Try various selectors for the name field
                let fullName = '';
                for (const sel of ['input[name="first_name"]', 'input[aria-label="Name"]',
                                   'input[aria-label="Όνομα"]', 'header + section input[type="text"]']) {
                    const v = getVal(sel);
                    if (v) { fullName = v; break; }
                }
                let bio = '';
                for (const sel of ['textarea[name="biography"]', 'textarea#pepBio', 'textarea[placeholder="Bio"]', 'textarea[aria-label="Bio"]', 'textarea']) {
                    const el = document.querySelector(sel);
                    if (el && el.tagName === 'TEXTAREA') { bio = el.value || ''; break; }
                }
                let url = '';
                for (const sel of ['input[name="external_url"]', 'input[placeholder="Website"]',
                                   'input[aria-label="Website"]', 'input[aria-label="Ιστότοπος"]']) {
                    const v = getVal(sel);
                    if (v) { url = v; break; }
                }
                let picUrl = '';
                const img = document.querySelector('img[alt*="profile"]') || document.querySelector('header img');
                if (img) picUrl = img.src || '';
                return { full_name: fullName, biography: bio, external_url: url, profile_pic_url: picUrl };
            }""")

            return {
                "platform": "instagram",
                "username": username,
                **form_data,
            }

        # No username found — try the edit page directly
        await page.goto("https://www.instagram.com/accounts/edit/", wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)

        if "login" in page.url:
            raise HTTPException(401, "Not logged in to Instagram")

        form_data = await page.evaluate("""() => {
            const getVal = (sel) => {
                const el = document.querySelector(sel);
                return el ? el.value || '' : '';
            };
            let fullName = '';
            for (const sel of ['input[name="first_name"]', 'input[aria-label="Name"]', 'input[aria-label="Όνομα"]']) {
                const v = getVal(sel);
                if (v) { fullName = v; break; }
            }
            let bio = '';
            const ta = document.querySelector('textarea[name="biography"]') || document.querySelector('textarea#pepBio')
                || document.querySelector('textarea[placeholder="Bio"]') || document.querySelector('textarea');
            if (ta) bio = ta.value || '';
            let url = getVal('input[name="external_url"]') || getVal('input[placeholder="Website"]') || getVal('input[aria-label="Website"]');
            let picUrl = '';
            const img = document.querySelector('img[alt*="profile"]') || document.querySelector('header img');
            if (img) picUrl = img.src || '';
            return { full_name: fullName, biography: bio, external_url: url, profile_pic_url: picUrl };
        }""")

        return {"platform": "instagram", "username": "", **form_data}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to read profile: {e}")


async def _navigate_to_edit_profile(page, username: str | None = None):
    """Navigate to the Instagram edit profile page via natural click flow.

    Direct navigation to /accounts/edit/ triggers Instagram's __coig_login
    redirect (session invalidation guard).  Instead we navigate to the
    profile page and click the "Edit profile" button, which Instagram
    treats as a legitimate user action.
    """
    # Step 1: navigate to the profile page (this never triggers redirect)
    if username:
        profile_url = f"https://www.instagram.com/{username}/"
    else:
        profile_url = "https://www.instagram.com/"
    await page.goto(profile_url, wait_until="domcontentloaded")
    await page.wait_for_timeout(3000)

    if "login" in page.url:
        raise HTTPException(401, "Not logged in to Instagram")

    # Step 2: click the "Edit profile" button on the profile page
    edit_clicked = False
    for sel in [
        'a[href="/accounts/edit/"]',
        'a:has-text("Edit profile")',
        'div[role="button"]:has-text("Edit profile")',
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                await el.click()
                edit_clicked = True
                break
        except Exception:
            continue

    if not edit_clicked:
        # Fallback: direct navigation (may work if session is fresh)
        await page.goto(
            "https://www.instagram.com/accounts/edit/",
            wait_until="domcontentloaded",
        )

    await page.wait_for_timeout(3000)

    # Verify we landed on the edit page
    if "login" in page.url or "__coig_login" in page.url:
        raise HTTPException(
            401,
            "Instagram redirected to login — session may be stale. "
            "Re-login via VNC (/novnc/vnc.html) and retry.",
        )

    if "accounts/edit" not in page.url:
        raise HTTPException(
            500,
            f"Failed to reach edit profile page (current URL: {page.url})",
        )


@app.patch("/profile/instagram")
async def update_instagram_profile(req: ProfileUpdateRequest):
    """Update the Instagram profile via the logged-in browser session.

    Uses natural navigation (profile page → click "Edit profile") to avoid
    Instagram's __coig_login redirect guard.  Fills in the provided fields
    and clicks Submit.  Only fields that are provided (non-None) are changed.
    """
    page = await _ensure_live_page()
    context = _state.get("context")
    if not context:
        raise HTTPException(400, "No active browser session — start one first")

    try:
        # Detect username from current page if possible
        current_url = page.url
        username = None
        if _is_instagram_host(current_url):
            path = (urlparse(current_url).path or "/").strip("/")
            if path and not path.startswith("accounts"):
                parts = path.split("/")[0]
                if parts and not parts.startswith("?"):
                    username = parts

        # Natural navigation to edit profile page
        await _navigate_to_edit_profile(page, username)

        updated = []

        if req.full_name is not None:
            for sel in ['input[name="first_name"]', 'input[placeholder="Name"]', 'input[aria-label="Name"]', 'input[aria-label="Όνομα"]']:
                try:
                    el = page.locator(sel).first
                    if await el.count() > 0:
                        await el.fill("")
                        await el.fill(req.full_name)
                        updated.append("full_name")
                        break
                except Exception:
                    continue

        if req.biography is not None:
            for sel in ['textarea[name="biography"]', 'textarea#pepBio', 'textarea[placeholder="Bio"]', 'textarea[aria-label="Bio"]', 'textarea']:
                try:
                    el = page.locator(sel).first
                    if await el.count() > 0 and await el.evaluate("e => e.tagName") == "TEXTAREA":
                        await el.fill("")
                        await el.fill(req.biography)
                        updated.append("biography")
                        break
                except Exception:
                    continue

        if req.external_url is not None:
            for sel in ['input[name="external_url"]', 'input[placeholder="Website"]', 'input[aria-label="Website"]', 'input[aria-label="Ιστότοπος"]']:
                try:
                    el = page.locator(sel).first
                    if await el.count() > 0:
                        await el.fill("")
                        await el.fill(req.external_url)
                        updated.append("external_url")
                        break
                except Exception:
                    continue

        # Click submit
        submitted = False

        # Method 1: Playwright click with scroll-into-view
        for sel in [
            'div[role="button"]:has-text("Submit")',
            'div[role="button"]:has-text("Υποβολή")',
            'button[type="submit"]',
            'button:has-text("Submit")',
            'button:has-text("Υποβολή")',
        ]:
            try:
                btn = page.locator(sel).first
                if await btn.count() > 0:
                    await btn.scroll_into_view_if_needed(timeout=5000)
                    await btn.wait_for(state="visible", timeout=5000)
                    await btn.click(timeout=10000)
                    submitted = True
                    break
            except Exception:
                continue

        # Method 2: JS click fallback (more reliable for React apps)
        if not submitted:
            try:
                clicked = await page.evaluate("""() => {
                    const btns = document.querySelectorAll(
                        'div[role="button"], button[type="submit"]'
                    );
                    for (const b of btns) {
                        if (b.innerText.includes('Submit') || b.type === 'submit') {
                            b.scrollIntoView({block: 'center'});
                            b.click();
                            return true;
                        }
                    }
                    return false;
                }""")
                if clicked:
                    submitted = True
            except Exception:
                pass

        if not submitted:
            raise HTTPException(500, "Could not find submit button on edit page")

        await page.wait_for_timeout(3000)

        return {
            "platform": "instagram",
            "status": "updated",
            "updated_fields": updated,
            "submitted": submitted,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to update profile: {e}")


def _clear_stale_singleton_locks(user_data_dir: str) -> None:
    """Remove Chromium Singleton* files left behind by a crashed container.

    A hard-killed container leaves SingletonLock/SingletonCookie/
    SingletonSocket in the persistent profile dir, and the next Chromium
    launch fails with "profile appears to be in use by another Chromium
    process". Deleting is only safe when no chrome process is actually
    running in the container, so this is a no-op if one is found.
    """
    import subprocess

    if (
        subprocess.run(["pgrep", "-f", "chrom"], capture_output=True).returncode
        == 0
    ):
        return
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            os.unlink(os.path.join(user_data_dir, name))
        except FileNotFoundError:
            pass
        except OSError:
            pass


async def _clear_platform_cookies(context, platform: str) -> int:
    """Clear cookies for one platform while preserving other platforms.

    Playwright only exposes clear_cookies() for the whole context. The bridge
    shares one persistent profile across platforms, so snapshot foreign
    cookies, clear, then restore them. Expired LinkedIn auth cookies are the
    redirect-loop case this exists for.
    """
    site_host = urlparse(SITES[platform]["url"]).hostname or ""
    plat_base = ".".join(site_host.split(".")[-2:]) if site_host else ""
    existing = await context.cookies()
    keep = []
    removed = 0
    for cookie in existing:
        domain = (cookie.get("domain") or "").lstrip(".")
        if plat_base and (domain == plat_base or domain.endswith("." + plat_base)):
            removed += 1
        else:
            keep.append(cookie)
    await context.clear_cookies()
    if keep:
        await context.add_cookies(keep)
    return removed


async def _run_browser(platform: str):
    """Background task: open browser, wait for login, extract cookies."""
    site = SITES[platform]
    try:
        async with async_playwright() as p:
            # Use persistent context so cookies survive between sessions
            user_data_dir = "/app/browser-profile"
            os.makedirs(user_data_dir, exist_ok=True)
            _clear_stale_singleton_locks(user_data_dir)
            launch_kwargs = dict(
                headless=False,
                viewport={
                    "width": int(os.environ.get("SCREEN_WIDTH", 1280)),
                    "height": int(os.environ.get("SCREEN_HEIGHT", 800)),
                },
                args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-gpu",
                    "--start-maximized",
                ],
            )
            try:
                context = await p.chromium.launch_persistent_context(
                    user_data_dir, **launch_kwargs
                )
            except Exception as launch_err:
                # A preempted session can leave an orphaned Chromium
                # holding the profile dir ("Opening in existing browser
                # session"), or a crashed container can leave stale
                # Singleton locks ("profile appears to be in use by another
                # Chromium process"). Kill strays, drop stale locks, and
                # retry once before giving up.
                _launch_retry_markers = (
                    "existing browser session",
                    "profile appears to be in use",
                    "ProcessSingleton",
                    "SingletonLock",
                )
                if not any(m in str(launch_err) for m in _launch_retry_markers):
                    raise
                import subprocess

                subprocess.run(
                    ["pkill", "-f", "chromium"], capture_output=True
                )
                await asyncio.sleep(2)
                _clear_stale_singleton_locks(user_data_dir)
                context = await p.chromium.launch_persistent_context(
                    user_data_dir, **launch_kwargs
                )
            browser = context.browser
            page = context.pages[0] if context.pages else await context.new_page()
            _state["browser"] = browser
            _state["context"] = context
            _state["page"] = page

            if _state.get("clear_cookies"):
                removed = await _clear_platform_cookies(context, platform)
                _state["clear_cookies"] = False
                _state["message"] = f"Cleared {removed} stale {platform} cookies — opening login"
                print(f"[bridge] cleared {removed} stale {platform} cookies", flush=True)

            await page.goto(site["url"], wait_until="domcontentloaded")
            _state["nav_ready"] = True
            _state["message"] = f"Browser open at {site['url']} — log in via noVNC"

            # Wait for a success URL. Poll page.url rather than wait_for_url:
            # the latter only fires on navigation events and misses redirects
            # that complete before the wait attaches (e.g. a session whose
            # persistent-profile cookies auto-authenticate the login page).
            # Interactive sessions get a longer window, and once the operator
            # navigates off the platform's domain the loop switches to
            # manual-drive mode — the browser stays alive for arbitrary use.
            success = False
            manual_drive = False
            site_host = urlparse(site["url"]).hostname or ""
            deadline = asyncio.get_event_loop().time() + (
                INTERACTIVE_WAITING_TIMEOUT
                if _state["interactive"]
                else LOGIN_DETECT_SECONDS
            )
            while asyncio.get_event_loop().time() < deadline:
                try:
                    current_url = page.url
                except Exception:
                    break
                for pattern in site["success_patterns"]:
                    if pattern in current_url:
                        success = True
                        break
                if success:
                    break
                if (
                    _state["interactive"]
                    and site_host
                    and site_host not in current_url
                    and "about:blank" not in current_url
                ):
                    manual_drive = True
                    break
                await asyncio.sleep(2)

            if success:
                _state["status"] = "extracting"
                _state["message"] = "Login detected — extracting cookies..."
                await asyncio.sleep(3)

                cookies = await context.cookies()
                all_cookies = {c["name"]: c["value"] for c in cookies}
                plat_base = ".".join(
                    (urlparse(site["url"]).hostname or "").split(".")[-2:]
                )
                scoped = {
                    c["name"]: c["value"]
                    for c in cookies
                    if c.get("domain", "").lstrip(".").endswith(plat_base)
                }

                # Save all cookies
                all_file = _cookie_file(f"{platform}_all_cookies.json")
                all_file.write_text(json.dumps(all_cookies, indent=2))

                # Extract target cookies — prefer the platform-domain value
                found = {}
                for name in site["cookies"]:
                    value = scoped.get(name) or all_cookies.get(name)
                    if value:
                        found[name] = value
                        cookie_file = _cookie_file(f"{platform}_{name}.txt")
                        cookie_file.write_text(value)

                # Save storage state
                state_file = _cookie_file(f"{platform}_storage_state.json")
                await context.storage_state(path=str(state_file))

                _state["cookies"] = found
                _state["status"] = "done"
                _state["message"] = f"Extracted {len(found)}/{len(site['cookies'])} cookies"
                # Keep the browser context open so profile reads/navigations work.
                # Exiting this coroutine's `async with async_playwright()` kills
                # Chromium — stay alive while this session is still current.
                # A new /session/start replaces _state["context"]; /session/stop
                # sets status away from done — either ends the hold.
                while (
                    _state.get("status") in ("done", "active")
                    and _state.get("context") is context
                ):
                    await asyncio.sleep(5)
                    try:
                        _ = context.pages  # raises once the context is closed
                    except Exception:
                        break
            elif manual_drive:
                # Interactive session navigated off the platform site — a
                # human/agent is driving. Keep the browser alive until
                # /session/stop or a new /session/start replaces the context.
                _state["status"] = "active"
                _state["message"] = f"Interactive session active at {current_url}"
                while (
                    _state.get("status") in ("done", "active")
                    and _state.get("context") is context
                ):
                    await asyncio.sleep(5)
                    try:
                        _ = context.pages
                    except Exception:
                        break
            else:
                _state["status"] = "error"
                _state["message"] = f"Timeout waiting for login. Current URL: {page.url}"
                await context.close()
                _state["browser"] = None
                _state["context"] = None
                _release_hold()

    except Exception as e:
        _state["status"] = "error"
        _state["message"] = f"Browser error: {e}"
        if _state.get("context"):
            try:
                await _state["context"].close()
            except Exception:
                pass
        _state["browser"] = None
        _state["context"] = None
        _release_hold()


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("BRIDGE_PORT", 9223)))
