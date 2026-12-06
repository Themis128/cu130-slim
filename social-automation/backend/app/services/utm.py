"""UTM tagging for owned-domain links in published copy.

Convention (matches telegram_agent + lead-attribution on the site):

    utm_source   = publishing platform ("linkedin", "facebook", ...)
    utm_medium   = organic_social | channel_post | playbook-email ...
    utm_campaign = post source ("monetization-report", "visibility-era-day15")
                   or the fixed campaign name for agent-driven channels
    utm_content  = post.id / offer key — joins clicks back to a concrete post

Every site hit carries the tags through AttributionCapture -> the contact
form -> EspoCRM + web_analytics_events, closing the post -> lead loop.
Existing utm_* params are never overwritten (setdefault semantics).
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

OWNED_HOST_SUFFIX = "cloudless.gr"

# LLM copy occasionally emits the wrong TLD — the brand domain is
# cloudless.gr only (user directive). Rewrite before tagging so the
# corrected link still gets UTMs.
_WRONG_DOMAIN_RE = re.compile(r"(?<![A-Za-z0-9])cloudless\.com\b", re.IGNORECASE)

# Per-platform capture surface — mirrors monetization_executor's map:
# LinkedIN-family posts sell the audit, X/TikTok sell the Polar plans.
_CTA_URL_BY_PLATFORM = {
    "twitter": "https://social.cloudless.gr/pricing",
    "x": "https://social.cloudless.gr/pricing",
    "tiktok": "https://social.cloudless.gr/pricing",
}
_CTA_DEFAULT_URL = "https://cloudless.gr/en/consultation"
_OWNED_URL_RE = re.compile(r"https?://[^\s)\]>]*cloudless\.gr", re.IGNORECASE)


def fix_owned_domain_links(text: str) -> str:
    """Rewrite ``cloudless.com`` → ``cloudless.gr`` (wrong-TLD guard)."""
    if not text or "cloudless.com" not in text.lower():
        return text
    return _WRONG_DOMAIN_RE.sub("cloudless.gr", text)


def ensure_funnel_cta(text: str, *, platform: str, campaign: str, content: str) -> str:
    """Guarantee every published post carries a tagged capture link.

    Posts created outside ``schedule_report_actions`` (direct API posts,
    sidecar lanes, n8n) never pass ``_ensure_funnel_cta`` — 14/54 posts in
    the last 30d shipped with zero URLs, so no click could ever be
    attributed. When the assembled copy has no owned-domain URL, append
    the platform's funnel CTA already UTM-tagged with the post id.
    """
    if not text:
        return text
    if _OWNED_URL_RE.search(text):
        return text
    raw = _CTA_URL_BY_PLATFORM.get((platform or "").lower(), _CTA_DEFAULT_URL)
    url = tracked_url(raw, source=platform, medium="organic_social", campaign=campaign, content=content)
    line = "See the plans + starter kits" if "social.cloudless.gr" in raw else "Book your free 30-minute cloud audit"
    return f"{text.rstrip()}\n\n{line}: {url}"


# URLs end at whitespace/markup; keep trailing punctuation out of the match.
_URL_RE = re.compile(r"https?://[^\s<>'\"()\[\]]+")
_TRAILING_STRIP = ".,;:!?)]}"


def tracked_url(url: str, *, source: str, medium: str, campaign: str, content: str) -> str:
    """Tag an owned-domain URL with UTM attribution; pass through the rest."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.hostname or not parts.hostname.endswith(OWNED_HOST_SUFFIX):
        return url
    q = dict(parse_qsl(parts.query, keep_blank_values=True))
    q.setdefault("utm_source", source)
    q.setdefault("utm_medium", medium)
    q.setdefault("utm_campaign", campaign)
    q.setdefault("utm_content", content)
    return urlunsplit(parts._replace(query=urlencode(q)))


def tag_owned_links(text: str, *, platform: str, campaign: str, content: str) -> str:
    """Rewrite every cloudless.gr URL in ``text`` with platform-scoped UTMs.

    Non-owned URLs, mailto:, and bare domains are untouched. Idempotent —
    links already carrying utm_* (Telegram agent LTE links, author-set
    params) keep their values.
    """
    if not text or OWNED_HOST_SUFFIX not in text:
        return text

    def _tag(match: re.Match[str]) -> str:
        url = match.group(0)
        tail = ""
        while url and url[-1] in _TRAILING_STRIP:
            tail = url[-1] + tail
            url = url[:-1]
        return (
            tracked_url(
                url,
                source=platform,
                medium="organic_social",
                campaign=campaign,
                content=content,
            )
            + tail
        )

    return _URL_RE.sub(_tag, text)
