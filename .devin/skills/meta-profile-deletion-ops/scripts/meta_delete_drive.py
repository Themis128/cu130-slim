#!/usr/bin/env python3
"""Drive the Meta Accounts Center "Deactivation or deletion" flow over CDP.

Verified end-to-end 2026-11-30 on the debug Chrome (:9229) against BOTH
surfaces — accountscenter.instagram.com (deleted IG profile baltzakis_t)
and accountscenter.threads.com (deleted Threads profile + the whole
second Meta Account). The flow is identical on every accountscenter host.

Usage:
  python3 meta_delete_drive.py --cdp http://192.168.96.1:9229 \
      --host accountscenter.threads.com --profile baltzakis_t \
      --platform THREADS --password '<meta-account-password>' \
      [--reason 'Created another profile'] [--execute]

Steps the script performs (each logged to stdout):
  1. nav <host>/manage/deletion_and_deactivation/
  2. click the target profile's row (expands the section)
  3. select the "Delete profile" radio   (el.click on the input — mouse clicks do NOT toggle these radios)
  4. walk every "Continue" button        (el.click — Meta Bloks ignores some raw mouse dispatches)
  5. pick --reason on the "Before you delete" screen, confirm the duplicate-profile interstitial
  6. fill the password gate + Continue
  7. --execute: click the final "Delete"/"Delete profile" button
     (default is dry-run: stops at the final confirmation screen)

Gotchas baked in:
  - ws dies on EVERY navigation -> reconnect + re-query target each step
  - JS .click() no-ops on some Meta buttons but IS required for radios;
    strategy per element is encoded in helpers below
  - React inputs need the native value setter + input event
  - logging into the surface whose profile you are deleting is required;
    for the OTHER profile in the same Meta Account use the sibling
    accountscenter host (threads.com login does NOT cancel a pending
    instagram deletion — logging into instagram.com WOULD)
"""
import argparse, json, sys, time, urllib.request

try:
    import websocket
except ImportError:
    sys.exit("pip install websocket-client")


class Cdp:
    def __init__(self, base, tab_url_substr=None):
        self.base = base.rstrip("/")
        self.ws = None
        self.mid = 0
        self.substr = tab_url_substr

    def _conn(self):
        tabs = json.loads(urllib.request.urlopen(self.base + "/json", timeout=10).read())
        cands = [t for t in tabs if t.get("type") == "page"]
        if self.substr:
            cands = [t for t in cands if self.substr in t.get("url", "")] or cands
        t = cands[0]
        self.ws = websocket.create_connection(
            t["webSocketDebuggerUrl"], timeout=25, suppress_origin=True)
        return t

    def call(self, m, p=None, tries=2):
        for a in range(tries):
            try:
                if self.ws is None:
                    self._conn()
                self.mid += 1
                self.ws.send(json.dumps({"id": self.mid, "method": m, "params": p or {}}))
                while True:
                    r = json.loads(self.ws.recv())
                    if r.get("id") == self.mid:
                        return r.get("result", {})
            except Exception:
                self.ws = None
                if a == tries - 1:
                    raise
                time.sleep(1)

    def ev(self, expr):
        return self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True
        }).get("result", {}).get("value")

    def nav(self, url, sleep=7):
        try:
            self.call("Page.enable")
            self.call("Page.navigate", {"url": url})
        except Exception:
            pass
        time.sleep(sleep)
        self.ws = None          # navigation kills the ws — force reconnect
        return self._conn()["url"]


# --- element helpers (Meta Bloks DOM) ------------------------------------

JS_FIND_BTN = """(()=>{const els=[...document.querySelectorAll('div[role=button],button')]
.filter(e=>e.getClientRects().length&&(e.innerText||'').trim()===%s);
const e=els[els.length-1]; if(!e) return null; e.scrollIntoView({block:'center'});
return 'ok'})()"""


def click_text(c, text, required=True):
    """el.click() the last visible element whose trimmed innerText == text."""
    ok = c.ev(JS_FIND_BTN % json.dumps(text))
    if not ok:
        if required:
            raise RuntimeError("button not found: %r" % text)
        return False
    c.ev("""(()=>{const els=[...document.querySelectorAll('div[role=button],button')]
.filter(e=>e.getClientRects().length&&(e.innerText||'').trim()===%s);
els[els.length-1].click(); return 1})()""" % json.dumps(text))
    return True


def click_label_prefix(c, prefix):
    """el.click() a label/row starting with prefix — for reason pickers and
    profile rows whose innerText is multi-line."""
    return c.ev("""(()=>{const els=[...document.querySelectorAll(
'div[role=button],button,label,[role=radio]')]
.filter(e=>e.getClientRects().length&&(e.innerText||'').trim().startsWith(%s));
const e=els[els.length-1]; if(!e) return null; e.click(); return 'ok'})()"""
                % json.dumps(prefix))


def select_delete_radio(c):
    """Click the <input> inside the label that starts with 'Delete profile'.
    Mouse dispatches do NOT toggle these radios — el.click() is required."""
    return c.ev("""(()=>{const e=[...document.querySelectorAll('input')]
.find(e=>{const l=e.closest('label')||e.parentElement;
return (l.innerText||'').trim().startsWith('Delete profile')});
if(!e) return null; e.click(); return e.checked})()""")


def fill_password(c, pw):
    return c.ev("""(()=>{const e=document.querySelector('input[type=password]');
if(!e) return null;
const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
s.call(e,%s); e.dispatchEvent(new Event('input',{bubbles:true}));
e.dispatchEvent(new Event('change',{bubbles:true})); return 'set'})()"""
                % json.dumps(pw))


def page_tail(c, n=700):
    return c.ev("document.body.innerText.slice(-%d)" % n) or ""


# --- the flow -------------------------------------------------------------

def drive(c, host, profile, platform, password, reason, execute):
    url = "https://%s/manage/deletion_and_deactivation/" % host
    print("[1] nav", url)
    print("   ->", c.nav(url))

    print("[2] select profile row %s (%s)" % (profile, platform))
    # Row text is multi-line "baltzakis_t\nThreads" — click its label/row.
    ok = c.ev("""(()=>{const els=[...document.querySelectorAll('div[role=button],button')]
.filter(e=>e.getClientRects().length&&(e.innerText||'').includes(%s)
 && (e.innerText||'').toLowerCase().includes(%s));
const e=els[els.length-1]; if(!e) return null; e.click(); return 'ok'})()"""
              % (json.dumps(profile), json.dumps(platform.lower())))
    if not ok:
        raise RuntimeError("profile row not found — wrong Meta Account session?")
    time.sleep(3)

    print("[3] select 'Delete profile' radio")
    if not select_delete_radio(c):
        raise RuntimeError("delete radio failed")
    time.sleep(2)

    print("[4] Continue -> reason picker")
    click_text(c, "Continue")
    time.sleep(5)

    if "why you’re deleting" in page_tail(c) or "may be able to help" in page_tail(c):
        print("[5] reason:", reason)
        click_label_prefix(c, reason)
        time.sleep(2)
        click_text(c, "Continue")
        time.sleep(5)

    # "Another profile on <X>" duplicate interstitial + "Review the following"
    for i in range(3):
        tail = page_tail(c)
        if "re-enter your password" in tail:
            break
        if "Continue" in tail:
            click_text(c, "Continue", required=False)
            time.sleep(5)

    print("[6] password gate")
    if not fill_password(c, password):
        raise RuntimeError("password input missing — already past gate?")
    time.sleep(1)
    click_text(c, "Continue")
    time.sleep(7)

    tail = page_tail(c)
    if "password is incorrect" in tail.lower() or "incorrect" in tail.lower():
        raise RuntimeError("PASSWORD REJECTED — this is the Meta Account "
                           "password for the account holding the profile, "
                           "use the 'Forgot password?' lane to reset it")
    if "Confirm permanent" not in tail:
        print("WARN: unexpected state:\n", tail[-400:])
        return

    print("[7] final confirmation reached")
    print("   ", tail[tail.find("Confirm permanent"):][:300].replace("\n", " "))
    if not execute:
        print("DRY-RUN — pass --execute to click the final Delete button")
        return
    for label in ("Delete profile", "Delete"):
        if click_text(c, label, required=False):
            print("CLICKED", label, "— deletion scheduled (30-day window)")
            return
    raise RuntimeError("final delete button not found")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default="http://192.168.96.1:9229")
    ap.add_argument("--host", required=True,
                    help="accountscenter.<platform>.com — must match the surface you logged into")
    ap.add_argument("--profile", required=True)
    ap.add_argument("--platform", required=True, choices=["INSTAGRAM", "THREADS", "FACEBOOK"])
    ap.add_argument("--password", required=True,
                    help="Meta Account password of the account holding the profile")
    ap.add_argument("--reason", default="Created another profile")
    ap.add_argument("--execute", action="store_true",
                    help="actually click the final Delete button (default: dry-run)")
    a = ap.parse_args()
    drive(Cdp(a.cdp), a.host, a.profile, a.platform, a.password, a.reason, a.execute)


if __name__ == "__main__":
    main()
