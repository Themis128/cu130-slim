"""LinkedIn engagement actor — comment via official API, like via sidecar.

Comments go through the Community Management API first (``w_member_social``
grant on app 264925843) — the sanctioned lane that keeps working while
browser-touching lanes are paused. Likes/reposts have no member API
equivalent and run through the logged-in browser session's post-permalink
UI (the voyager reactions endpoint 400s — verified 2026-11-23).
"""

import asyncio
import json
import logging

import httpx

logger = logging.getLogger(__name__)

SIDECAR = "http://linkedin-browser-sidecar:9225"

# Likes/reposts run through the real post permalink UI — the voyager
# socialDashReactions endpoint now 400s on every threadKey form (verified
# live 2026-11-23), while the rendered Like/Repost buttons work and are
# also the more human-looking path. Permalink format verified against
# urn:li:activity / urn:li:share post ids.
POST_URL = "https://www.linkedin.com/feed/update/{PID}/"

LIKE_UI_JS = """return await (async () => {
  const sleep=(ms)=>new Promise(r=>setTimeout(r,ms));
  const find=()=>[...document.querySelectorAll('button')]
    .find(b=>(b.getAttribute('aria-label')||'').startsWith('Reaction button state'));
  let b=null;
  for(let i=0;i<30;i++){ b=find(); if(b) break; await sleep(1000); }
  if(!b) return 'no-like-button';
  const st=()=>{const n=find(); return n?n.getAttribute('aria-label'):''};
  if(/Like/.test(st()) && !/no reaction/i.test(st())) return 'already-liked';
  b.click();
  for(let i=0;i<12;i++){ await sleep(700);
    const s=st();
    if(/Like/.test(s) && !/no reaction/i.test(s)) return 'liked';
    if(/Celebrate|Support|Love|Insightful|Funny/.test(s)) return 'other-reaction:'+s;
  }
  return 'click-unverified';
})()"""

REPOST_UI_JS = """return await (async () => {
  const sleep=(ms)=>new Promise(r=>setTimeout(r,ms));
  const repostBtn=()=>[...document.querySelectorAll('button')]
    .find(b=>/^repost$/i.test((b.getAttribute('aria-label')||'').trim()));
  let b=null;
  for(let i=0;i<30;i++){ b=repostBtn(); if(b) break; await sleep(1000); }
  if(!b) return 'no-repost-button';
  b.click(); await sleep(1500);
  const item=[...document.querySelectorAll('[role=menuitem],[role=option],[role=button],li *')]
    .find(e=>/^repost instantly$/i.test((e.textContent||'').trim()) ||
             /^repost$/i.test((e.getAttribute('aria-label')||'').trim()));
  if(!item) { document.body.click(); return 'no-repost-menu-item'; }
  item.click(); await sleep(2000);
  // LinkedIn may show a confirm dialog — accept if present.
  const ok=[...document.querySelectorAll('button')]
    .find(x=>/^repost$|^confirm|^yes/i.test((x.textContent||x.getAttribute('aria-label')||'').trim()));
  if(ok){ ok.click(); await sleep(1500); }
  return 'reposted';
})()"""

COMMENT_JS = """return await (async () => {
  const res = await fetch('/voyager/api/voyagerSocialDashComments?decorationId=com.linkedin.voyager.dash.deco.social.SocialComment-26', {
    method: 'POST', credentials: 'include',
    headers: {'csrf-token': document.cookie.match(/JSESSIONID="?([^";]+)/)?.[1] || '',
              'Content-Type': 'application/json'},
    body: JSON.stringify({commentary: {text: {text: {TEXT}}}, threadUrn: '{URN}'})
  });
  return res.status;
})()"""


async def _health(c):
    return (await c.get("/health")).json()


async def _api_comment(action, db) -> dict | None:
    """Post the comment through the official API.

    Returns:
      - ``{"ok": True, ...}`` on success
      - ``{"error": ..., "skip": True}`` on a definitive API refusal —
        the platform answered, so retrying via the browser sidecar would
        risk a duplicate or violate the LinkedIn cooldown policy
      - ``None`` on infrastructure failure (no account/token, timeout,
        decrypt error) so the caller may fall back to the sidecar
    """
    try:
        from sqlalchemy import select

        from app.core.security import decrypt_token
        from app.models.social_account import SocialAccount
        from app.services.linkedin_api import LinkedInAPIClient

        reply_to = (getattr(action, "meta_data", None) or {}).get("reply_to_comment")
        if reply_to:
            # Community reply — posts AS THE ORG PAGE under our own post
            # (w_organization_social_feed). Replying to comments on our
            # posts is the one place the page may comment.
            from app.services.linkedin_feed import comment as feed_comment

            res = await feed_comment(
                "organization",
                action.target_post_id,
                action.comment_draft,
                parent_comment=reply_to,
            )
            if res.get("ok"):
                return {"ok": True, "resp": {"via": "org-reply", "comment_id": res.get("commentUrn") or res.get("id")}}
            if res.get("dry_run"):
                return {"error": "api_refused: LINKEDIN_FEED_WRITES off", "skip": True}
            if res.get("error"):
                return {"error": f"api_refused: {res['error']}", "skip": True}
            return None
        acc = (
            (
                await db.execute(
                    select(SocialAccount).where(
                        SocialAccount.platform == "linkedin",
                        SocialAccount.account_type == "person",
                        SocialAccount.status == "active",
                    )
                )
            )
            .scalars()
            .first()
        )
        if not acc or not acc.access_token_enc:
            return None
        token = decrypt_token(bytes(acc.access_token_enc))
        meta = acc.meta_data or {}
        actor_urn = str(meta.get("author_urn") or f"urn:li:person:{acc.account_id}")
        client = LinkedInAPIClient(access_token=token)
        res = await client.create_comment(
            post_urn=action.target_post_id,
            text=action.comment_draft,
            creator_urn=actor_urn,
        )
        if res.success:
            return {"ok": True, "resp": {"via": "official-api", "comment_id": res.platform_post_id}}
        logger.warning("[li-actor] api comment refused: %s", res.error)
        # Capability refusals (groupPost threadUrn / unsupported object type)
        # are NOT definitive answers — the sidecar's voyager threadUrn comment
        # is the working lane for group posts. Fall through to it; a real API
        # refusal means nothing was posted, so no duplicate risk.
        err = res.error or ""
        if "groupPost" in err or "threadUrn" in err:
            return None
        return {"error": f"api_refused: {err}", "skip": True}
    except Exception as exc:  # noqa: BLE001 — fall back to sidecar
        logger.warning("[li-actor] api comment path error: %s", exc)
        return None


async def _guard_comment(action, db) -> str | None:
    """Last-line check before a comment reaches LinkedIn.

    Normalises stored LLM wrappers in place (``{"comment": ...}``, code
    fences) and re-checks groundedness against the source post when the
    candidate row is reachable. Returns a skip reason, or ``None``.
    """
    from app.services.engagement_grounding import comment_style_check, groundedness_check, normalize_llm_comment

    draft = normalize_llm_comment(action.comment_draft or "")
    if draft is None:
        return "malformed draft"
    action.comment_draft = draft
    source, pinned = "", None
    reply_ctx = (getattr(action, "meta_data", None) or {}).get("commenter_text")
    if db is not None:
        try:
            from sqlalchemy import select

            from app.models.engagement import EngagementCandidate

            cand = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == action.target_post_id))).scalars().first()
            if cand is not None:
                source = getattr(cand, "post_text", "") or ""
                pinned = (getattr(cand, "meta_data", None) or {}).get("pinned_media")
        except Exception:  # noqa: BLE001 — grounding still runs on canned/empty source
            logger.debug("[li-actor] candidate lookup failed", exc_info=True)
    if reply_ctx:
        source = reply_ctx
    ok, reason = groundedness_check(draft, source, pinned_media=pinned)
    if not ok:
        return f"ungrounded: {reason}"
    ok, reason = comment_style_check(draft)
    return None if ok else f"style: {reason}"


async def act(action, db) -> dict:
    if action.action == "comment" and action.comment_draft:
        guard_reason = await _guard_comment(action, db)
        if guard_reason:
            logger.warning("[li-actor] comment blocked: %s", guard_reason)
            return {"error": guard_reason, "skip": True}
        api_res = await _api_comment(action, db)
        if api_res is not None:
            return api_res
        # api_res None → infra failure only; API refusals return early above

    from app.core.config import get_settings

    if not getattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", True):
        return {"error": "sidecar_disabled", "skip": True}

    async with httpx.AsyncClient(base_url=SIDECAR, timeout=60) as c:
        h = await _health(c)
        if h.get("rate_limited"):
            return {"error": "rate_limited", "skip": True}
        if not h.get("has_session"):
            return {"error": "no_session"}

        if action.action in ("like", "repost"):
            url = POST_URL.replace("{PID}", action.target_post_id)
            await c.post("/debug/navigate", json={"url": url})
            await asyncio.sleep(4)
            expr = LIKE_UI_JS if action.action == "like" else REPOST_UI_JS
            r = await c.post("/debug/eval", json={"expr": expr}, timeout=120)
            res = r.json().get("result")
            if res in ("liked", "already-liked", "reposted"):
                return {"ok": True, "resp": {"ui": res, "url": url}}
            logger.warning("[li-actor] %s ui failed: %s", action.action, res)
            return {"error": f"ui_{action.action}: {res}"}
        elif action.action == "comment":
            if not action.comment_draft:
                return {"error": "empty comment draft"}
            expr = COMMENT_JS.replace("{TEXT}", json.dumps(action.comment_draft)).replace("{URN}", action.target_post_id)
            r = await c.post("/debug/eval", json={"expr": expr})
        else:
            return {"error": f"{action.action} not implemented for linkedin", "skip": True}

        status = r.json().get("result")
        if str(status).startswith("2"):
            return {"ok": True, "resp": {"voyager_status": status}}
        logger.warning("[li-actor] %s failed: %s", action.action, r.text[:200])
        return {"error": f"voyager {status}"}
