"""Instagram engagement actor — API-first like lane, browser fallback.

Primary lane is the official Like Media and Comments API (2026-04-22):
``POST /{ig-user-id}/likes`` with the Facebook-Login token carrying
``instagram_manage_engagement``. Browser-ingested candidates store the
post shortcode, not the Graph media id, so the actor first resolves the
numeric id through ``business_discovery`` permalink matching (cached in
``action.meta_data.graph_media_id``). Only when no API path exists does
the legacy in-page browser click run — Meta's automation rules make the
API the only fully compliant lane.

Browser lane: navigates to the post permalink first, clicks Like and
confirms the button flipped to Unlike. Comments stay human-gated and are
not auto-acted. Skips cleanly when the shared browser is busy.
"""

import asyncio
import logging
import os
import re

import httpx

logger = logging.getLogger(__name__)

BRIDGE = os.environ.get("ENGAGEMENT_BROWSER_URL", "http://engagement-browser:9223")

# bare shortcode, /p/<sc>/ or /reel/<sc>/ path, or a full post URL.
_SC_RE = re.compile(r"(?:^|/(?:p|reel|reels)/)([A-Za-z0-9_-]{5,20})(?:/|$|[?&#])")

# True only on the logged-out / login-wall pages.
LOGGED_OUT_JS = (
    "(() => location.pathname.startsWith('/accounts/login')"
    " || !!document.querySelector('form input[name=username], form input[name=password]')"
    " || /Log in to Instagram|Log into Instagram|Log in to see photos/i.test((document.body && document.body.innerText) || ''))()"
)

LIKE_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  if (!new RegExp('/(p|reel|reels)/{SC}').test(location.pathname)) return 'wrong-page';
  const btn = document.querySelector('svg[aria-label="Like"], [aria-label="Like"]');
  if (!btn)
    return document.querySelector('svg[aria-label="Unlike"], [aria-label="Unlike"]') ? 'already-liked' : 'no-like-btn';
  (btn.closest('button') || btn.closest('[role=button]') || btn).click();
  await sleep(900);
  return document.querySelector('svg[aria-label="Unlike"], [aria-label="Unlike"]') ? 'liked' : 'click-unverified';
})()"""


def _shortcode(target: str) -> str | None:
    """Post shortcode from a stored candidate id or URL.

    The ingest stores the bare shortcode, but /p/ and /reel/ paths and
    full instagram.com URLs resolve to the same identifier.
    """
    m = _SC_RE.search(target or "")
    return m.group(1) if m else None


REPOST_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const share = document.querySelector('svg[aria-label*="Share"], [aria-label*="Share" i]');
  if (!share) return 'no-share-btn';
  (share.closest('[role=button]') || share).click();
  await sleep(1500);
  const story = [...document.querySelectorAll('[role=button], span, div')]
    .find(b => /add post to your story|add to.*story/i.test(b.innerText || ''));
  if (!story) return 'no-story-option';
  (story.closest('[role=button]') || story).click();
  await sleep(1200);
  const confirm = [...document.querySelectorAll('[role=button]')]
    .find(b => /^share|^done$/i.test((b.innerText || '').trim()));
  if (confirm) { confirm.click(); return 'shared-to-story'; }
  return 'no-confirm';
})()"""


# ── Official API lane (Like Media and Comments API) ──────────────────────


async def _fb_lane_client(db):
    """Resolve the active Facebook-Login Instagram account as an API client.

    The likes endpoint only exists on graph.facebook.com — business_login
    rows (graph.instagram.com) are skipped. Rows already carrying the
    ``instagram_manage_engagement`` scope sort first; the scope lands at
    the next OAuth reconnect (the authorize URL now requests it).
    """
    from sqlalchemy import select

    from app.core.security import decrypt_token
    from app.models.social_account import SocialAccount
    from app.services.instagram_api import InstagramAPIClient

    rows = (
        (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.platform == "instagram",
                    SocialAccount.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    fb_rows = [r for r in rows if (r.meta_data or {}).get("login_type") != "business_login" and r.access_token_enc]
    if not fb_rows:
        return None, None
    fb_rows.sort(
        key=lambda r: "instagram_manage_engagement" in (r.scopes or []),
        reverse=True,
    )
    acct = fb_rows[0]
    client = InstagramAPIClient(
        access_token=decrypt_token(acct.access_token_enc),
        ig_user_id=acct.account_id,
        use_business_login_api=False,
    )
    return acct, client


async def _resolve_graph_media_id(client, action) -> str | None:
    """Map a post shortcode to the Graph media id via business_discovery.

    The shortcode is not the Graph object id, but the author's public
    ``media.permalink`` entries end with it. Cached on the action so a
    retry never pays the discovery call twice.
    """
    md = getattr(action, "meta_data", None) or {}
    cached = md.get("graph_media_id")
    if cached and str(cached).isdigit():
        return str(cached)
    sc = _shortcode(action.target_post_id)
    author = (action.target_author or "").strip().lstrip("@")
    if not sc or not author:
        return None
    try:
        disc = await client.business_discovery(author)
    except Exception as exc:  # noqa: BLE001 — discovery failure just means no API lane
        logger.info("[ig-actor] business_discovery(%s) failed: %s", author, type(exc).__name__)
        return None
    media = ((disc.get("business_discovery") or {}).get("media") or {}).get("data") or []
    for m in media:
        permalink = m.get("permalink") or ""
        if f"/{sc}/" in permalink or permalink.rstrip("/").endswith(f"/{sc}"):
            mid = str(m.get("id") or "")
            if mid.isdigit():
                action.meta_data = {**md, "graph_media_id": mid}
                return mid
    return None


def _is_permission_error(exc) -> bool:
    text = (exc.response_text or "").lower()
    return exc.status_code in (400, 403) and any(marker in text for marker in ("permission", "scope", "instagram_manage_engagement", "(#10)", "(#200)"))


async def _try_api_like(action, db) -> dict | None:
    """Like through the official API. Returns None when no API path exists
    (no Facebook-Login lane, unresolvable shortcode, scope not yet granted)
    so the caller can decide on the legacy fallback."""
    from app.services.instagram_api import InstagramAPIError

    try:
        _acct, client = await _fb_lane_client(db)
    except Exception as exc:  # noqa: BLE001 — db/decrypt failure must not kill the pass
        logger.info("[ig-actor] api lane resolution failed: %s", type(exc).__name__)
        return None
    if client is None:
        return None
    target = (action.target_post_id or "").strip()
    media_id = target if target.isdigit() else await _resolve_graph_media_id(client, action)
    if not media_id:
        return None
    try:
        await client.like(media_id=media_id)
    except InstagramAPIError as exc:
        if _is_permission_error(exc):
            # Transitional state: reconnect with instagram_manage_engagement
            # has not happened yet. Fall back rather than burn retries.
            logger.info("[ig-actor] api like %s missing scope — fallback lane", media_id)
            return None
        if exc.status_code in (400, 404):
            # Private/Story/deleted media can never be liked — permanent.
            return {"error": f"api like impossible ({exc.status_code})"}
        return {"error": f"api like failed ({exc.status_code})", "skip": True}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"api like error: {type(exc).__name__}", "skip": True}
    return {"ok": True, "resp": {"via": "graph-likes-api", "media_id": media_id}}


async def _api_comment_reply(action, db) -> dict:
    """Reply to a comment on our own media via the Graph API.

    Community-reply actions (source=community_reply, seeded by
    ``social_community``) carry ``meta_data.reply_to_comment`` — the comment
    id — plus ``social_account_id`` pinning the account that owns the media
    so the reply posts as the right IG user. Replies on our own media are
    allowed on both token lanes (``instagram_manage_comments`` on
    graph.facebook.com, ``instagram_business_manage_comments`` on
    graph.instagram.com).
    """
    import uuid

    from sqlalchemy import select

    from app.core.security import decrypt_token
    from app.models.social_account import SocialAccount
    from app.services.instagram_api import InstagramAPIClient

    md = getattr(action, "meta_data", None) or {}
    reply_to = md.get("reply_to_comment")
    if not reply_to:
        return {"error": "ig comment reply missing reply_to_comment", "skip": True}
    acct_id = md.get("social_account_id")
    acc = None
    if acct_id:
        try:
            acc = (
                await db.execute(select(SocialAccount).where(SocialAccount.id == uuid.UUID(str(acct_id))))
            ).scalars().first()
        except (ValueError, AttributeError):
            acc = None
    if acc is None:
        # Fallback: the FB-login lane is the battle-tested comments path.
        acc, _ = await _fb_lane_client(db)
        if acc is None:
            return {"error": "no-ig-api-lane", "skip": True}
    biz = (acc.meta_data or {}).get("login_type") == "business_login"
    client = InstagramAPIClient(
        access_token=decrypt_token(acc.access_token_enc),
        ig_user_id=acc.account_id,
        use_business_login_api=biz,
    )
    try:
        res = await client.reply_to_comment(str(reply_to), action.comment_draft or "")
        return {"ok": True, "resp": {"via": "graph-reply", "reply_id": res.get("id")}}
    except Exception as exc:  # noqa: BLE001 — capability refusals must not retry forever
        err = str(exc)
        logger.warning("[ig-actor] comment reply refused: %s", err[:200])
        if _is_permission_error(exc):
            return {"error": f"api_refused: {err[:160]}", "skip": True}
        return {"error": f"api_refused: {err[:160]}", "skip": True}


async def act(action, db) -> dict:
    if action.action == "comment":
        # Only community replies to our own media are auto-acted — outbound
        # comments on other people's posts stay on the phone-ADB lane.
        md = getattr(action, "meta_data", None) or {}
        if not md.get("reply_to_comment"):
            return {"error": "ig: comment not auto-acted", "skip": True}
        return await _api_comment_reply(action, db)
    if action.action not in ("like", "repost"):
        return {"error": f"ig: {action.action} not auto-acted", "skip": True}
    if action.action == "like":
        # API-first: the official Like Media and Comments endpoint is the
        # only fully Meta-compliant lane — browser clicks are the fallback.
        api_res = await _try_api_like(action, db)
        if api_res is not None:
            return api_res
    sc = action.target_post_id
    if action.action == "like":
        sc = _shortcode(sc)
        if not sc:
            # Nothing to navigate to — fail fast instead of liking
            # whatever page the browser happens to be on.
            return {"error": "target is not an IG post shortcode/url"}
    async with httpx.AsyncClient(base_url=BRIDGE, timeout=60) as c:
        try:
            # Routine starts must NOT force-restart the shared
            # engagement-browser — a 409 means another platform holds it;
            # skip and retry on the next sweep.
            started = await c.post("/session/start", json={"platform": "instagram"})
        except Exception:
            return {"error": "browser busy", "skip": True}
        if started.status_code >= 400:
            return {"error": f"browser busy: HTTP {started.status_code}", "skip": True}
        if action.action == "repost":
            await c.post("/session/navigate", json={"url": f"https://www.instagram.com/p/{sc}/"})
            await asyncio.sleep(6)
            r = await c.post("/session/evaluate", json={"expression": REPOST_JS})
            res = r.json().get("result", "")
            if res == "shared-to-story":
                return {"ok": True, "resp": {"via": "share-to-story"}}
            return {"error": res or "share sheet failed", "skip": True}
        # Open the post page first — the feed may not even contain the
        # target, and a login wall means the click never happens.
        nav = await c.post("/session/navigate", json={"url": f"https://www.instagram.com/p/{sc}/"})
        if nav.status_code >= 400:
            return {"error": f"browser busy: HTTP {nav.status_code}", "skip": True}
        await asyncio.sleep(6)
        logged_out = await c.post("/session/evaluate", json={"expression": LOGGED_OUT_JS})
        if logged_out.json().get("result") is True:
            return {"error": "instagram session logged out", "skip": True}
        r = await c.post("/session/evaluate", json={"expression": LIKE_JS.replace("{SC}", sc)})
        res = r.json().get("result", "")
    if res == "liked":
        return {"ok": True}
    if res == "already-liked":
        return {"ok": True, "resp": {"note": res}}
    if not res or res in ("wrong-page", "no-like-btn", "click-unverified"):
        # empty eval = browser stolen mid-call; the rest mean the like
        # state is unconfirmed — retry next pass rather than claim success.
        return {"error": res or "browser busy", "skip": True}
    logger.warning("[ig-actor] like %s: %s", sc, res)
    return {"error": res}
