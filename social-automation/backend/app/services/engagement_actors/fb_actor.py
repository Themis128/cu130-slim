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
BRIDGE = os.environ.get("FB_BROWSER_URL") or os.environ.get("ENGAGEMENT_BROWSER_URL", "http://engagement-browser:9223")
HEADERS = {"X-Platform": "facebook"}

# True only on the logged-out / account-chooser pages.
LOGGED_OUT_JS = (
    "(() => !!document.querySelector('input[name=email]')"
    " || /Continue as|Use another profile|Log in to Facebook/i.test((document.body && document.body.innerText) || ''))()"
)

LIKE_JS = """(() => {
  const btn = document.querySelector('[aria-label="Like"], [aria-label*="like" i]');
  if (!btn) return 'no-btn';
  (btn.closest('[role=button]') || btn).click();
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


async def act(action, db) -> dict:
    if action.action not in ("like", "comment"):
        return {"error": f"fb: {action.action} not auto-acted", "skip": True}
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
        logged_out = await c.post("/session/evaluate", json={"expression": LOGGED_OUT_JS}, headers=HEADERS)
        if logged_out.json().get("result") is True:
            return {"error": "facebook session logged out", "skip": True}

        if action.action == "like":
            r = await c.post("/session/evaluate", json={"expression": LIKE_JS}, headers=HEADERS)
            res = r.json().get("result", "")
            return {"ok": True} if res == "liked" else {"error": res, "skip": True}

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
