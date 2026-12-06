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
import zlib
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

OWNED_HOST_SUFFIX = "cloudless.gr"

# LLM copy occasionally emits the wrong TLD — the brand domain is
# cloudless.gr only (user directive). Rewrite before tagging so the
# corrected link still gets UTMs.
# Host-boundary lookahead: reject cloudless.com followed by a domain
# continuation (.evil.com), userinfo (@), or subdomain glue (-) so only a
# real cloudless.com host mention is rewritten — CodeQL
# py/incomplete-url-substring-sanitization.
_WRONG_DOMAIN_RE = re.compile(r"(?<![A-Za-z0-9])cloudless\.com(?![\w@-]|\.[\w-])", re.IGNORECASE)

# Schemeless owned domains ("cloudless.gr/pricing") are dead text on most
# platforms — not clickable, invisible to _URL_RE tagging, and missed by the
# CTA guard. Upgrade them to https:// so they become real tagged links.
# Lookbehind excludes scheme/authority chars, word chars, and '@' so emails
# (name@cloudless.gr) and already-schemed URLs stay untouched.
_SCHEMELESS_OWNED_RE = re.compile(
    r"(?<![:/@\w.=-])((?:[a-z0-9-]+\.)*cloudless\.gr)([/?#][^\s<>()\[\]\"']*)?",
    re.IGNORECASE,
)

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
    """Normalize owned-domain links for publish.

    Rewrites ``cloudless.com`` → ``cloudless.gr`` (wrong-TLD guard) and
    upgrades schemeless owned domains to ``https://`` so they are clickable,
    match ``_URL_RE`` for UTM tagging, and count for the CTA guard.
    """
    if not text:
        return text
    if "cloudless.com" in text.lower():
        text = _WRONG_DOMAIN_RE.sub("cloudless.gr", text)
    return _SCHEMELESS_OWNED_RE.sub(r"https://\1\2", text)


# Competitor-pattern adoption (Threads study, Dec 2025): HubSpot/Buffer-style
# accounts never repeat a fixed sales tail — the identical "Book your free
# 30-minute cloud audit" suffix on every post made the grid read as one ad.
# Keep the funnel destination fixed but rotate the sentence, deterministic on
# the post's content key so a republish of the same post keeps its line.
_CTA_LINES_AUDIT = (
    "Book your free 30-minute cloud audit",
    "Get a free 30-minute audit of your setup",
    "Want a second set of eyes? Free 30-minute audit",
    "Free 30-minute cloud checkup — pick a slot",
    "Talk it through in a free 30-minute audit",
)
_CTA_LINES_PRICING = (
    "See the plans + starter kits",
    "Plans and starter kits live here",
    "Check out the plans + starter kits",
)


def _cta_line(raw_url: str, content: str) -> str:
    pool = _CTA_LINES_PRICING if "social.cloudless.gr" in raw_url else _CTA_LINES_AUDIT
    return pool[zlib.crc32((content or "").encode()) % len(pool)]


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
    return f"{text.rstrip()}\n\n{_cta_line(raw, content)}: {url}"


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
