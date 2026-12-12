"""Celery task — Instagram access token auto-refresh.

Instagram long-lived access tokens expire after 60 days. This task
checks all Instagram accounts weekly and refreshes tokens that will
expire within 5 days via the Instagram Graph API:

    GET https://graph.instagram.com/refresh_access_token
        ?grant_type=ig_refresh_token
        &access_token=<LONG_LIVED_ACCESS_TOKEN>

Refreshed tokens are valid for 60 days from the refresh date.

This task also validates tokens by calling the /me endpoint and
marks accounts with invalid tokens for re-authentication.

The task runs weekly via Celery beat.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.security import decrypt_token, encrypt_token
from app.models.social_account import SocialAccount
from app.services.meta_graph import FACEBOOK_GRAPH_BASE, FACEBOOK_GRAPH_VERSION
from app.services.slack_notifications import post_alert_to_slack, session_heal_buttons
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

celery_app.set_default()
celery_app.set_current()

logger = logging.getLogger(__name__)

GRAPH_IG_URL = "https://graph.instagram.com"
# Versioned Graph API base (Meta recommends explicit versioning).
GRAPH_FB_URL = f"{FACEBOOK_GRAPH_BASE}/{FACEBOOK_GRAPH_VERSION}"
# Must exceed the beat interval (daily) with margin: the old weekly run with a
# 5-day window let a token at 6 days left lapse before the next run (401s).
# Meta allows ig_refresh_token any time after the token is 24h old.
REFRESH_THRESHOLD_DAYS = 14  # Refresh if token expires within 14 days


def _is_facebook_token(token: str) -> bool:
    """Facebook User Access Tokens start with 'EAA'; Instagram tokens start with 'IGQ'."""
    return token.startswith("EAA")


def _is_oauth_expired_error(resp: httpx.Response) -> bool:
    """Detect Meta OAuthException code 190 (session expired/invalid).

    Expired sessions return 401 on some endpoints but 400 on others
    (e.g. /media). Parse the error body instead of trusting the status.
    Do NOT treat every OAuthException as expiry: deprecated/invalid fields
    are OAuthExceptions too (notably code 12 for the removed Facebook
    ``username`` field) and were false-positiveing healthy accounts into
    reconnect_required.
    """
    try:
        err = resp.json().get("error") or {}
    except Exception:
        return False
    return err.get("code") == 190


def _uses_facebook_graph(token: str, meta: dict) -> bool:
    """Choose the Graph host that can parse this credential.

    Instagram Unified Login and Facebook-login onboarding rows mint Meta/EAA
    tokens; those are valid on graph.facebook.com and are rejected as
    unparseable on graph.instagram.com. Instagram Business Login tokens are
    the only rows that belong on graph.instagram.com. Token-prefix fallback
    keeps legacy rows without login_type on the historical behaviour.
    """
    login_type = (meta or {}).get("login_type")
    if login_type in {"unified_login", "fb_onboarding", "facebook_login"}:
        return True
    if login_type == "business_login":
        return False
    return _is_facebook_token(token)


async def _mark_reconnect_required(db: AsyncSession, account: SocialAccount, meta: dict, error: str) -> None:
    """Mark an account expired so the UI surfaces a reconnect prompt, and alert Slack once."""
    meta["instagram_token_status"] = "expired"
    meta["instagram_token_error"] = error[:500]
    meta["instagram_token_checked_at"] = datetime.now(UTC).isoformat()
    meta["reconnect_required"] = True
    account.meta_data = meta
    account.status = "expired"
    flag_modified(account, "meta_data")
    await db.commit()
    try:
        alert_text = "\n".join(
            [
                "*Instagram account needs reconnection*",
                f"• Account: @{account.username or account.account_id}",
                "• What to do: open SocialAuto → Accounts → Instagram → Reconnect.",
                f"• Reason: {error[:200]}",
                "_Cloudless · Clear skies. Zero friction._",
            ]
        )[:2000]
        await post_alert_to_slack(
            alert_text,
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": alert_text}}] + session_heal_buttons(),
        )
    except Exception:
        logger.debug("Slack reconnect alert failed (non-fatal)", exc_info=True)


_worker_db = task_session


def _run_async(coro):
    """Run an async coroutine in a sync Celery context."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import threading

            result = {}

            def _runner():
                new_loop = asyncio.new_event_loop()
                try:
                    result["value"] = new_loop.run_until_complete(coro)
                except Exception as exc:
                    result["error"] = exc
                finally:
                    new_loop.close()

            t = threading.Thread(target=_runner)
            t.start()
            t.join()
            if "error" in result:
                raise result["error"]
            return result.get("value")
    except RuntimeError:
        pass
    return run_async(coro)


@celery_app.task(name="app.worker.tasks.instagram_token_refresh.refresh_instagram_tokens")
def refresh_instagram_tokens() -> dict:
    """Refresh Instagram long-lived access tokens before they expire."""
    res = _run_async(_refresh_instagram_tokens_async())
    return res if isinstance(res, dict) else {}


async def _refresh_instagram_tokens_async() -> dict:
    """Async implementation of the Instagram token refresh task."""
    stats = {
        "accounts_checked": 0,
        "tokens_refreshed": 0,
        "tokens_valid": 0,
        "tokens_invalid": 0,
        "errors": 0,
        "skipped_no_token": 0,
    }

    async with _worker_db() as db:
        result = await db.execute(
            select(SocialAccount).where(
                # Facebook user tokens power Instagram Graph API publishing
                # (_resolve_ig_user_token) — they must be refreshed too, or IG
                # publishing dies even when the IG account looks healthy.
                SocialAccount.platform.in_(["instagram", "facebook"]),
                SocialAccount.status == "active",
            )
        )
        accounts = result.scalars().all()

        for account in accounts:
            stats["accounts_checked"] += 1
            meta = account.meta_data or {}

            if not account.access_token_enc:
                stats["skipped_no_token"] += 1
                logger.info(
                    "Instagram token refresh: account %s has no access token. Skipping.",
                    account.id,
                )
                continue

            try:
                token = decrypt_token(account.access_token_enc)
            except Exception as exc:
                stats["tokens_invalid"] += 1
                logger.warning(
                    "Instagram token refresh: account %s has invalid encrypted token: %s",
                    account.id,
                    exc,
                )
                meta["instagram_token_status"] = "invalid"
                meta["instagram_token_error"] = "decryption_failed"
                meta["instagram_token_checked_at"] = datetime.now(UTC).isoformat()
                account.meta_data = meta
                flag_modified(account, "meta_data")
                await db.commit()
                continue

            # 1. Validate token by calling /me
            is_fb_token = _uses_facebook_graph(token, meta)
            graph_base = GRAPH_FB_URL if is_fb_token else GRAPH_IG_URL
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    resp = await client.get(
                        f"{graph_base}/me",
                        # ``id`` is sufficient for an authentication probe.
                        # Do not request ``username``: it is removed on the
                        # Facebook User object and Meta returns OAuthException
                        # code 12 for otherwise healthy tokens.
                        params={"fields": "id", "access_token": token},
                    )

                    if resp.status_code == 200:
                        user_data = resp.json()
                        logger.info(
                            "Instagram token valid for account %s (user: @%s)",
                            account.id,
                            user_data.get("username", "?"),
                        )
                    elif resp.status_code == 401 or _is_oauth_expired_error(resp):
                        stats["tokens_invalid"] += 1
                        logger.warning(
                            "Instagram token invalid for account %s: %d %s",
                            account.id,
                            resp.status_code,
                            resp.text[:200],
                        )
                        await _mark_reconnect_required(db, account, meta, resp.text)
                        continue
                    else:
                        logger.warning(
                            "Instagram token check returned %d for account %s",
                            resp.status_code,
                            account.id,
                        )
            except Exception as exc:
                stats["errors"] += 1
                logger.warning(
                    "Instagram token validation failed for account %s: %s",
                    account.id,
                    exc,
                )
                continue

            # 2. Check token expiry — prefer the token_expires_at column,
            #    fall back to legacy meta key, then debug_token for Meta
            #    (EAA) tokens with no recorded expiry.
            expires_at: datetime | None = account.token_expires_at
            if expires_at is not None and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at is None:
                expires_at_str = meta.get("instagram_token_expires_at")
                if expires_at_str:
                    try:
                        expires_at = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
                    except Exception:
                        expires_at = None
            if expires_at is None and is_fb_token:
                # debug_token returns the real expiry; expires_at=0 means a
                # never-expiring token (e.g. long-lived Page token).
                try:
                    settings = get_settings()
                    async with httpx.AsyncClient(timeout=30.0) as client:
                        dbg = await client.get(
                            f"{GRAPH_FB_URL}/debug_token",
                            params={
                                "input_token": token,
                                "access_token": f"{settings.FACEBOOK_CLIENT_ID}|{settings.FACEBOOK_CLIENT_SECRET}",
                            },
                        )
                    d = (dbg.json() or {}).get("data", {}) if dbg.status_code == 200 else {}
                    exp = d.get("expires_at") or d.get("data_access_expires_at")
                    if exp:
                        expires_at = datetime.fromtimestamp(int(exp), UTC)
                    elif d.get("expires_at") == 0:
                        meta["instagram_token_status"] = "valid"
                        meta["token_never_expires"] = True
                        meta["instagram_token_checked_at"] = datetime.now(UTC).isoformat()
                        meta.pop("reconnect_required", None)
                        meta.pop("instagram_token_error", None)
                        account.meta_data = meta
                        flag_modified(account, "meta_data")
                        await db.commit()
                        stats["tokens_valid"] += 1
                        logger.info("Meta token for account %s never expires — skipping", account.id)
                        continue
                except Exception as exc:
                    logger.warning("debug_token lookup failed for account %s: %s", account.id, exc)
            # Backfill the column so future checks don't depend on meta.
            if expires_at is not None and account.token_expires_at is None:
                account.token_expires_at = expires_at

            needs_refresh = True
            if expires_at is not None:
                days_until_expiry = (expires_at - datetime.now(UTC)).days
                # Proactive reconnect alert — Meta user tokens cannot always
                # be revived after expiry, so warn ahead of the deadline.
                if 0 <= days_until_expiry <= 7 and not meta.get("expiry_alert_sent"):
                    try:
                        expiry_text = "\n".join(
                            [
                                f"*{account.platform.title()} token expires in {days_until_expiry}d*",
                                f"• Account: @{account.username or account.account_id}",
                                "• What to do: open SocialAuto → Accounts → Reconnect to keep auto-refresh working.",
                                "_Cloudless · Clear skies. Zero friction._",
                            ]
                        )[:2000]
                        await post_alert_to_slack(
                            expiry_text,
                            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": expiry_text}}] + session_heal_buttons(),
                        )
                        meta["expiry_alert_sent"] = True
                    except Exception:
                        logger.debug("Slack expiry alert failed (non-fatal)", exc_info=True)
                elif days_until_expiry > 7:
                    meta.pop("expiry_alert_sent", None)
                if days_until_expiry > REFRESH_THRESHOLD_DAYS:
                    needs_refresh = False
                    stats["tokens_valid"] += 1
                    logger.info(
                        "Instagram token for account %s expires in %d days — no refresh needed",
                        account.id,
                        days_until_expiry,
                    )

            if not needs_refresh:
                meta["instagram_token_status"] = "valid"
                meta["instagram_token_checked_at"] = datetime.now(UTC).isoformat()
                meta.pop("reconnect_required", None)
                account.meta_data = meta
                flag_modified(account, "meta_data")
                await db.commit()
                continue

            # 3. Refresh the token
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    if is_fb_token:
                        # Facebook User Access Token: use fb_exchange_token
                        settings = get_settings()
                        resp = await client.get(
                            f"{GRAPH_FB_URL}/oauth/access_token",
                            params={
                                "grant_type": "fb_exchange_token",
                                "client_id": settings.FACEBOOK_CLIENT_ID,
                                "client_secret": settings.FACEBOOK_CLIENT_SECRET,
                                "fb_exchange_token": token,
                            },
                        )
                    else:
                        # Instagram Access Token: use ig_refresh_token
                        resp = await client.get(
                            f"{GRAPH_IG_URL}/refresh_access_token",
                            params={
                                "grant_type": "ig_refresh_token",
                                "access_token": token,
                            },
                        )

                    if resp.status_code != 200:
                        stats["errors"] += 1
                        logger.warning(
                            "Instagram token refresh failed for account %s: %d %s",
                            account.id,
                            resp.status_code,
                            resp.text[:200],
                        )
                        if _is_oauth_expired_error(resp):
                            # Session already dead — ig_refresh_token can't revive it.
                            await _mark_reconnect_required(db, account, meta, resp.text)
                        else:
                            meta["instagram_token_status"] = "refresh_failed"
                            meta["instagram_token_error"] = resp.text[:500]
                            meta["instagram_token_checked_at"] = datetime.now(UTC).isoformat()
                            account.meta_data = meta
                            flag_modified(account, "meta_data")
                            await db.commit()
                        continue

                    data = resp.json()
                    new_token = data.get("access_token")
                    expires_in = data.get("expires_in", 5184000)  # 60 days default

                    if not new_token:
                        stats["errors"] += 1
                        logger.warning(
                            "Instagram token refresh returned no token for account %s",
                            account.id,
                        )
                        continue

                    # 4. Encrypt and store the new token
                    new_token_enc = encrypt_token(new_token)
                    account.access_token_enc = new_token_enc

                    new_expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
                    account.token_expires_at = new_expires_at
                    meta["instagram_token_status"] = "refreshed"
                    meta["instagram_token_expires_at"] = new_expires_at.isoformat()
                    meta["instagram_token_refreshed_at"] = datetime.now(UTC).isoformat()
                    meta["instagram_token_checked_at"] = datetime.now(UTC).isoformat()
                    meta.pop("reconnect_required", None)
                    meta.pop("instagram_token_error", None)
                    account.meta_data = meta
                    flag_modified(account, "meta_data")
                    flag_modified(account, "access_token_enc")
                    account.token_expires_at = new_expires_at
                    await db.commit()

                    stats["tokens_refreshed"] += 1
                    logger.info(
                        "Instagram token refreshed for account %s — valid until %s",
                        account.id,
                        new_expires_at.strftime("%Y-%m-%d"),
                    )

            except Exception as exc:
                stats["errors"] += 1
                logger.error(
                    "Instagram token refresh error for account %s: %s",
                    account.id,
                    exc,
                    exc_info=True,
                )

    logger.info("Instagram token refresh complete: %s", stats)
    return stats
