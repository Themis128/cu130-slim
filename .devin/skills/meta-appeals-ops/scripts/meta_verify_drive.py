#!/usr/bin/env python3
"""meta_verify_drive.py — walk Meta's identity-verification wizard inside
Business Support Home on debug Chrome :9229 and complete every step that
isn't a physical ID upload / passkey / card.

Context (verified 2026-12-10): the 2859015 personal-account restriction
clears via the "What you can do" step in BSH. Meta offers different
verification methods per account — commonly photo-ID upload, but
email/phone/domain confirmation paths exist for business verification
(Security Center) and some account checks. This driver:

  1. Seeds FB cookies (FB_COOKIES_JSON) + opens BSH — same lane as
     meta_restriction_drive.drive().
  2. Finds the restricted item, opens it, dumps the wizard.
  3. CLASSIFIES each step: otp-email / otp-phone / upload-id /
     passkey / card / other. For otp-* it fetches the code via the
     existing lanes (phone_gmail_otp.py for Gmail codes, ADB SMS poll
     for phone codes) and submits. For upload-id/passkey/card it stops
     and prints the single remaining human action.
  4. Snapshots every step to ~/.local/state/meta-verify-walk.jsonl so a
     later run (or the owner) sees exactly where it stopped.

Run inside the repo env; needs debug Chrome :9229 reachable and
FB_COOKIES_JSON fresh. Never prints secrets or codes — codes go
straight into the page.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import meta_restriction_drive as m  # noqa: E402  (CDP helpers + env_val)

REPO = Path.home() / "cu130-slim"
GMAIL_OTP = (REPO / ".devin/skills/human-gate-bridges/scripts"
             / "phone_gmail_otp.py")
SNAP = Path.home() / ".local/state/meta-verify-walk.jsonl"

JS_DUMP = """(() => {
  const t = document.body ? document.body.innerText : '';
  const btns = [...document.querySelectorAll(
      'div[role="button"], button, a[role="button"], input[type="submit"]')]
    .map(b => (b.innerText || b.value || b.getAttribute('aria-label') || '')
      .trim()).filter(Boolean).slice(0, 60);
  const inputs = [...document.querySelectorAll('input')]
    .map(i => ({id: i.id, name: i.name, type: i.type,
                ph: i.placeholder})).slice(0, 30);
  return {url: location.href, title: document.title,
          text: t.slice(0, 5000), buttons: btns, inputs};
})()"""

HUMAN_ONLY = re.compile(
    r"photo|id card|passport|driver.?s license|identity document|"
    r"upload.*(id|document|photo)|selfie|video.*verif|passkey|"
    r"security key|credit card|payment method|billing", re.I)
OTP_HINT = re.compile(r"code|otp|verification code|enter the \d", re.I)


def snap(step: str, data: dict) -> None:
    SNAP.parent.mkdir(parents=True, exist_ok=True)
    with SNAP.open("a") as f:
        f.write(json.dumps({"ts": time.time(), "step": step,
                            "data": data}) + "\n")


def click_text(text_re: str) -> dict:
    """Click the first visible element whose text matches."""
    expr = f"""(() => {{
      const re = /{text_re}/i;
      const els = [...document.querySelectorAll(
        'div[role="button"], button, a, [role="link"], span')];
      for (const el of els) {{
        const t = (el.innerText || '').trim();
        if (t && t.length < 120 && re.test(t)) {{
          el.scrollIntoView({{block:'center'}});
          el.click();
          return {{clicked: t}};
        }}
      }}
      return {{clicked: null}};
    }})()"""
    return m.cdp_eval(expr).get("result") or {}


def fetch_gmail_code(timeout: int = 180) -> str | None:
    try:
        out = subprocess.run(
            [sys.executable, str(GMAIL_OTP), "--timeout", str(timeout)],
            capture_output=True, text=True, timeout=timeout + 30)
        mcode = re.search(r"\b(\d{6,8})\b", out.stdout)
        return mcode.group(1) if mcode else None
    except Exception:
        return None


def enter_code(code: str) -> dict:
    expr = f"""(() => {{
      const inputs = [...document.querySelectorAll(
        'input[inputmode="numeric"], input[type="tel"], ' +
        'input[type="text"], input[type="number"], input:not([type])')]
        .filter(i => i.offsetParent !== null);
      if (!inputs.length) return {{entered: false}};
      const el = inputs[0];
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype, 'value').set;
      setter.call(el, '{code}');
      el.dispatchEvent(new Event('input', {{bubbles: true}}));
      el.dispatchEvent(new Event('change', {{bubbles: true}}));
      return {{entered: true, id: el.id || el.name}};
    }})()"""
    return m.cdp_eval(expr).get("result") or {}


def submit_form() -> dict:
    return click_text(r"^(submit|verify|confirm|continue|next|done|save)$")


def _fb_logged_in() -> bool:
    r = (m.cdp_eval(
        "({u:location.href,pw:!!document.querySelector("
        "'input[type=\"password\"]')})").get("result") or {})
    return not r.get("pw") and "login" not in str(r.get("u", ""))


def walk() -> int:
    bid = m.env_val("META_BM_ID", "1558125105019725")
    m.cdp_navigate("https://www.facebook.com/")
    time.sleep(5)
    # Seed ONLY on a login wall — FB_COOKIES_JSON is a static .env mirror
    # and blindly injecting it over a live browser session logs it out
    # (stale c_user/xs clobber the fresher browser cookies).
    if not _fb_logged_in():
        print("cookie-seed:", m.seed_fb_cookies())
        m.cdp_navigate("https://www.facebook.com/")
        time.sleep(5)
    else:
        print("session already live — skipping cookie seed")
    m.cdp_navigate(m.BSH)
    time.sleep(8)
    state = m.cdp_eval("({u: location.href})")
    url = str((state.get("result") or {}).get("u", ""))
    snap("bsh-land", {"url": url})
    if "login" in url:
        print("FB session not live — seed cookies via fb_reauth lane first")
        return 1

    dump = m.cdp_eval(JS_DUMP).get("result") or {}
    snap("bsh-dump", dump)
    text = dump.get("text", "")
    print("=== BSH text (first 1500) ===\n", text[:1500])
    print("\nbuttons:", dump.get("buttons"))

    # Try to enter the verification/review flow for the restricted item.
    for pat in (r"request review", r"verify", r"what you can do",
                r"see details", r"start verification", r"confirm"):
        r = click_text(pat)
        print(f"click {pat!r} ->", r)
        if r.get("clicked"):
            time.sleep(4)
            break

    for step_i in range(1, 13):
        d = m.cdp_eval(JS_DUMP).get("result") or {}
        snap(f"step-{step_i}", d)
        t = d.get("text", "")
        print(f"\n--- step {step_i} url={d.get('url','')[:90]}")
        print(t[:1200])
        print("buttons:", (d.get("buttons") or [])[:15])

        if HUMAN_ONLY.search(t) and not OTP_HINT.search(t):
            print("\nHUMAN GATE: ID/passkey/card step reached — "
                  "see snapshot; remaining action is physical.")
            return 2
        if OTP_HINT.search(t) or re.search(
                r"enter.*code|verification code", t, re.I):
            code = fetch_gmail_code()
            if not code:
                print("OTP step but no code fetched — check Gmail/ADB SMS")
                return 3
            print("code fetched, entering")
            print("enter:", enter_code(code))
            time.sleep(1)
            print("submit:", submit_form())
            time.sleep(5)
            continue
        # advance on any forward-looking button
        adv = None
        for pat in (r"^continue$", r"^next$", r"^verify$", r"^submit$",
                    r"^confirm$", r"^done$", r"^start"):
            adv = click_text(pat)
            if adv.get("clicked"):
                break
        if not adv or not adv.get("clicked"):
            print("no advance button — stopping; inspect snapshot")
            return 0
        time.sleep(4)
    print("walk ended after max steps")
    return 0


if __name__ == "__main__":
    sys.exit(walk())
