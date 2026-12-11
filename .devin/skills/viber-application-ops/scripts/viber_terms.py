#!/usr/bin/env python3
"""viber_terms.py — Rakuten Viber chatbot commercial-terms decision support.

The viber gate is owner yes/no on commercial terms once Rakuten replies.
This tool removes the research step: it carries the OFFICIAL rate card
(forbusiness.viber.com/documents/chatbots.pdf, retrieved 2026-12-10) and
can (a) print the decision brief, (b) fetch the latest Rakuten/viber
reply from the mailbox and diff its quoted numbers against the card.

Commands:
  card    — official rate card facts
  brief   — decision memo for the cloudless.gr use case
  reply   — scan INBOX for viber/rakuten mail, extract EUR figures,
            compare vs card, print verdict JSON

Cost model (verified): license fee EUR 115/mo per chatbot; chatbot-
initiated messages billed per recipient country (Greece EUR 0.0173);
session messages (24h user-activated windows) UNLIMITED/free; welcome
message free. Partner promo seen via SMSBAT: EUR 100/mo locked to
2027-12-31 if registered by 2027-01-01 — ask Rakuten if it applies.
"""
import email
import html as htmlmod
import imaplib
import json
import os
import re
import sys

CARD = {
    "source": "https://www.forbusiness.viber.com/documents/chatbots.pdf",
    "retrieved": "2026-12-10",
    "monthly_license_fee_eur": 115,
    "greece_initiated_msg_eur": 0.0173,
    "session_messages": "unlimited/free (24h user-activated window)",
    "welcome_message": "free, one-time",
    "regulated_verticals_surcharge": "none for IT consultancy",
    "partner_promo": "EUR 100/mo locked until 2027-12-31 via verified "
                     "partners if registered by 2027-01-01 (SMSBAT rate card)",
}

USE_CASE = {
    "name": "cloudless.gr SMB support + notification chatbot",
    "volume": "low — hundreds of msgs/mo, mostly session replies",
    "initiated_msgs_est": "10-50/mo (appointment nudges, audit follow-ups)",
}


def cmd_card():
    print(json.dumps(CARD, indent=2))


def cmd_brief():
    est_init = 30
    monthly = CARD["monthly_license_fee_eur"]
    msg_cost = round(est_init * CARD["greece_initiated_msg_eur"], 2)
    print(f"""Viber chatbot — decision brief (official rate card {CARD['retrieved']})

License fee:        EUR {monthly}/month (per chatbot, monthly)
Initiated messages: EUR {CARD['greece_initiated_msg_eur']} each to GR numbers
Session messages:   FREE/unlimited inside 24h user windows
Welcome message:    FREE (one-time)

Estimated monthly cost at {est_init} initiated msgs:
  EUR {monthly} + EUR {msg_cost} = EUR {monthly + msg_cost}/mo

Use case fit: {USE_CASE['name']} — {USE_CASE['volume']}.
Session-based support chat is FREE; only proactive nudges cost ~1.7 cents.

Verdict framework:
  PROCEED if Rakuten quotes <= EUR 115/mo license + standard GR rate.
  NEGOTIATE if license > 115 or per-msg > 0.0173 — mention the EUR 100/mo
  partner promo window (register by 2027-01-01).
  DECLINE if monthly total > ~EUR 150 for projected volume — Telegram
  bot + email already cover the same notifications free.
""")


def _eur_amounts(text):
    """Extract monetary amounts around €/EUR/eur markers, either order.

    Handles EU formatting (1.234,56 = 1234.56) and US (1,234.56).
    Battle-tested 2026-12-10: the naive `\\d+[,.]?\\d*` regex missed
    prefix-currency ("EUR 115", "€100") entirely and corrupted
    thousands separators.
    """
    vals = []
    # currency marker BEFORE number: "EUR 115", "€ 0,0173"
    for m in re.finditer(r"(?:€|\bEUR\b|\beur\b)\s*(\d[\d.,\s]*\d|\d)",
                         text, re.I):
        vals.append(m.group(1))
    # number BEFORE marker: "115 EUR", "0.0173€"
    for m in re.finditer(r"(\d[\d.,\s]*\d|\d)\s*(?:€|\bEUR\b)", text):
        vals.append(m.group(1))
    out = set()
    for v in vals:
        v = re.sub(r"[\s\xa0]", "", v)
        if "," in v and "." in v:
            # last separator is the decimal one
            if v.rfind(",") > v.rfind("."):
                v = v.replace(".", "").replace(",", ".")
            else:
                v = v.replace(",", "")
        elif "," in v or "." in v:
            sep = "," if "," in v else "."
            intpart, _, frac = v.partition(sep)
            # single separator + exactly 3 frac digits + nonzero integer
            # part = EU/US thousands ("1.000" -> 1000); leading 0 or other
            # lengths = decimal ("0,017" -> 0.017)
            if len(frac) == 3 and intpart.lstrip("0") and \
                    sep not in v.replace(sep, "", 1):
                v = v.replace(sep, "")
            else:
                v = v.replace(",", ".") if sep == "," else v
        try:
            out.add(round(float(v), 4))
        except ValueError:
            pass
    return sorted(out)


def _body_text(m):
    """Best-text extraction: prefer text/plain, fall back to stripped
    text/html (Rakuten replies are often HTML-only)."""
    plain, html = "", ""
    if m.is_multipart():
        for part in m.walk():
            ct = part.get_content_type()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            txt = payload.decode("utf-8", "replace") or ""
            if ct == "text/plain" and not plain:
                plain = txt
            elif ct == "text/html" and not html:
                html = txt
    else:
        payload = m.get_payload(decode=True)
        if payload:
            txt = payload.decode("utf-8", "replace") or ""
            if m.get_content_type() == "text/html":
                html = txt
            else:
                plain = txt
    if plain:
        return plain
    return htmlmod.unescape(re.sub(r"<[^>]+>", " ", html))


def _mail_creds():
    env = dict(os.environ)
    envf = os.path.expanduser("~/cu130-slim/.env")
    if os.path.exists(envf):
        for line in open(envf):
            for key in ("IMAP_HOST", "OMV_IMAP_HOST", "IMAP_USER",
                        "SMTP_USER", "IMAP_PASSWORD", "SMTP_PASSWORD"):
                if line.startswith(key + "=") and key not in env:
                    env[key] = line.split("=", 1)[1].strip().strip('"').strip("'")
    return env


def cmd_reply():
    env = _mail_creds()
    host = env.get("IMAP_HOST") or env.get("OMV_IMAP_HOST") or "mail.cloudless.gr"
    user = env.get("IMAP_USER") or env.get("SMTP_USER", "tbaltzakis@cloudless.gr")
    pw = env.get("IMAP_PASSWORD") or env.get("SMTP_PASSWORD", "")
    if not pw:
        print(json.dumps({"error": "no mail password in env"}))
        return 2
    M = imaplib.IMAP4_SSL(host)
    M.login(user, pw)
    M.select("INBOX")
    nums = []
    for crit in ('FROM "viber"', 'FROM "rakuten"',
                 'SUBJECT "viber"', 'SUBJECT "rakuten"'):
        typ, data = M.search(None, '(SINCE "01-Dec-2026" %s)' % crit)
        if typ == "OK":
            nums.extend((data[0] or b"").split())
    nums = sorted(set(nums), key=lambda x: int(x))
    found = []
    for num in nums[-80:]:
        typ, msg = M.fetch(num, "(BODY.PEEK[])")
        if not msg or not msg[0]:
            continue
        raw = msg[0][1]
        m = email.message_from_bytes(raw)
        hdr = str(m.get("From", "")) + " " + str(m.get("Subject", ""))
        if not re.search(r"viber|rakuten", hdr, re.I):
            continue
        body = _body_text(m)
        found.append({"from": m.get("From", ""), "subject": m.get("Subject", ""),
                      "date": m.get("Date", ""), "body": body[:4000]})
    M.logout()
    if not found:
        print(json.dumps({"hits": 0, "note": "no viber/rakuten mail yet"}))
        return 0
    latest = found[-1]
    amounts = _eur_amounts(latest["body"])
    over_license = [a for a in amounts if a > CARD["monthly_license_fee_eur"] + 20]
    verdict = {
        "hits": len(found),
        "latest_from": latest["from"],
        "latest_subject": latest["subject"],
        "eur_amounts_found": amounts,
        "card_license_eur": CARD["monthly_license_fee_eur"],
        "card_gr_msg_eur": CARD["greece_initiated_msg_eur"],
        "flags": ([f"quoted amount(s) above card: {over_license}"]
                  if over_license else []),
        "recommendation": ("review quoted terms vs card; proceed if "
                           "<=115/mo + 0.0173/msg, negotiate above"),
    }
    print(json.dumps(verdict, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "brief"
    {"card": cmd_card, "brief": cmd_brief, "reply": cmd_reply}.get(
        cmd, cmd_brief)()
