#!/usr/bin/env python3
"""fb_login_probe.py — verify a candidate (identifier, password) against
facebook.com/login in a fresh incognito CDP context and classify the
verdict. Never prints the password.

Verdicts:
  LOGGED-IN      — landed off /login (feed / checkpoint / 2FA hold)
  NO-ACCOUNT     — "isn't connected to an account" (identifier unknown)
  WRONG-PASS     — identifier known, password rejected / "incorrect"
  CHECKPOINT     — logged in but gated (2FA, device approval, captcha)
  ?              — unclassified; body excerpt printed for triage

Usage:
  python3 fb_login_probe.py --base http://192.168.96.1:9229 \
      --ident user@example.com --pass-stdin < pw.txt
  python3 fb_login_probe.py --ident u@x --pass-stdin   # reads one line
"""
from __future__ import annotations

import argparse
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from cdp_ctx import create_incognito, dispose_context

LOGIN = "https://www.facebook.com/login"

FILL_JS = r"""
(()=>{
  const set=(el,v)=>{const s=Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,'value').set;
    s.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true}));
    el.dispatchEvent(new Event('change',{bubbles:true}));};
  const id=document.querySelector('input[name=email],input[type=email],input[name=username]');
  const pw=document.querySelector('input[name=pass],input[type=password]');
  if(!id||!pw) return 'NOFORM:'+location.href;
  set(id,'__ID__'); set(pw,'__PW__');
  const b=[...document.querySelectorAll('button,[role=button],input[type=submit]')]
    .find(x=>/log\s*in|sign\s*in/i.test((x.innerText||x.value||'')));
  if(b){b.click(); return 'clicked'}
  const f=id.closest('form'); if(f){f.requestSubmit(); return 'submitted'}
  return 'nosubmit';
})()
"""


def classify(page) -> tuple[str, str]:
    url = page.ev("location.href") or ""
    body = (page.ev("document.body.innerText.slice(0,4000)") or "")
    low = body.lower()
    if "login" not in url and "identify" not in url:
        if any(k in low for k in ("two-factor", "authentication", "approv",
                                  "captcha", "checkpoint", "confirm")):
            return "CHECKPOINT", url
        return "LOGGED-IN?", url
    if any(k in low for k in ("isn't connected", "isn’t connected",
                              "no account", "can't find")):
        return "NO-ACCOUNT", url
    if any(k in low for k in ("incorrect", "wrong password", "password you",
                              "login information")):
        return "WRONG-PASS", url
    if "something went wrong" in low or "try again" in low:
        return "ERROR", url
    return "?", url + " | " + body[:300].replace("\n", " / ")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://192.168.96.1:9229")
    ap.add_argument("--ident", required=True)
    ap.add_argument("--pass-stdin", action="store_true",
                    help="read password from stdin (one line, stripped)")
    ap.add_argument("--pass-env", default=None,
                    help="read password from this env var")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    if args.pass_stdin:
        pw = sys.stdin.readline().rstrip("\n")
    elif args.pass_env:
        import os
        pw = os.environ.get(args.pass_env, "")
    else:
        raise SystemExit("need --pass-stdin or --pass-env")
    if not pw:
        raise SystemExit("empty password")

    ctx, tid, page = create_incognito(args.base, LOGIN)
    try:
        page.send("Page.enable")
        page.navigate(LOGIN, wait=9)
        js = (FILL_JS.replace("__ID__", args.ident)
              .replace("__PW__", pw.replace("\\", "\\\\").replace("'", "\\'")))
        r = page.ev(js)
        print("submit:", r)
        for _ in range(6):
            time.sleep(5)
            verdict, info = classify(page)
            if verdict != "?" or "recover" in (page.ev("location.href") or ""):
                break
        print(f"VERDICT: {verdict} | {info[:200]}")
        if args.keep:
            print(f"ctx={ctx} tid={tid}")
    finally:
        page.close()
        if not args.keep:
            dispose_context(args.base, ctx)


if __name__ == "__main__":
    main()
