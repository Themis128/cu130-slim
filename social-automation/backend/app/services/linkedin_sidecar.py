"""HTTP client for the LinkedIn Browser Automation sidecar.

The sidecar is a Node.js + Playwright container (linkedin-browser-sidecar)
that exposes a REST API on port 9225 for LinkedIn profile management.

This client wraps the sidecar's HTTP endpoints so the SocialAuto backend
can update LinkedIn personal profiles and Company Pages without running
Playwright inside the Python process.
"""

from __future__ import annotations

import base64
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class LinkedInSidecarError(Exception):
    """Raised when the LinkedIn sidecar returns an error."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"LinkedIn sidecar error {status_code}: {detail}")


class _WakeTransport(httpx.AsyncHTTPTransport):
    """Wakes the idle-sleep-managed sidecar on connect failure, retries once.

    stack-ops stops linkedin-browser-sidecar when idle; the first call after
    a sleep hits a dead DNS/connect error ("[Errno -2] Name or service not
    known"). Only ConnectError/ConnectTimeout are retried — the connection
    fails before the request body is sent, so replaying the request is safe.
    Same pattern as engagement_ingest_li's wake+retry (PR #2828).
    """

    def __init__(self, container: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._container = container

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            import asyncio

            from app.services import stack_ops

            if not await stack_ops.wake(self._container):
                raise
            await asyncio.sleep(3)  # fresh container needs a moment to bind
            return await super().handle_async_request(request)


class LinkedInSidecarClient:
    """HTTP client for the linkedin-browser-sidecar service."""

    def __init__(self, base_url: str | None = None, timeout: float = 120.0) -> None:
        self.base_url = base_url or os.environ.get("LINKEDIN_BROWSER_SIDECAR_URL") or "http://linkedin-browser-sidecar:9225"
        self._timeout = timeout

    @property
    def _client(self) -> httpx.AsyncClient:
        from app.core.config import get_settings

        if not get_settings().LINKEDIN_SIDECAR_ENABLED:
            raise LinkedInSidecarError(503, "LinkedIn sidecar disabled — API-only mode (LINKEDIN_SIDECAR_ENABLED=0)")
        container = httpx.URL(self.base_url).host or "linkedin-browser-sidecar"
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self._timeout,
            transport=_WakeTransport(container=container),
        )

    async def health(self) -> dict[str, Any]:
        async with self._client as c:
            r = await c.get("/health")
            r.raise_for_status()
            return r.json()

    async def set_session(self, storage_state: dict) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post("/session", json={"storage_state": storage_state})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def check_session(self) -> dict[str, Any]:
        async with self._client as c:
            r = await c.get("/session")
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def clear_rate_limit(self) -> dict[str, Any]:
        """Clear the persisted rate-limit circuit breaker.

        Ops/healer use only — clearing while LinkedIn still throttles just
        burns a fresh trip on the next navigation. The session healer calls
        this only for expired or dead-session circuits.
        """
        async with self._client as c:
            r = await c.post("/session/clear-rate-limit")
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def export_cookies(self, domain: str = "linkedin.com") -> dict[str, str]:
        """Export all cookies from the browser context (including httpOnly).

        Returns a dict of cookie name → value. Use ``domain`` to filter.
        """
        async with self._client as c:
            r = await c.get("/debug/all-cookies", params={"domain": domain})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            data = r.json()
            return data.get("cookies", {})

    async def refresh_session(self) -> dict[str, Any]:
        """Navigate to the feed and re-save the session.

        Call this periodically (every 12-24h) to keep the LinkedIn browser
        session alive. The sidecar navigates to ``/feed``, checks if logged in,
        and saves the updated storage state to ``/data/li-session.json``.
        """
        async with self._client as c:
            r = await c.get("/session")
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            result = r.json()
            if not result.get("logged_in"):
                raise LinkedInSidecarError(401, "LinkedIn session is not logged in — re-capture required")
            # Session is alive — export fresh cookies for persistence.
            cookies = await self.export_cookies()
            result["cookies"] = cookies
            return result

    async def login(self, username: str, password: str, verification_code: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"username": username, "password": password}
        if verification_code:
            payload["verification_code"] = verification_code
        async with self._client as c:
            r = await c.post("/login", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    # ── Personal profile ──────────────────────────────────────────────────

    async def get_profile(self) -> dict[str, Any]:
        async with self._client as c:
            r = await c.get("/profile")
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def get_profile_activity(self) -> dict[str, Any]:
        """Scrape the logged-in member's recent-activity page.

        Member post stats have no LinkedIn API equivalent (the ugcPosts
        authors finder requires the restricted r_member_social scope), so
        the browser sidecar is the only discovery path for personal
        accounts. Returns {profile_url, followers, posts: [{urn, text,
        reactions, comments, impressions, posted}]}.
        """
        async with self._client as c:
            r = await c.get("/profile/activity")
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_headline(self, headline: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post("/profile/headline", json={"headline": headline})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_about(self, about: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post("/profile/about", json={"about": about})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def upload_cover(self, image_bytes: bytes, filename: str = "cover.jpg") -> dict[str, Any]:
        b64 = base64.b64encode(image_bytes).decode()
        async with self._client as c:
            r = await c.post("/profile/cover", json={"image_base64": b64, "filename": filename})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def upload_picture(self, image_bytes: bytes, filename: str = "profile.jpg") -> dict[str, Any]:
        b64 = base64.b64encode(image_bytes).decode()
        async with self._client as c:
            r = await c.post("/profile/picture", json={"image_base64": b64, "filename": filename})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_website(self, website: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post("/profile/website", json={"website": website})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_location(self, location: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post("/profile/location", json={"location": location})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def add_experience(
        self,
        title: str,
        company: str,
        start_date: str | None = None,
        end_date: str | None = None,
        description: str | None = None,
        current: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"title": title, "company": company}
        if start_date:
            payload["start_date"] = start_date
        if end_date:
            payload["end_date"] = end_date
        if description:
            payload["description"] = description
        if current:
            payload["current"] = True
        async with self._client as c:
            r = await c.post("/profile/experience", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def add_education(
        self,
        school: str,
        degree: str | None = None,
        field_of_study: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"school": school}
        if degree:
            payload["degree"] = degree
        if field_of_study:
            payload["field_of_study"] = field_of_study
        if start_date:
            payload["start_date"] = start_date
        if end_date:
            payload["end_date"] = end_date
        if description:
            payload["description"] = description
        async with self._client as c:
            r = await c.post("/profile/education", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def add_skill(self, skill: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post("/profile/skills", json={"skill": skill})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    # ── Company page ──────────────────────────────────────────────────────

    async def get_company(self, vanity: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.get(f"/company/{vanity}")
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_company_about(self, vanity: str, about: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/about", json={"about": about})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_company_website(self, vanity: str, website: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/website", json={"website": website})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def update_company_specialties(self, vanity: str, specialties: list[str]) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/specialties", json={"specialties": specialties})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def upload_company_logo(self, vanity: str, image_bytes: bytes, filename: str = "logo.jpg") -> dict[str, Any]:
        b64 = base64.b64encode(image_bytes).decode()
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/logo", json={"image_base64": b64, "filename": filename})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def upload_company_cover(self, vanity: str, image_bytes: bytes, filename: str = "cover.jpg") -> dict[str, Any]:
        b64 = base64.b64encode(image_bytes).decode()
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/cover", json={"image_base64": b64, "filename": filename})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    # ── Posting — personal feed ───────────────────────────────────────────

    async def post_text(self, message: str, visibility: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"message": message}
        if visibility:
            payload["visibility"] = visibility
        async with self._client as c:
            r = await c.post("/post/text", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def post_image(self, images: list[dict[str, str]], message: str | None = None, visibility: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"images": images}
        if message:
            payload["message"] = message
        if visibility:
            payload["visibility"] = visibility
        async with self._client as c:
            r = await c.post("/post/image", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def post_link(self, url: str, message: str | None = None, visibility: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"url": url}
        if message:
            payload["message"] = message
        if visibility:
            payload["visibility"] = visibility
        async with self._client as c:
            r = await c.post("/post/link", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    # ── Posting — company page ────────────────────────────────────────────

    async def company_post_text(self, vanity: str, message: str) -> dict[str, Any]:
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/post/text", json={"message": message})
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def company_post_image(self, vanity: str, images: list[dict[str, str]], message: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"images": images}
        if message:
            payload["message"] = message
        async with self._client as c:
            r = await c.post(f"/company/{vanity}/post/image", json=payload)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    # ── Messaging (DMs) ────────────────────────────────────────────────────

    async def get_conversations(self) -> dict[str, Any]:
        """List LinkedIn DM conversations."""
        async with self._client as c:
            r = await c.get("/messages", timeout=120.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def get_thread_messages(self, thread_id: str) -> dict[str, Any]:
        """Read messages in a LinkedIn DM thread."""
        async with self._client as c:
            r = await c.get(f"/messages/{thread_id}", timeout=120.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def send_message(self, thread_id: str, text: str) -> dict[str, Any]:
        """Send a message in a LinkedIn DM thread."""
        async with self._client as c:
            r = await c.post(f"/messages/{thread_id}/send", json={"text": text}, timeout=120.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def send_profile_message(
        self,
        text: str,
        *,
        profile_url: str | None = None,
        vanity: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """DM a member profile via the sidecar's internal messaging API.

        Creates a new 1:1 conversation when none exists (1st-degree only —
        non-connections get a message request at best). ``dry_run=True``
        resolves the recipient URN without sending.
        """
        payload = {
            "profile_url": profile_url,
            "vanity": vanity,
            "text": text,
            "dry_run": dry_run,
        }
        async with self._client as c:
            r = await c.post("/messages/profile/send", json=payload, timeout=120.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def navigate(self, url: str) -> dict[str, Any]:
        """Navigate the sidecar browser to ``url`` (debug lane)."""
        async with self._client as c:
            r = await c.post("/debug/navigate", json={"url": url}, timeout=90.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def page_text(self) -> dict[str, Any]:
        """Return ``{"url", "text"}`` for the current sidecar page (≤2000 chars)."""
        async with self._client as c:
            r = await c.get("/debug/page-text", timeout=60.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    async def send_connect(
        self,
        *,
        profile_url: str | None = None,
        vanity: str | None = None,
        note: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Send a connection invite with an optional <=300-char note."""
        payload = {
            "profile_url": profile_url,
            "vanity": vanity,
            "note": note,
            "dry_run": dry_run,
        }
        async with self._client as c:
            r = await c.post("/connect", json=payload, timeout=120.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()

    # ── Newsletter / long-form articles ────────────────────────────────────

    async def publish_newsletter_issue(
        self,
        *,
        title: str,
        html_body: str | None = None,
        text_body: str | None = None,
        cover_base64: str | None = None,
        cover_filename: str | None = None,
        newsletter_name: str | None = None,
        seo_title: str | None = None,
        seo_description: str | None = None,
        schedule_iso: str | None = None,
        post_description: str | None = None,
        media: list[dict[str, Any]] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Publish (or dry-run) a LinkedIn newsletter issue / article.

        LinkedIn exposes no API for newsletters, so this drives the article
        editor in the browser sidecar. The editor app boot-loops for 1-4 min
        before hydrating, hence the 420s request timeout.

        ``dry_run=True`` fills every field and stops before the final
        publish click — used to validate the flow end-to-end.
        """
        payload: dict[str, Any] = {"title": title, "dry_run": dry_run}
        for key, value in (
            ("html_body", html_body),
            ("text_body", text_body),
            ("cover_base64", cover_base64),
            ("cover_filename", cover_filename),
            ("newsletter_name", newsletter_name),
            ("seo_title", seo_title),
            ("seo_description", seo_description),
            ("schedule_iso", schedule_iso),
            ("post_description", post_description),
            ("media", media),
        ):
            if value is not None:
                payload[key] = value
        async with self._client as c:
            r = await c.post("/newsletter/publish", json=payload, timeout=900.0)
            if r.status_code >= 400:
                raise LinkedInSidecarError(r.status_code, r.text)
            return r.json()
