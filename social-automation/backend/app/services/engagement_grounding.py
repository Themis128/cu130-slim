"""Groundedness + output-normalisation guards for auto-engagement drafts.

Two deterministic (no-LLM) checks stand between ``call_dmr_chat`` and the
platform actors:

- ``normalize_llm_comment`` unwraps the JSON/code-fence wrappers DMR
  models emit (``{"comment": "..."}``, ```json fences, ``Comment:`` labels)
  so raw wrappers are never stored or posted.
- ``groundedness_check`` rejects drafts that could not have come from the
  source post: canned hook phrases, invented pinned-post references,
  numbers/percentages/durations absent from the source, unsourced
  "in my experience / studies show" claims, and capitalised product or
  technical names the source never mentions.
"""

from __future__ import annotations

import json
import re

# Phrases the old ``build_3c_prompt`` literally suggested as a copyable
# example — the model pasted them verbatim into drafts. Any recurrence is
# a canned hook, never a genuine reply.
CANNED_PHRASES: tuple[str, ...] = (
    "5s teardown",
    "pinned post nails",
    "in your pinned post",
    "your pinned post nails",
    "great post",
    "great article",
    "love this post",
    "thanks for sharing",
)

# "nails this" is only canned when combined with a pinned-post reference.
_CANNED_NAILS = "nails this"

# JSON wrapper keys DMR models use for the comment body, in priority order.
_JSON_KEYS: tuple[str, ...] = ("comment", "text", "reply", "draft", "body", "message", "caption")

_LABEL_RE = re.compile(r"^(?:comment|reply|draft|response|text|caption)\s*:\s*", re.IGNORECASE)
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_NUM_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*")
_PINNED_RE = re.compile(r"\bpinned\b", re.IGNORECASE)

# First-person experience claims — allowed only when the source post itself
# carries first-person experience markers.
_EXPERIENCE_MARKERS: tuple[str, ...] = (
    "in my experience",
    "i've seen",
    "i have seen",
    "i've noticed",
    "i've found",
    "from what i've seen",
    "we've seen",
    "we've found",
    "having worked",
)
_SRC_EXPERIENCE = ("i've", "i have", "my experience", "our experience", "we've", "i've seen", "i have seen", "having worked")

# Unsourced-citation claims — allowed only when the source mentions a
# study/research artefact.
_CITATION_MARKERS: tuple[str, ...] = (
    "a recent study",
    "recent study",
    "studies show",
    "study shows",
    "studies suggest",
    "research shows",
    "research suggests",
    "research indicates",
    "according to research",
    "according to a study",
    "data shows",
    "the data shows",
    "data suggests",
)
_SRC_CITATION = ("study", "studies", "research", "paper", "whitepaper", "report")

# Generic English words allowed capitalised mid-sentence (after dashes,
# colons, brackets) without being flagged as invented entities.
_GENERIC_WORDS = frozenset(
    """
    a an the and or but so yet for nor if then else when while as at by in
    of on to from with without within into onto upon over under above below
    i me my mine we us our ours you your yours he him his she her hers it its
    they them their theirs this that these those there here what which who
    whom whose why how when where do does did done is are was were be been
    being am can could shall should will would may might must ought need
    have has had having not no yes just also now only even still already
    always never often sometimes usually rarely maybe perhaps probably
    actually basically honestly clearly obviously sure well oh hi hey
    thanks thank please sorry got get getting let lets let's make take
    give keep hold put see look watch read write think know feel try use
    find build ship launch grow scale win lose play work live love like
    want need hope wish ask tell say said call called meet met help helped
    show showed share shared post posted comment commented reply replied
    follow followed connect connected send sent receive received buy bought
    sell sold pay paid cost worth save spend earn run ran walk talk speak
    spoken listen heard come came go went gone one two three first second
    third next last new good great best better big small long short high
    low real true false right wrong easy hard fast slow early late open
    closed free paid full half double single simple complex smart cool hot
    cold warm nice fine bad poor rich happy sad glad afraid ready set stop
    start begin end finish done thing things something anything nothing
    everything someone anyone everyone nobody somebody anybody everybody
    way ways time times day days week weeks month months year years minute
    minutes hour hours second seconds today tomorrow yesterday morning
    afternoon evening night monday tuesday wednesday thursday friday
    saturday sunday january february march april june july august september
    october november december english
    """.split()
)


def normalize_llm_comment(raw: str | None) -> str | None:
    """Unwrap LLM output into a plain comment string.

    Handles code fences, JSON wrappers (``{"comment": ...}`` and friends),
    JSON string literals, leading ``Comment:`` labels, and surrounding
    quotes. Returns ``None`` when nothing usable remains or the text still
    looks like a raw wrapper — callers must never post ``None``.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    # Code fences: ```json ... ``` or bare ```
    if text.startswith("```"):
        text = _FENCE_RE.sub("", text).strip()

    # Leading label: "Comment: ...", "Reply: ..."
    text = _LABEL_RE.sub("", text).strip()

    # Unwrap JSON (possibly nested / repeated).
    for _ in range(3):
        candidate = text.strip()
        if not (candidate.startswith("{") or candidate.startswith("[")):
            break
        try:
            obj = json.loads(candidate)
        except (ValueError, TypeError):
            break
        if isinstance(obj, list):
            obj = next((v for v in obj if isinstance(v, str) and v.strip()), None)
            if obj is None:
                return None
            text = obj.strip()
            continue
        if isinstance(obj, dict):
            value = None
            for key in _JSON_KEYS:
                v = obj.get(key)
                if isinstance(v, str) and v.strip():
                    value = v
                    break
            if value is None:
                value = next((v for v in obj.values() if isinstance(v, str) and v.strip()), None)
            if value is None:
                # Nested wrapper like {"comment": {"text": "..."}} — re-encode
                # the container and let the next pass unwrap it.
                value = next((json.dumps(v) for v in obj.values() if isinstance(v, dict | list)), None)
            if value is None:
                return None
            text = value.strip()
            continue
        return None  # pragma: no cover — top-level JSON starting with { or [ is always dict/list

    # Surrounding quotes (only when they wrap the whole string).
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()

    text = " ".join(text.split())
    # Em/en dashes are the LLM-ism marker the style gate rejects — the
    # drafting model emits them constantly, so rewrite into plain
    # punctuation here instead of letting a gate kill an otherwise fine
    # draft (2026-11-29: first mid-model draft style-killed on "—").
    text = re.sub(r"\s*[—–]\s*", ", ", text)
    text = re.sub(r",\s*,+", ", ", text)
    text = re.sub(r",\s*([.!?])", r"\1", text)
    text = text.strip(" ,")
    if not text:
        return None
    # Still wrapper-shaped → unusable.
    if text.startswith(("{", "[", "```")):
        return None
    return text


def _norm_num(token: str) -> float:
    return float(token.replace(",", ""))


def _source_numbers(source_text: str) -> set[float]:
    return {_norm_num(m.group(0)) for m in _NUM_RE.finditer(source_text or "")}


def _unsourced_claim(low_draft: str, low_source: str) -> str:
    for marker in _EXPERIENCE_MARKERS:
        if marker in low_draft and not any(s in low_source for s in _SRC_EXPERIENCE):
            return f"unsourced experience claim: {marker!r}"
    for marker in _CITATION_MARKERS:
        if marker in low_draft and not any(s in low_source for s in _SRC_CITATION):
            return f"unsourced citation claim: {marker!r}"
    return ""


def _source_has_token(source_low: str, token_lower: str) -> bool:
    return re.search(r"(?<![A-Za-z])" + re.escape(token_lower) + r"(?![A-Za-z])", source_low) is not None


def _unknown_entities(draft: str, source_text: str) -> list[str]:
    """Capitalised mid-sentence tokens absent from the source post.

    Only tokens with at least one lowercase letter and length >= 3 count —
    all-caps acronyms (VAD, API, LLM) are too noisy to police
    deterministically, and sentence-initial words are position artefacts.
    """
    source_low = (source_text or "").lower()
    bad: list[str] = []
    for sentence in _SENT_SPLIT_RE.split(draft):
        tokens = _TOKEN_RE.findall(sentence)
        for tok in tokens[1:]:
            core = tok
            for suffix in ("'s", "’s", "'", "’"):
                if core.lower().endswith(suffix):
                    core = core[: -len(suffix)]
                    break
            if len(core) < 3 or not core[0].isupper() or not any(c.islower() for c in core):
                continue
            low = core.lower()
            if low in _GENERIC_WORDS:
                continue
            if not _source_has_token(source_low, low):
                bad.append(core)
    return bad


def groundedness_check(draft: str | None, source_text: str, pinned_media: dict | None = None) -> tuple[bool, str]:
    """Reject drafts that invent content absent from the source post.

    ``pinned_media`` is the ingest-provided pinned-media payload (currently
    no ingestor supplies one — see ``build_3c_prompt``). Returns
    ``(passed, reason)``; ``reason`` is human-readable for skip metadata.
    """
    text = (draft or "").strip()
    if not text:
        return False, "empty draft"
    low = text.lower()

    for phrase in CANNED_PHRASES:
        if phrase in low:
            return False, f"canned phrase: {phrase!r}"
    if _CANNED_NAILS in low and _PINNED_RE.search(low):
        return False, "canned phrase: 'nails this' + pinned reference"

    if _PINNED_RE.search(low) and not pinned_media:
        return False, "references pinned media absent from ingest data"

    src_nums = _source_numbers(source_text)
    for match in _NUM_RE.finditer(text):
        value = _norm_num(match.group(0))
        if value not in src_nums:
            return False, f"ungrounded number: {match.group(0)}"

    low_source = (source_text or "").lower()
    reason = _unsourced_claim(low, low_source)
    if reason:
        return False, reason

    bad = _unknown_entities(text, source_text)
    if bad:
        return False, f"ungrounded entity: {bad[0]}"
    return True, "ok"


# AI-slop comment phrasing — the pattern LinkedIn's Feb-2026 auto-comment
# demotion targets (em-dashes, canned praise openers, jargon stacking).
_COMMENT_STYLE_BANS: tuple[str, ...] = (
    "i love how",
    "love this",
    "love the way",
    "great point",
    "spot on",
    "this resonates",
    "resonates with me",
    "well said",
    "couldn't agree more",
    "could not agree more",
    "magic happens",
    "nails it",
    "game-changer",
    "game changer",
    "so true",
    "beautifully put",
)


def comment_style_check(text: str | None) -> tuple[bool, str]:
    """Reject AI-slop comment phrasing even when the draft is grounded.

    Groundedness gates *facts*; this gates *voice* — the two are separate
    failure classes. A grounded comment written in the canned
    compliment/em-dash register still reads as automation to readers and
    to LinkedIn's auto-comment demotion. Returns ``(passes, reason)``.
    """
    if not text or not text.strip():
        return False, "empty"
    if "—" in text or "–" in text:
        return False, "em/en dash"
    low = text.lower()
    for phrase in _COMMENT_STYLE_BANS:
        if phrase in low:
            return False, f"canned phrase: {phrase}"
    return True, "ok"
