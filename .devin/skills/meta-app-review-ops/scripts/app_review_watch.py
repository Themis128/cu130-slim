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


def _open_test_tab() -> bool:
    """Reuse an existing /test tab, else open one via PUT /json/new."""
    for t in tabs():
        if f"/apps/{APP}/test" in t.get("url", ""):
            return True
    try:
        req = urllib.request.Request(
            f"http://{HOST}/json/new?{urllib.parse.quote(TEST_URL, safe='')}",
            method="PUT")
        urllib.request.urlopen(req, timeout=15)
        return True
    except Exception:
        return False


def _expand(tab: Tab, pattern: str) -> None:
    """Click a use-case card only if it isn't already expanded
    (aria-expanded on the toggle, or its detail block visible below it)."""
    v = tab.evaluate(r"""
(() => {
  const cards=[...document.querySelectorAll('[role=button],button,div[tabindex]')]
    .filter(e=>%s.test(e.innerText||'') && (e.innerText||'').length<120);
  if(!cards.length) return 'no-card';
  const c=cards[0];
  const tog=[c,...c.querySelectorAll('[aria-expanded]')]
    .find(e=>e.getAttribute('aria-expanded')!==null);
  if (tog && tog.getAttribute('aria-expanded')==='true') return 'open';
  c.scrollIntoView({block:'center'});
  const r=c.getBoundingClientRect();
  return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2});
})()
""" % json.dumps(pattern))
    if not v or v in ("open", "no-card"):
        return
    d = json.loads(v)
    for t_ in ("mousePressed", "mouseReleased"):
        tab.cmd("Input.dispatchMouseEvent",
                {"type": t_, "x": d["x"], "y": d["y"],
                 "button": "left", "clickCount": 1})
    time.sleep(2.5)


def probe() -> dict:
    if not _open_test_tab():
        return {"state": "cdp_down"}
    tab = Tab(f"/apps/{APP}/test")
    time.sleep(8)  # SPA render
    url = tab.evaluate("location.href") or ""
    if "loginpage" in url:
        return {"state": "session_lost", "url": url}
    for pat in CARDS:
        try:
            _expand(tab, pat)
        except Exception:
            pass
    text = tab.evaluate("document.body.innerText || ''") or ""
    zero = REQUIRED_ZERO_RE.findall(text)
    return {"state": "waiting" if zero else "ready",
            "url": url, "required_zero": zero}


def main() -> int:
    try:
        res = probe()
    except Exception as e:
        res = {"state": "error", "detail": str(e)[:200]}

    st = _state()
    print(f"app-review-watch: {res['state']} zero={res.get('required_zero')}",
          flush=True)

    if res["state"] == "ready" and st.get("last") != "ready":
        _alert("ops", "Meta App Review 2047300442565813: ALL required test "
               "calls registered — wizard ready to Submit (app "
               "1936126137016578, developers.facebook.com).")
    elif res["state"] == "session_lost" and st.get("last") != "session_lost":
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
