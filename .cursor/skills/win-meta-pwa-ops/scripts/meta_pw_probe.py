#!/usr/bin/env python3
"""meta_pw_probe.py — verify a Meta (Facebook) password candidate live.

Runs headless Playwright (~/.venv-igreset) against facebook.com/login and
classifies the result:

  VALID_SESSION   password accepted, landed on a logged-in surface
  VALID_GATED     password accepted, redirected to checkpoint/2FA
                  (the value IS the current password — finish the gate)
  WRONG           Meta says "password you entered is incorrect"
  AMBIGUOUS       anything else (rate-limit page, network, etc.)

Usage:
  META_PW='candidate' META_USER='baltzakis.themis@gmail.com' \
    ~/.venv-igreset/bin/python meta_pw_probe.py

Never prints the password. One attempt per call — Meta silently throttles
login attempts, so do NOT loop this over a wordlist.
"""
import json, os, sys

from playwright.sync_api import sync_playwright

USER = os.environ.get('META_USER', 'baltzakis.themis@gmail.com')
PW = os.environ.get('META_PW', '')
if not PW:
    print('META_PW env required'); sys.exit(2)

with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_page()
    page.goto('https://www.facebook.com/login/', wait_until='domcontentloaded')
    try:
        page.get_by_role('button', name='Allow all cookies').click(timeout=2500)
    except Exception:
        pass
    page.fill('input[name=email]', USER)
    page.fill('input[name=pass]', PW)
    page.get_by_role('button', name='Log in').first.click()
    page.wait_for_timeout(7000)
    url = page.url()
    body = page.locator('body').inner_text()[:2000]
    b.close()

if 'incorrect' in body or ('login' in url and 'password' in body.lower()):
    verdict = 'WRONG'
elif any(k in url for k in ('checkpoint', 'two_step', 'auth_platform', 'two_factor')):
    verdict = 'VALID_GATED'
elif 'facebook.com' in url and '/login' not in url:
    verdict = 'VALID_SESSION'
else:
    verdict = 'AMBIGUOUS'
print(json.dumps({'verdict': verdict, 'url': url, 'text': body[:400]}))
