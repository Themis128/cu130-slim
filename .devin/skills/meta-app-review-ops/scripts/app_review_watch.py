#!/usr/bin/env python3
"""app_review_watch.py — poll the Meta App Review /test page counters over
CDP and alert when the submission is ready (or the console session dies).

Meta exposes no API for the use-case test-call counters — the only surface is
developers.facebook.com/apps/{app}/test on a logged-in debug Chrome. This
watcher attaches via the cdp_relay (cdpdrive), expands every "Testing in
progress" card, and parses "<perm>\n0 of N API call(s) required" lines —
a perm stops matching once its counter leaves 0.

States (deduped via ~/.local/state/app-review-watch/state.json):
  ready        — no required counter at 0          -> TG #ops, once
  session_lost — dev console bounced to loginpage  -> TG #ops, once
  waiting      — required counters still 0         -> log only

Does NOT click Submit — the wizard submit is a significant platform action
left for a human/agent session (see guided-submission.md).

    app_review_watch.py          # one probe (cron)
    app_review_watch.py --json   # probe + print parsed state
"""

import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdpdrive import Tab, tabs, HOST  # noqa: E402

APP = "1936126137016578"
TEST_URL = f"https://developers.facebook.com/apps/{APP}/test?business_id=1558125105019725"
STATE = Path.home() / ".local/state/app-review-watch/state.json"
TG = Path(__file__).resolve().parents[2] / "telegram-alert-ops/scripts/tg_alert.py"

# "perm\n0 of N API call(s) required" — disappears once the counter leaves 0
REQUIRED_ZERO_RE = re.compile(r"(\w+)\n0 of \d+ API call\(s\) required")
CARDS = ("Manage messaging & content on Instagram",
         "Capture & manage ad leads")


def _alert(sev: str, text: str) -> None:
    try:
        subprocess.run([sys.executable, str(TG), sev, text],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _save(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def _open_test_tab() -> str | None:
    """Reuse an existing /test tab, else open one via PUT /json/new.
    Returns the tab id (attach by id — a bounced tab's URL is encoded
    and won't substring-match)."""
    try:
        tl = tabs()
    except Exception:
        return None
    for t in tl:
        if f"/apps/{APP}/test" in t.get("url", ""):
            return t["id"]
    try:
        req = urllib.request.Request(
            f"http://{HOST}/json/new?{urllib.parse.quote(TEST_URL, safe='')}",
            method="PUT")
        return json.load(urllib.request.urlopen(req, timeout=15))["id"]
    except Exception:
        return None


def _tab_by_id(tab_id: str) -> Tab:
    t = next(x for x in tabs() if x.get("id") == tab_id)
    tab = Tab.__new__(Tab)
    tab.url_part, tab.ws, tab.mid, tab.tab_id = tab_id, None, 0, t["id"]
    tab.ws = __import__('websocket').create_connection(
        t['webSocketDebuggerUrl'], timeout=20, suppress_origin=True)
    return tab


def _expand(tab: Tab, pattern: str) -> str:
    """Open a use-case card if its counter detail isn't rendered.
    Expanded = the text AFTER the card title contains 'API call'.
    Returns 'open'|'clicked'|'no-card'."""
    v = tab.evaluate(r"""
(() => {
  const pat=new RegExp(%s);
  const title=[...document.querySelectorAll('[role=button],button,div[tabindex],div,span')]
    .find(e=>pat.test(e.innerText||'') && (e.innerText||'').length<160);
  if(!title) return 'no-card';
  const all=document.body.innerText;
  const i=all.lastIndexOf(%s);
  let after=all.slice(i);
  // detail block ends at the next use-case title
  for (const t of %s) {
    const j=after.indexOf(t, 10);
    if (j>0) after=after.slice(0,j);
  }
  if (after.includes('API call')) return 'open';
  const card=title.closest('[role=button],button,div[tabindex]')||title;
  card.scrollIntoView({block:'center'});
  const r=card.getBoundingClientRect();
  return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2});
})()
""" % (json.dumps(pattern), json.dumps(pattern), json.dumps(list(CARDS))))
    if not v or v == "no-card":
        return "no-card"
    if v == "open":
        return "open"
    d = json.loads(v)
    for t_ in ("mousePressed", "mouseReleased"):
        tab.cmd("Input.dispatchMouseEvent",
                {"type": t_, "x": d["x"], "y": d["y"],
                 "button": "left", "clickCount": 1})
    time.sleep(3)
    return "clicked"


def _wait_render(tab: Tab, timeout: int = 75) -> bool:
    """Poll until the use-case cards hydrate (roles attach late on this
    host — innerText renders well before the clickable layer)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            v = tab.evaluate(r"""
(() => {
  const t=document.body.innerText||'';
  if (!t.includes('Testing')) return 'loading';
  const cards=[...document.querySelectorAll('[role=button],button,div[tabindex]')]
    .filter(e=>/Manage messaging|ad leads/i.test(e.innerText||''));
  return cards.length ? 'ready' : 'loading';
})()""")
            if v == "ready":
                return True
        except Exception:
            pass
        time.sleep(4)
    return False


def probe() -> dict:
    tab_id = _open_test_tab()
    if not tab_id:
        return {"state": "cdp_down"}
    tab = _tab_by_id(tab_id)
    # our own tab's URL is the session signal — a logged-out console
    # bounces it to business.facebook.com/business/loginpage.
    # Fresh tabs can take 60-90s before Runtime.evaluate answers on
    # this RAM-tight host — tolerate the first eval failing.
    try:
        url = tab.evaluate("location.href") or ""
    except Exception:
        url = ""
    if "loginpage" in url:
        return {"state": "session_lost", "url": url}
    if not _wait_render(tab):
        try:
            url = tab.evaluate("location.href") or ""
        except Exception:
            url = ""
        if "loginpage" in url:
            return {"state": "session_lost", "url": url}
        return {"state": "unknown", "url": url, "detail": "render-timeout"}
    try:
        url = tab.evaluate("location.href") or ""
    except Exception:
        url = ""
    if "loginpage" in url:
        return {"state": "session_lost", "url": url}
    card_results = {}
    for pat in CARDS:
        try:
            card_results[pat] = _expand(tab, pat)
        except Exception as e:
            card_results[pat] = f"err:{e}"
    text = tab.evaluate("document.body.innerText || ''") or ""
    zero = REQUIRED_ZERO_RE.findall(text)
    # 'ready' requires the page actually rendered use-case detail —
    # a bare 'Testing in progress' shell with no counters must NOT
    # false-positive as ready (cards failed to expand, still loading,
    # or Meta changed the layout).
    detail_seen = "API test call" in text or "API call(s) required" in text
    in_progress = text.count("Testing in progress")
    unresolved = any(v not in ("open", "clicked") for v in card_results.values())
    if zero:
        state = "waiting"
    elif not detail_seen or unresolved:
        state = "unknown"  # couldn't read a card — never false-ready
    else:
        state = "ready"
    return {"state": state, "url": url, "required_zero": zero,
            "cards": card_results, "in_progress": in_progress}


def main() -> int:
    try:
        res = probe()
    except Exception as e:
        res = {"state": "error", "detail": str(e)[:200]}

    st = _state()
    print(f"app-review-watch: {res['state']} zero={res.get('required_zero')}",
          flush=True)

    if res["state"] == "ready" and not st.get("ready_alerted"):
        _alert("ops", "Meta App Review 2047300442565813: ALL required test "
               "calls registered — wizard ready to Submit (app "
               "1936126137016578, developers.facebook.com).")
        st["ready_alerted"] = True
        st["unknown_n"] = 0
    elif res["state"] == "unknown":
        st["unknown_n"] = st.get("unknown_n", 0) + 1
        if st["unknown_n"] == 3:
            _alert("ops", "Meta App Review watch: /test page unreadable 3x "
                   "in a row — layout change or cards not expanding "
                   f"(cards={res.get('cards')}). Check manually.")
    else:
        st["unknown_n"] = 0
    if res["state"] == "session_lost" and st.get("last") != "session_lost":
        _alert("ops", "Meta App Review watch: debug-Chrome FB session "
               "logged out — fb_session_heal should recover; counter "
               "checks paused until then.")
    elif res["state"] in ("cdp_down", "error") and \
            st.get("err_at", 0) < time.time() - 6 * 3600:
        _alert("ops", f"Meta App Review watch: probe failed "
               f"({res['state']} {res.get('detail','')}) — CDP relay down?")
        st["err_at"] = time.time()

    st["last"] = res["state"]
    _save(st)
    if "--json" in sys.argv:
        print(json.dumps(res, indent=2)[:2000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
