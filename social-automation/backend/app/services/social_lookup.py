"""Username → social profile URL candidate lookup (OSINT crumb).

Contract adopted from CynicalTyr/Curiosity-Docker (`POST /scan` →
``{username, hits[]}``) without the sidecar: profile URL templates are
deterministic, and only platforms with a reliable public existence signal
are probed. Everything else returns ``confidence="candidate"`` — consumer
decides. All URLs are fixed templates; the username charset is restricted
so no user input reaches a host or path segment.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MAX_USERNAME_LEN = 30
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TIMEOUT = 6.0
_UA = "SocialAuto-SocialLookup/1.0 (+https://cloudless.gr)"

# platform -> public profile URL template. ``{u}`` is the bare handle.
PROFILE_URLS: dict[str, str] = {
    "instagram": "https://www.instagram.com/{u}/",
    "x": "https://x.com/{u}",
    "twitter": "https://x.com/{u}",
    "threads": "https://www.threads.net/@{u}",
    "tiktok": "https://www.tiktok.com/@{u}",
    "youtube": "https://www.youtube.com/@{u}",
    "linkedin": "https://www.linkedin.com/in/{u}/",
    "facebook": "https://www.facebook.com/{u}",
    "github": "https://github.com/{u}",
    "gitlab": "https://gitlab.com/{u}",
    "bitbucket": "https://bitbucket.org/{u}/",
    "reddit": "https://www.reddit.com/user/{u}",
    "devto": "https://dev.to/{u}",
    "medium": "https://medium.com/@{u}",
    "twitch": "https://www.twitch.tv/{u}",
    "pinterest": "https://www.pinterest.com/{u}/",
    "snapchat": "https://www.snapchat.com/add/{u}",
    "mastodon": "https://mastodon.social/@{u}",
    "bluesky": "https://bsky.app/profile/{u}",
    "substack": "https://{u}.substack.com",
}

@dataclass(frozen=True)
class LookupHit:
    platform: str
    site: str
    url: str
    confidence: str  # "verified" | "candidate" | "not_found"


def normalize_username(raw: str) -> str | None:
    """Strip a leading @/URL and validate the handle charset."""
    u = (raw or "").strip()
    had_scheme = u.lower().startswith(("https://", "http://"))
    for prefix in ("https://", "http://"):
        if u.lower().startswith(prefix):
            u = u[len(prefix) :]
    u = u.split("?")[0].split("#")[0]
    parts = [p for p in u.split("/") if p]
    if len(parts) > 1:
        # Profile URLs put the handle last (…/in/alice, /@alice, /user/alice) —
        # but only when the first segment looks like a domain.
        if had_scheme or re.match(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$", parts[0]):
            u = parts[-1]
        else:
            u = "/".join(parts)  # fails USERNAME_RE below
    else:
        u = parts[0] if parts else ""
    u = u.lstrip("@")
    if not u or len(u) > MAX_USERNAME_LEN or not USERNAME_RE.match(u):
        return None
    return u


async def _verify_platform(
    client: httpx.AsyncClient, platform: str, u: str
) -> bool | None:
    """Return True/False/None for platforms with a public existence signal."""
    try:
        if platform == "github":
            r = await client.get(f"https://api.github.com/users/{u}")
            if r.status_code == 200:
                return True
            if r.status_code == 404:
                return False
            return None
        if platform == "gitlab":
            r = await client.get(
                "https://gitlab.com/api/v4/users", params={"username": u}
            )
            if r.status_code == 200:
                return bool(r.json())
            return None
        if platform == "devto":
            r = await client.get(
                "https://dev.to/api/users/by_username", params={"url": u}
            )
            if r.status_code == 200:
                return True
            if r.status_code == 404:
                return False
            return None
        if platform == "reddit":
            r = await client.get(
                f"https://www.reddit.com/user/{u}/about.json",
                headers={"User-Agent": _UA},
            )
            if r.status_code == 200:
                return True
            if r.status_code == 404:
                return False
            return None
        if platform == "twitch":
            r = await client.get(
                f"https://decapi.me/twitch/id/{u}", headers={"User-Agent": _UA}
            )
            if r.status_code == 200:
                return r.text.strip() not in ("", "User not found")
            return None
    except (httpx.HTTPError, ValueError):
        return None
    return None


_VERIFIABLE = {"github", "gitlab", "devto", "reddit", "twitch"}


async def lookup(
    username: str,
    platforms: list[str] | None = None,
    verify: bool = False,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Return candidate profile URLs (Curiosity-Docker /scan contract shape)."""
    u = normalize_username(username)
    if u is None:
        return {"username": username, "hits": [], "error": "invalid_username"}

    wanted = platforms or list(PROFILE_URLS)
    unknown = [p for p in wanted if p not in PROFILE_URLS]
    targets = [p for p in wanted if p in PROFILE_URLS]

    hits: list[LookupHit] = []
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=_TIMEOUT, headers={"User-Agent": _UA})
    assert client is not None
    try:
        verify_results: dict[str, bool | None] = {}
        if verify:
            verifiable = [p for p in targets if p in _VERIFIABLE]
            results = await asyncio.gather(
                *(_verify_platform(client, p, u) for p in verifiable)
            )
            verify_results = dict(zip(verifiable, results))

        for p in targets:
            url = PROFILE_URLS[p].format(u=u)
            if not verify or p not in _VERIFIABLE:
                conf = "candidate"
            else:
                v = verify_results.get(p)
                conf = "verified" if v is True else ("not_found" if v is False else "candidate")
            hits.append(LookupHit(platform=p, site=p, url=url, confidence=conf))
    finally:
        if owns_client:
            await client.aclose()

    return {
        "username": u,
        "mode": "fast",
        "hits": [h.__dict__ for h in hits],
        "not_found": [h.platform for h in hits if h.confidence == "not_found"],
        "unknown_platforms": unknown,
        "verified": verify,
    }
