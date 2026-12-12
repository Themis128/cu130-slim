"""Standalone Facebook Graph API client.

This module wraps the Facebook Graph API calls needed for the Cloudless social
stack without depending on the database or Celery worker. It is consumed by:

- ``app/api/facebook.py`` for the Facebook endpoints
- ``app/services/publishing.py`` / analytics sync
- One-off scripts and n8n webhooks that need direct Facebook API access

Facebook uses two kinds of access tokens:

- **User tokens** identify a person and are used to discover Pages.
- **Page tokens** identify a Facebook Page and are required to post as that
  Page. A long-lived Page token is obtained by exchanging a short-lived user
  token for a long-lived user token, then requesting ``/me/accounts`` with the
  long-lived user token.

API reference: https://developers.facebook.com/docs/graph-api
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

from app.services.meta_graph import (
    FACEBOOK_GRAPH_BASE,
    FACEBOOK_GRAPH_VERSION,
)

# Backward-compatible alias used throughout the codebase/tests.
DEFAULT_API_VERSION = FACEBOOK_GRAPH_VERSION
DEFAULT_TIMEOUT = 60.0

logger = logging.getLogger(__name__)

# Facebook object ids are numeric strings, sometimes with a prefix like
# ``page_id_post_id``. Conversation/thread ids may also carry a ``t_``
# prefix (returned by /{page}/conversations for certain thread types).
# We validate to prevent SSRF via crafted identifiers.
_FB_ID_RE = re.compile(r"^(?:t_)?[0-9]{1,64}(_[0-9]{1,64})?$")


def _validate_id(value: str, label: str = "id") -> str:
    """Validate a Facebook object id to prevent SSRF via crafted identifiers."""
    value = value.strip()
    if not value:
        raise ValueError(f"Facebook {label} is empty")
    if not _FB_ID_RE.match(value):
        raise ValueError(f"Invalid Facebook {label} format: {value[:80]}")
    return value


def _sanitize_log_text(text: str, max_len: int = 400) -> str:
    """Sanitize API response text for safe logging -- strips newlines/control chars."""
    cleaned = text.replace("\n", "\\n").replace("\r", "\\r")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", cleaned)
    return cleaned[:max_len]


def _mask_sensitive(text: str, max_len: int = 400) -> str:
    """Like _sanitize_log_text but also masks phone numbers and token echoes."""
    cleaned = _sanitize_log_text(text, max_len)
    # E.164 / long digit runs (phone numbers, phone_number_id, waba_id)
    cleaned = re.sub(r"\+?\d[\d\s().-]{6,}\d", lambda m: m.group(0)[:3] + "***", cleaned)
    # access_token / token=… key-value echoes in upstream error bodies
    cleaned = re.sub(
        r"(?i)(access_token|token|secret|password)([\"'=:\s]+)[^&\"'\s,}]+",
        r"\1\2***",
        cleaned,
    )
    return cleaned


class FacebookAPIError(Exception):
    """Raised when a Facebook Graph API call fails with a non-success status.

    Facebook 5xx responses are surfaced as 502/503 gateway errors so the
    FastAPI layer can propagate them as ``HTTPException`` without leaking
    raw upstream status codes.
    """

    def __init__(
        self,
        status_code: int,
        response_text: str,
        url: str,
        message: str | None = None,
    ):
        self.status_code = status_code
        self.response_text = response_text
        self.url = url
        if message is None:
            message = f"Facebook API error {status_code} for {url}: {response_text[:400]}"
        super().__init__(message)

    @classmethod
    def from_response(cls, resp: httpx.Response, url: str) -> FacebookAPIError:
        """Build an error from a Graph API error payload if present."""
        try:
            body = resp.json() or {}
        except ValueError:
            body = {}
        error_obj = body.get("error") if isinstance(body, dict) else None
        if isinstance(error_obj, dict):
            fb_message = error_obj.get("message") or resp.text
            fb_type = error_obj.get("type")
            fb_code = error_obj.get("code")
            prefix = f"Facebook API error {resp.status_code}"
            if fb_type:
                prefix += f" ({fb_type})"
            if fb_code:
                prefix += f" [code {fb_code}]"
            return cls(resp.status_code, resp.text, url, message=f"{prefix}: {fb_message[:400]}")
        return cls(resp.status_code, resp.text, url)


class FacebookAPIClient:
    """Async Facebook Graph API client for a single Page access token.

    The client does not store decrypted tokens beyond the lifetime of the
    instance. Callers are responsible for encrypting tokens at rest.
    """

    def __init__(
        self,
        access_token: str,
        page_id: str,
        api_version: str = DEFAULT_API_VERSION,
    ):
        if not access_token:
            raise ValueError("Facebook access token is required")
        self.access_token = access_token
        self.page_id = _validate_id(page_id, "page_id")
        self.api_version = api_version.lstrip("/")
        self._base_url = f"{FACEBOOK_GRAPH_BASE}/{self.api_version}"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _params(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return query params with the access token attached."""
        params: dict[str, Any] = {"access_token": self.access_token}
        if extra:
            params.update(extra)
        return params

    def _map_status_code(self, status_code: int) -> int:
        """Normalize upstream 5xx status codes to 502/503 for the FastAPI layer."""
        if status_code >= 500:
            return 503 if status_code in (503, 504) else 502
        return status_code

    def _raise_for_status(self, resp: httpx.Response, url: str) -> None:
        """Raise ``FacebookAPIError`` for any non-2xx response."""
        if resp.status_code < 400:
            return
        status_code = self._map_status_code(resp.status_code)
        text = _sanitize_log_text(resp.text)
        safe_url = _sanitize_log_text(url)
        logger.error("Facebook API error %s for %s: %s", status_code, safe_url, text)
        err = FacebookAPIError.from_response(resp, url)
        err.status_code = status_code
        raise err

    def _url(self, path: str) -> str:
        """Build a fully-qualified Graph API URL for a path."""
        path = path.lstrip("/")
        return f"{self._base_url}/{path}"

    # ------------------------------------------------------------------
    # Token & account discovery
    # ------------------------------------------------------------------

    async def validate_token(self) -> dict:
        """Validate the access token via ``/me`` and return the profile payload.

        Raises ``FacebookAPIError`` on invalid, expired, or upstream error.
        """
        url = self._url("me")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(
                url,
                params=self._params({"fields": "id,name"}),
            )
            self._raise_for_status(resp, url)
            return resp.json()

    async def get_pages(self) -> list[dict]:
        """Discover Facebook Pages the authenticated user can administer.

        Calls ``GET /me/accounts`` and returns the list of page dicts, each
        containing ``id``, ``name``, ``access_token``, and other fields.
        """
        url = self._url("me/accounts")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(
                url,
                params=self._params({"fields": "id,name,access_token,category,tasks"}),
            )
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            return data.get("data") or []

    async def exchange_long_lived_token(self, client_id: str, client_secret: str) -> str:
        """Exchange a short-lived user token for a long-lived user token.

        Returns the long-lived access token string. The caller should then
        pass it to ``get_long_lived_page_tokens`` to obtain Page tokens.
        """
        url = self._url("oauth/access_token")
        params = {
            "grant_type": "fb_exchange_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "fb_exchange_token": self.access_token,
        }
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url, params=params)
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            token = data.get("access_token")
            if not token:
                raise ValueError("Facebook did not return a long-lived access token")
            return str(token)

    async def get_long_lived_page_tokens(self, long_lived_user_token: str) -> list[dict]:
        """Discover Pages with long-lived Page tokens using a long-lived user token.

        Calls ``GET /{user-id}/accounts`` with the long-lived user token and
        returns the list of page dicts, each containing a long-lived
        ``access_token``.
        """
        # Resolve the user id from /me using the long-lived token.
        me_url = self._url("me")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            me_resp = await client.get(
                me_url,
                params={"access_token": long_lived_user_token, "fields": "id,name"},
            )
            self._raise_for_status(me_resp, me_url)
            user_id = (me_resp.json() or {}).get("id")
            if not user_id:
                raise ValueError("Could not resolve Facebook user id from /me")

            url = self._url(f"{user_id}/accounts")
            resp = await client.get(
                url,
                params={
                    "access_token": long_lived_user_token,
                    "fields": "id,name,access_token,category,perms",
                },
            )
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            return data.get("data") or []

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    async def create_post(self, message: str, link: str | None = None) -> dict:
        """Publish a text or link post to the Page feed.

        ``POST /{page_id}/feed`` with ``message`` and optional ``link``.
        Returns the Graph API response containing the new post ``id``.
        """
        if not message and not link:
            raise ValueError("Either message or link is required for a Facebook post")

        url = self._url(f"{self.page_id}/feed")
        payload: dict[str, Any] = {"message": message}
        if link:
            payload["link"] = link

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, params=self._params(), data=payload)
            self._raise_for_status(resp, url)
            return resp.json()

    async def create_photo_post(self, image_url: str, caption: str = "") -> dict:
        """Publish a photo post to the Page.

        ``POST /{page_id}/photos`` with ``url`` (public image URL) and
        ``caption``. Returns the Graph API response containing the new post
        ``id`` and ``post_id``.
        """
        if not image_url:
            raise ValueError("image_url is required for a Facebook photo post")

        url = self._url(f"{self.page_id}/photos")
        payload: dict[str, Any] = {"url": image_url}
        if caption:
            payload["caption"] = caption

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, params=self._params(), data=payload)
            self._raise_for_status(resp, url)
            return resp.json()

    async def _reels_start(self, client: httpx.AsyncClient) -> tuple[str, str]:
        """Run the video_reels ``start`` phase; return (video_id, upload_url)."""
        start = self._url(f"{self.page_id}/video_reels")
        resp = await client.post(start, params=self._params(), data={"upload_phase": "start"})
        self._raise_for_status(resp, start)
        started = resp.json()
        video_id = str(started.get("video_id") or "")
        upload_url = started.get("upload_url") or ""
        if not video_id or not upload_url:
            raise RuntimeError(f"video_reels start phase returned no video_id/upload_url: {started}")
        return video_id, upload_url

    async def _reels_transfer_url(self, client: httpx.AsyncClient, upload_url: str, video_url: str) -> None:
        """Transfer phase via ``file_url`` — Meta's servers fetch the video."""
        resp = await client.post(
            upload_url,
            headers={"Authorization": f"OAuth {self.access_token}", "file_url": video_url},
        )
        self._raise_for_status(resp, upload_url)

    async def _reels_transfer_bytes(self, client: httpx.AsyncClient, upload_url: str, local_path: str) -> None:
        """Transfer phase via raw bytes — resumable-upload ``offset`` POST.

        Meta's video-ads/reels upload protocol is non-chunking (one POST at
        ``offset=0`` with the full body), so the file streams as the request
        body in bounded pieces — a multi-GB fallback must not land on the
        worker's heap (social-worker-publishing shares ~1.2 GiB across
        three processes). ``file_size`` comes from the file itself.
        """

        def _iter_file() -> Any:
            with open(local_path, "rb") as f:
                while piece := f.read(4 * 1024 * 1024):
                    yield piece

        resp = await client.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {self.access_token}",
                "offset": "0",
                "file_size": str(os.path.getsize(local_path)),
                "Content-Type": "application/octet-stream",
            },
            content=_iter_file(),
        )
        self._raise_for_status(resp, upload_url)

    async def create_video_post(self, video_url: str, description: str = "", *, local_path: str | None = None) -> dict:
        """Publish a video post to the Page.

        ``POST /{page_id}/videos`` with ``file_url`` (public video URL) and
        ``description``. When the file_url fetch fails (e.g. robots.txt block
        on the media endpoint) and ``local_path`` is given, retries once with
        the video bytes uploaded as ``source`` multipart. Returns the Graph
        API response containing the new video ``id``.
        """
        if not video_url:
            raise ValueError("video_url is required for a Facebook video post")

        url = self._url(f"{self.page_id}/videos")
        payload: dict[str, Any] = {"file_url": video_url}
        if description:
            payload["description"] = description

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, params=self._params(), data=payload)
            if resp.status_code < 400:
                return resp.json()
            if not local_path or not os.path.exists(local_path):
                self._raise_for_status(resp, url)
            logger.warning(
                "Facebook /videos file_url fetch failed (%s) — retrying with bytes upload",
                _sanitize_log_text(resp.text)[:120],
            )
            payload = {"description": description} if description else {}
            assert local_path is not None
            with open(local_path, "rb") as f:
                resp = await client.post(
                    url,
                    params=self._params(),
                    data=payload,
                    files={"source": (os.path.basename(local_path or "video.mp4"), f, "application/octet-stream")},
                )
            self._raise_for_status(resp, url)
            return resp.json()

    async def create_reel_post(self, video_url: str, description: str = "", *, local_path: str | None = None) -> dict:
        """Publish a Reel to the Page via the video_reels 3-phase upload.

        ``POST /{page_id}/video_reels?upload_phase=start`` -> {video_id, upload_url};
        ``POST upload_url`` with ``file_url`` so Meta's servers fetch the video
        from our public media URL (no binary upload needed);
        ``POST /{page_id}/video_reels?upload_phase=finish`` with
        ``video_state=PUBLISHED``. Returns the final Graph response.

        When the file_url fetch fails (e.g. robots.txt blocking the media
        endpoint — observed 2026-11-16 as "403 Restricted by robots.txt") and
        ``local_path`` is given, retries once with a fresh start phase and a
        direct bytes upload. ``file_url`` stays primary so the common path
        never loads the video into memory.
        """
        if not video_url:
            raise ValueError("video_url is required for a Facebook reel")

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            video_id, upload_url = await self._reels_start(client)
            try:
                await self._reels_transfer_url(client, upload_url, video_url)
            except FacebookAPIError:
                if not local_path or not os.path.exists(local_path):
                    raise
                logger.warning(
                    "Facebook reel file_url fetch failed — retrying with bytes upload from %s",
                    local_path,
                )
                video_id, upload_url = await self._reels_start(client)
                await self._reels_transfer_bytes(client, upload_url, local_path)

            finish = self._url(f"{self.page_id}/video_reels")
            payload: dict[str, Any] = {
                "upload_phase": "finish",
                "video_id": video_id,
                "video_state": "PUBLISHED",
            }
            if description:
                payload["description"] = description
            resp = await client.post(finish, params=self._params(), data=payload)
            self._raise_for_status(resp, finish)
            return {**resp.json(), "id": video_id}

    async def create_multi_photo_post(
        self,
        image_urls: list[str],
        message: str = "",
        link: str | None = None,
    ) -> dict:
        """Publish a multi-photo (album) post to the Page feed.

        First uploads each photo as unpublished, then creates a feed post
        with the images attached via ``attached_media``. Returns the Graph
        API response containing the new post ``id``.
        """
        if not image_urls:
            raise ValueError("At least one image_url is required for a multi-photo post")

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            photo_ids: list[str] = []
            for image_url in image_urls[:10]:
                photo_url = self._url(f"{self.page_id}/photos")
                upload_payload = {"published": "false", "url": image_url}
                upload_resp = await client.post(photo_url, params=self._params(), data=upload_payload)
                self._raise_for_status(upload_resp, photo_url)
                photo_id = (upload_resp.json() or {}).get("id")
                if photo_id:
                    photo_ids.append(photo_id)

            if not photo_ids:
                raise FacebookAPIError(
                    status_code=400,
                    response_text="No Facebook photo uploads succeeded",
                    url=self._url(f"{self.page_id}/photos"),
                )

            import json as _json

            attached = [{"media_fbid": pid} for pid in photo_ids]
            feed_url = self._url(f"{self.page_id}/feed")
            payload: dict[str, Any] = {"message": message, "attached_media": _json.dumps(attached)}
            if link:
                payload["link"] = link

            resp = await client.post(feed_url, params=self._params(), data=payload)
            self._raise_for_status(resp, feed_url)
            return resp.json()

    # ------------------------------------------------------------------
    # Insights / analytics
    # ------------------------------------------------------------------

    async def get_page_insights(
        self,
        metric: str = "page_views_total",
        period: str = "day",
        since: str | None = None,
        until: str | None = None,
    ) -> dict:
        """Fetch Page-level insights for a given metric.

        ``GET /{page_id}/insights`` with ``metric``, ``period``, and optional
        ``since``/``until`` date boundaries (YYYY-MM-DD or unix timestamps).
        Returns the raw Graph API insights payload.
        """
        if not metric:
            raise ValueError("metric is required for Facebook page insights")

        url = self._url(f"{self.page_id}/insights")
        params: dict[str, Any] = {"metric": metric, "period": period}
        if since is not None:
            params["since"] = since
        if until is not None:
            params["until"] = until

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url, params=self._params(params))
            self._raise_for_status(resp, url)
            return resp.json()

    async def get_post_insights(self, post_id: str) -> dict:
        """Fetch insights for a single post.

        ``GET /{post_id}/insights`` returning post-level metrics such as
        ``post_impressions`` and ``post_engaged_users``.
        """
        post_id = _validate_id(post_id, "post_id")
        url = self._url(f"{post_id}/insights")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(
                url,
                params=self._params({"metric": "post_impressions,post_engaged_users"}),
            )
            self._raise_for_status(resp, url)
            return resp.json()

    # ------------------------------------------------------------------
    # Post comments — inbound engagement surface (comment-autoreply lane)
    # ------------------------------------------------------------------

    async def list_page_posts(self, limit: int = 10) -> list[dict]:
        """Recent posts on the Page feed.

        ``GET /{page_id}/posts`` with id/message/created_time/permalink_url.
        Requires ``pages_read_engagement``.
        """
        url = self._url(f"{self.page_id}/posts")
        params = self._params(
            {
                "fields": "id,message,created_time,permalink_url",
                "limit": str(min(max(limit, 1), 100)),
            }
        )
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url, params=params)
            self._raise_for_status(resp, url)
            return (resp.json() or {}).get("data") or []

    async def list_post_comments(self, post_id: str, limit: int = 50) -> list[dict]:
        """Comments on one Page post.

        ``GET /{post_id}/comments`` with id/from/message/created_time/parent.
        Requires ``pages_read_engagement``. Returns flat list — callers skip
        entries carrying ``parent`` when only top-level comments matter.
        """
        post_id = _validate_id(post_id, "post_id")
        url = self._url(f"{post_id}/comments")
        params = self._params(
            {
                "fields": "id,from,message,created_time,parent",
                "limit": str(min(max(limit, 1), 100)),
            }
        )
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url, params=params)
            self._raise_for_status(resp, url)
            return (resp.json() or {}).get("data") or []

    async def reply_to_comment(self, comment_id: str, message: str) -> dict:
        """Reply to a comment as the Page.

        ``POST /{comment_id}/comments`` with ``message``. Requires
        ``pages_manage_engagement`` (or legacy ``pages_manage_posts``).
        Returns the Graph API response with the new comment ``id``.
        """
        comment_id = _validate_id(comment_id, "comment_id")
        if not message or not message.strip():
            raise ValueError("message is required")
        url = self._url(f"{comment_id}/comments")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, params=self._params(), data={"message": message[:2000]})
            self._raise_for_status(resp, url)
            return resp.json()

    # ------------------------------------------------------------------
    # Community management — comments on the page's own posts
    # ------------------------------------------------------------------

    async def list_published_posts(self, limit: int = 10) -> list[dict]:
        """Fetch the page's most recent published posts.

        ``GET /{page_id}/published_posts`` returning ``id``, ``message`` and
        ``created_time`` per post. Requires ``pages_read_engagement``.
        """
        url = self._url(f"{self.page_id}/published_posts")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(
                url,
                params=self._params({"fields": "id,message,created_time", "limit": str(limit)}),
            )
            self._raise_for_status(resp, url)
            return (resp.json() or {}).get("data") or []

    async def list_comments(self, post_id: str, limit: int = 50) -> list[dict]:
        """List top-level comments on a page post.

        ``GET /{post_id}/comments?filter=toplevel`` returning ``id``,
        ``message``, ``from`` and ``created_time``. Nested replies (including
        the page's own) are excluded by the toplevel filter. Requires
        ``pages_read_engagement``.
        """
        post_id = _validate_id(post_id, "post_id")
        url = self._url(f"{post_id}/comments")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(
                url,
                params=self._params({"fields": "id,message,from,created_time", "filter": "toplevel", "limit": str(limit)}),
            )
            self._raise_for_status(resp, url)
            return (resp.json() or {}).get("data") or []

    async def hide_comment(self, comment_id: str, hide: bool = True) -> dict:
        """Hide or unhide a comment on the page's own post.

        ``POST /{comment_id}`` with ``is_hidden``. Requires
        ``pages_manage_engagement``.
        """
        comment_id = _validate_id(comment_id, "comment_id")
        url = self._url(comment_id)
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, data=self._params({"is_hidden": "true" if hide else "false"}))
            self._raise_for_status(resp, url)
            return resp.json()

    # ------------------------------------------------------------------
    # Page profile / metadata management
    # ------------------------------------------------------------------

    async def get_page_info(self) -> dict:
        """Fetch the current Page profile metadata.

        ``GET /{page_id}`` with the standard set of editable fields.
        Returns the Graph API response dict.
        """
        url = self._url(self.page_id)
        fields = "name,about,description,website,phone,category,emails,single_line_address,location,picture.type(large),cover,fan_count,link"
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url, params=self._params({"fields": fields}))
            self._raise_for_status(resp, url)
            return resp.json()

    async def update_page_info(
        self,
        about: str | None = None,
        description: str | None = None,
        website: str | None = None,
        phone: str | None = None,
    ) -> bool:
        """Update editable Page profile fields.

        ``POST /{page_id}`` with any of ``about`` (≤100 chars),
        ``description``, ``website``, ``phone``. Only non-None fields are
        sent. Returns ``True`` on success.
        """
        payload: dict[str, Any] = {}
        if about is not None:
            if len(about) > 100:
                raise ValueError("Facebook 'about' field is limited to 100 characters")
            payload["about"] = about
        if description is not None:
            payload["description"] = description
        if website is not None:
            payload["website"] = website
        if phone is not None:
            payload["phone"] = phone
        if not payload:
            raise ValueError("At least one field must be provided to update")

        url = self._url(self.page_id)
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, params=self._params(), data=payload)
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            return bool(data.get("success", True))

    async def upload_profile_picture(self, image_bytes: bytes) -> bool:
        """Upload a new profile picture for the Page.

        ``POST /{page_id}/picture`` with the image file as multipart form
        data and ``published=false``. Returns ``True`` on success.
        """
        url = self._url(f"{self.page_id}/picture")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            files = {"source": ("image.png", image_bytes, "image/png")}
            data = {"published": "false"}
            resp = await client.post(url, params=self._params(), files=files, data=data)
            self._raise_for_status(resp, url)
            result = resp.json() or {}
            return bool(result.get("success", True))

    async def upload_cover_photo(self, image_bytes: bytes) -> str:
        """Upload a cover photo and set it as the Page cover.

        Two-step: upload as an unpublished photo via ``POST /{page_id}/photos``,
        then set it as cover via ``POST /{page_id}`` with ``cover={photo_id}``.
        Returns the photo ID.
        """
        # Step 1: upload unpublished photo
        photo_url = self._url(f"{self.page_id}/photos")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            files = {"source": ("cover.png", image_bytes, "image/png")}
            data = {"published": "false"}
            resp = await client.post(photo_url, params=self._params(), files=files, data=data)
            self._raise_for_status(resp, photo_url)
            photo_id = (resp.json() or {}).get("id")
            if not photo_id:
                raise FacebookAPIError(
                    status_code=400,
                    response_text="Facebook did not return a photo ID for cover upload",
                    url=photo_url,
                )

        # Step 2: set as cover
        page_url = self._url(self.page_id)
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(page_url, params=self._params(), data={"cover": photo_id})
            self._raise_for_status(resp, page_url)
            return str(photo_id)

    async def get_assigned_users(self, business_id: str) -> list[dict]:
        """List users assigned to the Page with their tasks.

        ``GET /{page_id}/assigned_users?business={business_id}``.
        Returns the list of user dicts with ``id``, ``name``, ``tasks``.
        """
        business_id = _validate_id(business_id, "business_id")
        url = self._url(f"{self.page_id}/assigned_users")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url, params=self._params({"business": business_id}))
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            return data.get("data") or []

    async def assign_page_tasks(
        self,
        business_user_id: str,
        tasks: list[str],
        business_id: str,
    ) -> bool:
        """Assign Page tasks (roles) to a business user.

        ``POST /{page_id}/assigned_users`` with ``user``, ``tasks``, and
        ``business``. The ``business_user_id`` must be business-scoped
        (from ``get_assigned_users``). Returns ``True`` on success.
        """
        business_user_id = _validate_id(business_user_id, "business_user_id")
        business_id = _validate_id(business_id, "business_id")
        if not tasks:
            raise ValueError("At least one task must be provided")

        url = self._url(f"{self.page_id}/assigned_users")
        payload: dict[str, Any] = {
            "user": business_user_id,
            "tasks": tasks,
            "business": business_id,
        }
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, params=self._params(), data=payload)
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            return bool(data.get("success", True))

    async def get_page_tasks(self) -> list[str]:
        """Get the tasks (roles) the current token's user can perform on the Page.

        ``GET /me/accounts`` with ``fields=tasks`` and filter for this Page ID.
        Returns the list of task strings.
        """
        url = self._url("me/accounts")
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(
                url,
                params=self._params({"fields": "id,name,tasks"}),
            )
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            for page in data.get("data") or []:
                if page.get("id") == self.page_id:
                    return page.get("tasks") or []
            return []

    # ------------------------------------------------------------------
    # Deletion
    # ------------------------------------------------------------------

    async def delete_post(self, post_id: str) -> bool:
        """Delete a post by id. Returns ``True`` on success.

        ``DELETE /{post_id}`` with the Page access token.
        """
        post_id = _validate_id(post_id, "post_id")
        url = self._url(post_id)
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.delete(url, params=self._params())
            self._raise_for_status(resp, url)
            data = resp.json() or {}
            return bool(data.get("success", True))
