"""Canonical company email identity — single source for the branded
sign-off every customer-facing email must carry.

Owner directive (2026-12): all communications use company-branded
templates signed ``— cloudless.gr team``. Renderers call
:func:`ensure_signature` on the body before HTML conversion so the
signature survives template edits, AI drafts, and hand-written copy.
"""

from __future__ import annotations

import re

#: Canonical sign-off line — appended to (or normalized onto) every
#: customer-facing email body before HTML rendering.
SIGNATURE_TEXT = "— cloudless.gr team"

#: Canonical sender display name for customer-facing mail (campaigns,
#: funnel, proposals, nurture). The mailbox stays the domain-locked
#: owner account; this is only the visible "From:" label.
SENDER_NAME = "cloudless.gr team"

# A trailing sign-off is a final line starting with an em/en dash or
# hyphen followed by a name/org fragment, e.g. "— Themistoklis, Cloudless",
# "— Themis, Founder, Cloudless", "- The SocialAuto Team".
_SIG_TAIL_RE = re.compile(r"\n[ \t]*[—–-][ \t]+\S[^\n]{0,78}\Z")
_SIG_SOLO_RE = re.compile(r"\A[ \t]*[—–-][ \t]+\S[^\n]{0,78}\Z")


def ensure_signature(body: str | None) -> str:
    """Return *body* ending with the canonical ``— cloudless.gr team``
    sign-off.

    An existing trailing sign-off line (any "— Name, Org" variant) is
    replaced; a body with no sign-off gets one appended; an empty body
    yields just the signature. Mid-copy em-dash lines are untouched —
    only the final line is treated as a signature.
    """
    text = (body or "").rstrip()
    if not text:
        return SIGNATURE_TEXT
    m = _SIG_TAIL_RE.search(text)
    if m:
        return text[: m.start()].rstrip() + "\n\n" + SIGNATURE_TEXT
    if _SIG_SOLO_RE.match(text):
        return SIGNATURE_TEXT
    return text + "\n\n" + SIGNATURE_TEXT
