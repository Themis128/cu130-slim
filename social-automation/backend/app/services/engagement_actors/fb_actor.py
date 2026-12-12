"""Facebook engagement actor — like/comment via in-page UI on group posts.

Navigates to the post permalink first, then clicks Like / focuses the
comment box, types and submits. Meta hard-cap: 5 comments/hour enforced
at queue layer. Reposts are never auto-acted.
"""

import asyncio
import json
import logging
import os

import httpx

logger = logging.getLogger(__name__)
# Same dedicated browser as the FB group ingest (see engagement_ingest_fb).
BRIDGE = os.environ.get("FB_BROWSER_URL") or "http://facebook-engagement-browser:9223"
HEADERS = {"X-Platform": "facebook"}

# True only on the logged-out / account-chooser pages.
LOGGED_OUT_JS = (
    "(() => !!document.querySelector('input[name=email]')"
    " || /Continue as|Use another profile|Log in to Facebook/i.test((document.body && document.body.innerText) || ''))()"
)

# Post-load page-state probe, evaluated AFTER navigate+settle and BEFORE
# any click. Returns one of: login_wall | unavailable | checkpoint |
# rate_limited | ok. Distinct skip reasons let the sweep back off
# instead of retry-clicking a dead page.
PAGE_STATE_JS = """(() => {
  const t = ((document.body && document.body.innerText) || '').slice(0, 30000);
  if (document.querySelector('input[name=email]')
      || /Continue as|Use another profile|Log in to Facebook/i.test(t)) return 'login_wall';
  if (/content isn't available|post unavailable|may have been deleted|link you followed may be broken|sorry, this content/i.test(t)) return 'unavailable';
  if (/checkpoint|security check|suspicious activity|verify your identity|confirm your identity|unusual activity/i.test(t)) return 'checkpoint';
  if (/try again later|rate limit|slow down|temporarily blocked|action blocked|you can't use this feature/i.test(t)) return 'rate_limited';
  return 'ok';
})()"""

_PAGE_STATE_SKIP = {
    "login_wall": "facebook session logged out",
    "unavailable": "post unavailable",
    "checkpoint": "checkpoint/security check",
    "rate_limited": "rate limited/blocked",
}

# Scoped to the post container: the permalink page's own article inside
# role=main, so comment-like buttons deeper in threads can't be hit.
# 'already-liked' is a success-equivalent, not a failure.
LIKE_JS = """(() => {
  const scope = document.querySelector('div[role=main] [role=article]')
    || document.querySelector('[role=article]') || document;
  const btns = [...scope.querySelectorAll('[aria-label]')]
    .filter(b => /like/i.test(b.getAttribute('aria-label') || ''));
  const like = btns.find(b => (b.getAttribute('aria-label') || '').toLowerCase() === 'like') || btns[0];
  if (!like) return 'no-btn';
  const label = (like.getAttribute('aria-label') || '').toLowerCase();
  if (label.includes('unlike') || like.getAttribute('aria-pressed') === 'true') return 'already-liked';
  (like.closest('[role=button]') || like).click();
  return 'liked';
})()"""


async def navigate(c, url: str) -> int:
    """Navigate the bridge page; recover once from a dead browser.

    The bridge answers 400 "No active browser session" when the login
    detection loop timed out and closed the browser while the session
    state still says "waiting" — a plain /session/start then just reports
    ``reused``. With no live browser there is nothing to tear down, so a
    forced restart is safe (it re-opens the persistent profile, which
    still holds the Facebook cookies).
    """
    r = await c.post("/session/navigate", json={"url": url}, headers=HEADERS)
    if r.status_code == 400:
        s = await c.post("/session/start", json={"platform": "facebook", "force": True}, headers=HEADERS)
        if s.status_code < 400:
            r = await c.post("/session/navigate", json={"url": url}, headers=HEADERS)
    return r.status_code


async def _api_comment_reply(action, db) -> dict:
    """Reply to a comment on the page's own post via the Graph API.

    Community-reply actions (source=community_reply, seeded by
    ``social_community``) carry ``meta_data.reply_to_comment`` — the comment
    id — and ``social_account_id`` pinning the page account. The page's own
    comment threads are the one place a page may comment, and the Graph
    ``/{comment_id}/comments`` reply beats driving a browser Reply button.
    """
    import uuid

    from sqlalchemy import select

    from app.core.security import decrypt_token
    from app.models.social_account import SocialAccount
    from app.services.facebook_api import FacebookAPIClient

    md = getattr(action, "meta_data", None) or {}
    reply_to = md.get("reply_to_comment")
    if not reply_to:
        return {"error": "fb comment reply missing reply_to_comment", "skip": True}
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
        acc = (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.platform == "facebook",
                    SocialAccount.account_type == "page",
                    SocialAccount.status == "active",
                )
            )
        ).scalars().first()
    if acc is None or not acc.access_token_enc:
        return {"error": "no-fb-page-account", "skip": True}
    client = FacebookAPIClient(access_token=decrypt_token(acc.access_token_enc), page_id=acc.account_id)
    try:
        res = await client.reply_to_comment(str(reply_to), action.comment_draft or "")
        return {"ok": True, "resp": {"via": "graph-reply", "reply_id": res.get("id")}}
    except Exception as exc:  # noqa: BLE001 — capability refusals must not retry forever
        err = str(exc)
        logger.warning("[fb-actor] comment reply refused: %s", err[:200])
        return {"error": f"api_refused: {err[:160]}", "skip": True}


async def act(action, db) -> dict:
    if action.action not in ("like", "comment"):
        return {"error": f"fb: {action.action} not auto-acted", "skip": True}
    md = getattr(action, "meta_data", None) or {}
    if action.action == "comment" and md.get("reply_to_comment"):
        # Community reply on the page's own post — Graph API lane, posts
        # as the page. Browser comments stay for outbound engagement.
        return await _api_comment_reply(action, db)
    url = action.target_post_id or ""
    if not url.startswith("https://"):
        # Pre-permalink candidates stored an href fragment — there is
        # nothing to navigate to, so fail fast instead of clicking
        # whatever page the browser happens to be on.
        return {"error": "target is not a post permalink"}
    async with httpx.AsyncClient(base_url=BRIDGE, timeout=90) as c:
        try:
            started = await c.post("/session/start", json={"platform": "facebook"}, headers=HEADERS)
        except Exception:
            return {"error": "browser busy", "skip": True}
        if started.status_code >= 400:
            return {"error": "browser busy", "skip": True}

        draft = ""
        if action.action == "comment":
            from app.services.engagement_grounding import normalize_llm_comment

            raw = action.comment_draft or ""
            draft = normalize_llm_comment(raw) or ""
            if not draft:
                return {"error": "empty draft" if not raw else "malformed draft"}

        if await navigate(c, url) >= 400:
            return {"error": "browser busy", "skip": True}
        await asyncio.sleep(6)
        state = await c.post("/session/evaluate", json={"expression": PAGE_STATE_JS}, headers=HEADERS)
        page_state = state.json().get("result", "ok")
        if page_state != "ok":
            # Dead-end pages (deleted post, checkpoint, rate limit, login
            # wall) — abort BEFORE any click; the reason is distinct so
            # the sweep can tell "retry later" from "never actionable".
            return {"error": _PAGE_STATE_SKIP.get(page_state, f"page state: {page_state}"), "skip": True}

        if action.action == "like":
            r = await c.post("/session/evaluate", json={"expression": LIKE_JS}, headers=HEADERS)
            res = r.json().get("result", "")
            # 'already-liked' = desired end state already reached.
            return {"ok": True} if res in ("liked", "already-liked") else {"error": res, "skip": True}

        expr = f"""(async () => {{
              const sleep=ms=>new Promise(r=>setTimeout(r,ms));
              const box = document.querySelector('div[contenteditable=true][role=textbox], form[role=presentation] div[contenteditable=true]');
              if (!box) return 'no-comment-box';
              box.focus();
              const text = {json.dumps(draft)};
              for (const ch of text) {{
                document.execCommand('insertText', false, ch);
                await new Promise(r => setTimeout(r, 30 + Math.random()*90));
              }}
              const btn = [...document.querySelectorAll('[role=button]')].find(b => /comment|post/i.test(b.getAttribute('aria-label')||''));
              if (!btn) return 'no-submit';
              btn.click();
              return 'commented';
            }})()"""
        r = await c.post("/session/evaluate", json={"expression": expr}, headers=HEADERS)
        res = r.json().get("result", "")
        if res == "commented":
            return {"ok": True}
        return {"error": res or "eval failed", "skip": res == "no-comment-box"}
