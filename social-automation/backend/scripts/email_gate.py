#!/usr/bin/env python3
"""Email quality gate — mandatory pre-send check for every outbound email.

User directive (2026-12-03, see home-ops AGENTS.md "Mandatory email quality
gate"): every email draft must score > 90 on the SEO/NLP gate, contain no
em/en dashes, and carry the correct structure (greeting, bulleted requests,
sign-off, signature block).

Usage:
    python scripts/email_gate.py --file draft.txt [--subject "..."]
    python scripts/email_gate.py --text "body..." [--json]
    cat draft.txt | python scripts/email_gate.py

Exit code 0 = PASS (score >= --min-score, default 90), 1 = FAIL.

Reuses the stack's real scoring: app.services.seo.score_content (platform
"email"), plain_english, content_sanitizer.slop_scan/voice_check, and
LanguageTool gibberish detection (best-effort — skipped if LT is down).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys

# Load repo .env before importing app services (Settings validation).
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
for _env_path in (os.path.join(_ROOT, ".env"), os.path.join(_ROOT, "..", ".env")):
    if os.path.isfile(_env_path):
        for _line in open(_env_path):
            _line = _line.strip()
            if "=" in _line and not _line.startswith("#"):
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
        break

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.content_sanitizer import slop_scan, voice_check  # noqa: E402
from app.services.plain_english import check_plain_english  # noqa: E402
from app.services.seo import score_content  # noqa: E402

DASH_RE = re.compile(r"[—–‒―]")  # em, en, figure, horizontal bar
GREETING_RE = re.compile(
    r"^(Αξιότιμ|Καλημέρα|Καλησπέρα|Κύριε|Κυρία|Αγαπητ|Dear|Hello|Hi\b|Good (morning|afternoon))",
    re.IGNORECASE | re.MULTILINE,
)
SIGNOFF_RE = re.compile(
    r"(Με (ιδιαίτερη )?εκτίμηση|Με εκτίμησή μου|Ευχαριστώ εκ των προτέρων|"
    r"Μετά τιμής|Regards|Sincerely|Best (regards|wishes)|Kind regards|Yours)",
    re.IGNORECASE,
)
SIGNATURE_RE = re.compile(
    r"(Α\.Τ\.|ΑΦΜ|τηλ\.|@|phone|\+30|6\d{9})", re.IGNORECASE
)
BULLET_RE = re.compile(r"^\s*(•|[-*–]|[α-ωa-z]\)|[0-9]+[.)])\s+\S", re.MULTILINE)


def check_dashes(text: str, subject: str = "") -> list[str]:
    out = []
    for m in DASH_RE.finditer(text):
        ctx = text[max(0, m.start() - 20): m.end() + 20].replace("\n", " ")
        out.append(f"dash '{m.group()}' in body: …{ctx}…")
    for m in DASH_RE.finditer(subject):
        out.append(f"dash '{m.group()}' in subject")
    return out


def check_structure(text: str) -> tuple[int, list[str]]:
    """Return (0-100 structure score, missing-elements list)."""
    score = 0
    missing = []
    if GREETING_RE.search(text):
        score += 25
    else:
        missing.append("greeting line (Αξιότιμοι…/Dear…)")
    if SIGNOFF_RE.search(text):
        score += 25
    else:
        missing.append("sign-off (Με εκτίμηση/Regards…)")
    if SIGNATURE_RE.search(text):
        score += 25
    else:
        missing.append("signature block (phone/ID/email line)")
    # Bullets required when the email makes multiple asks (>=2 'παρακαλώ'/
    # 'please' cues or the body already lists items). A short single-ask mail
    # earns the points without needing a list.
    asks = len(re.findall(r"παρακαλώ|please|αίτημα|απαιτείται", text, re.IGNORECASE))
    has_list = bool(BULLET_RE.search(text))
    if has_list or asks <= 1:
        score += 25
    else:
        missing.append("bulleted/numbered list for the multiple asks")
    return score, missing


async def gibberish_tokens(text: str, language: str) -> tuple[list[str], str]:
    try:
        from app.services.spellcheck import detect_gibberish_detailed

        tokens, _masked = await detect_gibberish_detailed(text, language=language)
        return tokens, "ok"
    except Exception as exc:  # LanguageTool down etc. — advisory, not fatal
        return [], f"skipped ({exc.__class__.__name__})"


async def run_gate(text: str, subject: str, language: str, min_score: int) -> dict:
    dashes = check_dashes(text, subject)
    struct_score, missing = check_structure(text)
    seo = score_content(text, platform="email")
    nlp_issues = check_plain_english(text)
    slop = slop_scan(text)
    voice_ok, voice_reason = voice_check(text)
    gib, gib_status = await gibberish_tokens(text, language)

    # Composite: 70% content/NLP score + 30% structure; hard fails below.
    composite = int(seo.overall * 0.7 + struct_score * 0.3)

    hard_fails = []
    if dashes:
        hard_fails.append(f"{len(dashes)} em/en dash(es) — remove all (mandatory)")
    if missing:
        hard_fails.append("missing structure: " + "; ".join(missing))
    if gib:
        hard_fails.append("gibberish tokens: " + ", ".join(gib[:6]))
    if len(slop) >= 4:
        hard_fails.append("LLM-slop markers: " + ", ".join(slop[:6]))

    passed = composite >= min_score and not hard_fails
    return {
        "passed": passed,
        "composite_score": composite,
        "min_score": min_score,
        "seo_score": seo.to_dict(),
        "structure_score": struct_score,
        "structure_missing": missing,
        "dashes": dashes,
        "nlp_issues": [{"reason": i.reason, "matches": i.matches[:5]} for i in nlp_issues],
        "slop_hits": slop,
        "voice_check": {"passes": voice_ok, "reason": voice_reason},
        "gibberish": {"tokens": gib, "status": gib_status},
        "hard_fails": hard_fails,
        "recommendations": seo.recommendations,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Mandatory email quality gate (>90, no dashes, structured)")
    ap.add_argument("--text", help="email body text")
    ap.add_argument("--file", help="read body from file")
    ap.add_argument("--subject", default="", help="email subject (also scanned for dashes)")
    ap.add_argument("--language", default="el", help="LanguageTool language (default el)")
    ap.add_argument("--min-score", type=int, default=90)
    ap.add_argument("--json", action="store_true", help="print full JSON report")
    args = ap.parse_args()

    if args.text:
        text = args.text
    elif args.file:
        text = open(args.file, encoding="utf-8").read()
    else:
        text = sys.stdin.read()

    report = asyncio.run(run_gate(text, args.subject, args.language, args.min_score))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"EMAIL GATE: {'PASS' if report['passed'] else 'FAIL'}  score={report['composite_score']}/100 (min {report['min_score']})")
        print(f"  seo={report['seo_score']['overall']}  structure={report['structure_score']}")
        for f in report["hard_fails"]:
            print(f"  FAIL: {f}")
        for r in report["recommendations"]:
            print(f"  tip : {r}")
        if report["gibberish"]["status"] != "ok":
            print(f"  note: LanguageTool gibberish check {report['gibberish']['status']}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
