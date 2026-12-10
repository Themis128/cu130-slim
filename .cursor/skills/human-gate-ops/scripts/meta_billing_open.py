#!/usr/bin/env python3
"""meta_billing_open.py — open the Meta/WhatsApp payment-method page on the
debug Chrome (:9229) so the ONLY remaining human step is typing the card.

Web research (2026-12): Meta has NO public API to add a payment method —
card entry + 3-D Secure bank verification is PCI/human-only by design.
Every BSP doc (Mercuri, HubMessage, Visito) confirms the path is
Business Suite → Settings → Accounts → WhatsApp accounts → Payment
settings → Billing & payments → Add payment method. This tool collapses
everything before the card form into one click.

Usage: meta_billing_open.py [--url-only]
Exit 0 always — the gate itself is informational.
"""
import json
import sys
import urllib.parse
import urllib.request

CDP_CANDIDATES = ["http://127.0.0.1:9229", "http://192.168.96.1:9229"]
# WhatsApp Manager payments surface — lands on Billing & payments for the
# WABA when the session has billing rights; falls back to account picker.
URL = "https://business.facebook.com/latest/whatsapp_manager/whatsapp_payments/"

STEPS = """\
Remaining human step (~2 min, unavoidable — card entry is PCI-gated):
  1. In the opened tab, pick the Cloudless business portfolio if asked.
  2. WhatsApp account -> Payment settings -> Billing & payments.
  3. Add payment method -> card number -> Save -> complete 3-D Secure.
  4. Confirm it shows as DEFAULT for the WhatsApp account.
Reminder armed daily by meta-billing-watch until a method exists."""


def open_tab(url):
    for cdp in CDP_CANDIDATES:
        for method in ("PUT", "GET"):  # /json/new is PUT on Chrome >=111
            try:
                req = urllib.request.Request(
                    f"{cdp}/json/new?{urllib.parse.quote(url, safe='')}",
                    method=method)
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read())
            except Exception:
                continue
    return None


if __name__ == "__main__":
    if "--url-only" in sys.argv:
        print(URL)
        sys.exit(0)
    tab = open_tab(URL)
    if tab:
        print(f"opened: {tab.get('url', URL)}")
    else:
        print(f"CDP :9229 unreachable — open manually: {URL}")
    print(STEPS)
