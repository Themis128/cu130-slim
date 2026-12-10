#!/usr/bin/env python3
"""viber_apply.py — Viber chatbot commercial-application pipeline.

prepare  — write the application package
submit   — drive the inquiry (Zendesk form on adhoc lane, email fallback)
watch    — poll the mailbox for Rakuten/Viber replies, alert TG #ops
"""
import argparse
import json
import os
import subprocess
import sys
import time

PKG_PATH = "/tmp/viber_application.md"
STATE = os.path.expanduser("~/.local/state/viber-application/state.json")

PACKAGE = """# Rakuten Viber chatbot application — cloudless.gr

Business: cloudless.gr (Cloudless) — IT automation & cloud-cost consultancy, Greece
Contact: tbaltzakis@cloudless.gr
Website: https://cloudless.gr

## Use case
Customer-facing support + notification chatbot for SMB clients:
service-status notifications, consultation-booking assistance, and
audit follow-ups. Expected volume: low (hundreds of messages/month).

## Request
We apply to create a Rakuten Viber chatbot for cloudless.gr under the
post-2024-02 commercial model. Please advise on the qualification steps,
license fee, and commercial terms so we can proceed.
"""


def prepare() -> int:
    open(PKG_PATH, "w").write(PACKAGE)
    print(f"package at {PKG_PATH} — review before submit")
    return 0


def _save_state(**kw):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    st = _state()
    st.update(kw)
    json.dump(st, open(STATE, "w"), indent=1)


def submit() -> int:
    """Submit the application inquiry. Canonical channel (verified
    2026-12-10 via respond.io Viber docs): direct email to the Rakuten
    Viber team at cecile.tizon@viber.com through the omv-ha mail lane.
    The Zendesk help-center form is consumer support — wrong lane."""
    if not os.path.exists(PKG_PATH):
        prepare()
    body_file = "/tmp/viber_inquiry.txt"
    body = open(body_file).read() if os.path.exists(body_file) else open(PKG_PATH).read()
    send_mail = os.path.expanduser(
        "~/cu130-slim/.devin/skills/omv-ha-mail/scripts/send-mail.py")
    env = dict(os.environ)
    if "MAILBOX_PASSWORD" not in env:
        for line in open(os.path.expanduser("~/cu130-slim/.env")):
            if line.startswith("SMTP_PASSWORD="):
                env["MAILBOX_PASSWORD"] = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    p = subprocess.run(
        ["python3", send_mail, "--to", "cecile.tizon@viber.com",
         "--subject", "Viber chatbot application — cloudless.gr",
         "--body-file", body_file if os.path.exists(body_file) else PKG_PATH],
        capture_output=True, text=True, timeout=120, env=env)
    out = (p.stdout + p.stderr).strip()
    print(out[-400:])
    if "SUCCESS" in out:
        _save_state(submitted=True, channel="email",
                    to="cecile.tizon@viber.com",
                    subject="Viber chatbot application — cloudless.gr",
                    at=time.time())
        print("submitted — `viber_apply.py watch` polls for the reply")
        return 0
    print("send failed — package still at", PKG_PATH)
    return 1


def _state() -> dict:
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def watch() -> int:
    """Poll the mailbox (via the gmail-ops lane inside the estate) for
    viber/rakuten replies; alert TG #ops when commercial terms arrive."""
    st = _state()
    try:
        out = subprocess.run(
            ["docker", "exec", "social-api", "python", "-c", """
import imaplib, os, re
host = os.environ.get("IMAP_HOST", "mail.cloudless.gr")
user = os.environ.get("SMTP_USER", "tbaltzakis@cloudless.gr")
pw = os.environ.get("SMTP_PASSWORD", "")
if not pw:
    print("no SMTP_PASSWORD in env — skip"); raise SystemExit(0)
M = imaplib.IMAP4_SSL(host)
M.login(user, pw)
M.select("INBOX")
since = "01-Dec-2026"
typ, data = M.search(None, '(SINCE "%s")' % since)
hits = []
for num in (data[0] or b"").split()[-60:]:
    typ, msg = M.fetch(num, "(BODY[HEADER.FIELDS (FROM SUBJECT)])")
    hdr = msg[0][1].decode("utf-8", "replace") if msg and msg[0] else ""
    if re.search(r"viber|rakuten", hdr, re.I):
        hits.append(hdr.replace("\\n", " ")[:200])
print("HITS:" + str(len(hits)))
for h in hits[:5]:
    print(h)
M.logout()
"""], capture_output=True, text=True, timeout=60)
        res = (out.stdout + out.stderr).strip()
        print(res[:400])
        if "HITS:0" not in res and "HITS:" in res and not st.get("alerted"):
            subprocess.run(
                ["python3", "/home/tbaltzakis/cu130-slim/.devin/skills/"
                 "telegram-alert-ops/scripts/tg_alert.py",
                 "ops", "Viber application reply received — commercial terms "
                 "need owner decision. Check tbaltzakis@cloudless.gr"],
                capture_output=True, timeout=30)
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            json.dump({"alerted": True, "at": time.time()}, open(STATE, "w"))
    except Exception as e:
        print("watch error:", str(e)[:120])
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["prepare", "submit", "watch"])
    a = p.parse_args()
    raise SystemExit({"prepare": prepare, "submit": submit,
                      "watch": watch}[a.cmd]())
