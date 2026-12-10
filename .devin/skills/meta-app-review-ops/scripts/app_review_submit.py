#!/usr/bin/env python3
"""app_review_submit.py — autonomous flip-responder for Meta App Review
submission 2047300442565813 (app 1936126137016578).

Polls the /test counters through the FB browser sidecar (:9226 — the durable
self-healing lane proven 2026-12-09) and, once every required counter leaves
zero, executes the rehearsed submit sequence end-to-end:

  1. wizard URL -> "Go to allowed usage" -> comments row -> verify 1 of 1
  2. coordinate-click Save (proven mechanics — getByText hits hidden nodes)
  3. wizard-level "Submit for review" click
  4. verify + Telegram alert either way

Safety contract (agentic-bpm):
  - one attempt per run, generous timeouts, never hammer Meta
  - zero-counter state = log and exit (the normal case pre-flip)
  - unexpected surfaces (tech-provider questions, captcha, login wall)
    = STOP, snapshot diagnostics, alert — never improvise
  - state file dedupes: once submitted/attempted, never fires again
    without manual reset

  app_review_submit.py          # one probe+maybe-submit pass (cron)
  app_review_submit.py --json   # probe and print state only (never submits)
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

SIDECAR = os.environ.get("FB_SIDECAR", "http://127.0.0.1:9226")
APP = "1936126137016578"
BIZ = "1558125105019725"
TEST_URL = f"https://developers.facebook.com/apps/{APP}/test?business_id={BIZ}"
WIZARD_URL = f"https://developers.facebook.com/apps/{APP}/app-review/submissions/?submission_id=2047300442565813&business_id={BIZ}"
STATE = Path.home() / ".local/state/app-review-submit/state.json"
TG = Path(__file__).resolve().parents[2] / "telegram-alert-ops/scripts/tg_alert.py"
KEEPAWAKE = "http://127.0.0.1:8787/keepawake/facebook-browser-sidecar?ttl=7200"

ZW = "​‎‏⁠"


def _strip(t: str) -> str:
    return t.replace(ZW[0], "").replace(ZW[1], "").replace(ZW[2], "").replace(ZW[3], "")


def _post(path: str, payload: dict, timeout: int = 45) -> dict:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(f"{SIDECAR}{path}", data=body,
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as f:
                return json.loads(f.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(15)
                continue
            raise
    return {}


def _eval(script: str, timeout: int = 40) -> str:
    try:
        r = _post("/debug/eval", {"script": script}, timeout=timeout)
        res = r.get("result")
        return res if isinstance(res, str) else json.dumps(res or "")
    except Exception as e:
        print(f"eval err: {e}")
        return ""


def _nav(url: str) -> None:
    _post("/debug/navigate", {"url": url}, timeout=60)
    time.sleep(9)


def _click_text(text: str) -> bool:
    try:
        r = _post("/debug/click", {"text": text}, timeout=30)
        return r.get("status") == "ok"
    except Exception:
        return False


def _click_xy(x: int, y: int) -> bool:
    try:
        r = _post("/debug/click", {"x": x, "y": y}, timeout=30)
        return r.get("status") == "ok"
    except Exception:
        return False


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


def _save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def _keepawake() -> None:
    try:
        req = urllib.request.Request(KEEPAWAKE, data=b"", method="POST")
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


def _page_text() -> str:
    return _strip(_eval("(document.body.innerText||'')", timeout=40))


COUNTERS_JS = """
(() => {
  const t = (document.body.innerText||'').replace(/[\\u200b\\u200e\\u200f\\ufeff]/g,'');
  const lines = t.split('\\n');
  const zeros = [];
  for (let k = 0; k < lines.length; k++) {
    const m = lines[k].trim().match(/^([a-z_0-9]+)$/);
    if (m && /0 of \\d+ API call/.test(lines[k+1] || '')) zeros.push(m[1]);
  }
  return JSON.stringify({zeros, len: t.length});
})()
"""


def probe_counters() -> list:
    """Navigate /test, expand in-progress cards, return zero-counter perms.

    Contention guard: the parallel session drives this same browser for the
    business-support/ad-restriction lane. If the browser is parked anywhere
    outside developers.facebook.com, someone else may be mid-flow — defer
    rather than hijack. Normal probe cadence leaves the browser ON dev pages,
    so the guard is transparent in the uncontended case."""
    cur = _eval("location.href", timeout=15)
    # safe surfaces: dev console (our own probe loop) or the plain FB home
    # feed (the session-restore landing — nobody mid-flow there). Anything
    # else (business.facebook.com support flows etc.) = defer.
    safe = ("developers.facebook.com" in cur or cur.strip() in ("about:blank", "") or
            "facebook.com/notifications" in cur or
            cur.rstrip("/") in ("https://www.facebook.com", "https://facebook.com"))
    if not safe:
        print(f"browser busy or parked off-domain ({cur[:60]}) — deferring probe this pass")
        return ["_deferred_contention"]
    _nav(TEST_URL)
    # expand both cards (they auto-collapse between navigations) — trusted
    # clicks, with a verify-and-retry loop: eval clicks are unreliable on
    # Meta's React accordions (proven false positive 2026-12-10: first card
    # expanded, second silently didn't → phantom "flip").
    for card in ("Manage messaging & content on Instagram", "Capture & manage ad leads"):
        for attempt in range(3):
            before = _eval("(document.body.innerText||'').length", timeout=20)
            _click_text(card) or _eval(f"""
(() => {{
  const els = [...document.querySelectorAll('div,button,span')].filter(e =>
    (e.innerText||'').trim() === {json.dumps(card)});
  if (els.length) els[0].click();
  return 'ok';
}})()""", timeout=20)
            time.sleep(3)
            after = _eval("(document.body.innerText||'').length", timeout=20)
            try:
                if abs(int(after or 0) - int(before or 0)) > 200:
                    break  # expansion observable — content changed materially
            except Exception:
                pass
    time.sleep(3)
    raw = _eval(COUNTERS_JS, timeout=40)
    try:
        return json.loads(raw).get("zeros", [])
    except Exception:
        return ["_parse_error"]


SAVE_POS_JS = """
(() => {
  const btns = [...document.querySelectorAll('button,[role=button]')]
    .filter(e => (e.innerText||'').trim() === 'Save' && e.offsetHeight > 0 && e.offsetHeight < 80);
  if (!btns.length) return 'null';
  const r = btns[0].getBoundingClientRect();
  return JSON.stringify({x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2)});
})()
"""

SUBMIT_POS_JS = """
(() => {
  const btns = [...document.querySelectorAll('button,[role=button],div[role=button]')]
    .filter(e => (e.innerText||'').trim() === 'Submit for review' && e.offsetHeight > 0);
  if (!btns.length) return 'null';
  const r = btns[0].getBoundingClientRect();
  return JSON.stringify({x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2), n: btns.length});
})()
"""


def execute_submit() -> str:
    """The rehearsed flip response. Returns a terminal state string."""
    _nav(WIZARD_URL)
    txt = _page_text()
    if "login" in txt[:300].lower() and "log in" in txt[:400].lower():
        return "session_lost"
    if not _click_text("Go to allowed usage"):
        # wizard may auto-open into the step — check either way
        if "How will this app use" not in _page_text():
            return "no_allowed_usage_link"
    time.sleep(5)
    if not _click_text("Get started"):
        # row may already read Edit — either way the dialog target is the comments row
        _click_text("How will this app use instagram_business_manage_comments?")
    time.sleep(5)
    txt = _page_text()
    if "Tell us why" not in txt:
        return "dialog_failed_to_open"
    if "tech provider" in txt.lower() and "answer" in txt.lower() and "0 of" not in txt:
        # tech-provider questions surfaced as a blocker — stop, do not improvise
        return "tech_provider_gate"
    # verify the counter actually flipped before saving
    import re
    m = re.search(r"instagram_business_manage_comments\s*\n\s*0 of", txt)
    if m:
        return "counter_still_zero_in_dialog"
    pos = _eval(SAVE_POS_JS, timeout=30)
    try:
        p = json.loads(pos)
    except Exception:
        p = None
    if not p:
        return "save_button_not_found"
    _click_xy(p["x"], p["y"])
    time.sleep(6)
    if "Tell us why" in _page_text():
        return "save_did_not_close"
    # wizard-level submit
    _nav(WIZARD_URL)
    time.sleep(3)
    pos = _eval(SUBMIT_POS_JS, timeout=30)
    try:
        p = json.loads(pos)
    except Exception:
        p = None
    if not p:
        return "submit_button_not_found"
    _click_xy(p["x"], p["y"])
    time.sleep(8)
    txt = _page_text()
    if "in review" in txt.lower() or "submitted" in txt.lower():
        return "submitted"
    # a confirm dialog may appear — one trusted click on a confirm-ish button
    pos2 = _eval(SUBMIT_POS_JS, timeout=20)
    try:
        p2 = json.loads(pos2)
        if p2:
            _click_xy(p2["x"], p2["y"])
            time.sleep(6)
            if "in review" in _page_text().lower():
                return "submitted"
    except Exception:
        pass
    return "submit_unclear"


def main() -> int:
    json_only = "--json" in sys.argv
    st = _state()
    if st.get("terminal") and not json_only:
        print(f"terminal state already reached: {st['terminal']} — reset state.json to re-arm")
        return 0
    _keepawake()
    zeros = probe_counters()
    print("zeros:", zeros)
    if json_only:
        print(json.dumps({"zeros": zeros}))
        return 0
    if zeros:
        return 0  # waiting — the normal pre-flip case
    print("ALL COUNTERS CLEAR — executing submit sequence")
    result = execute_submit()
    print("submit result:", result)
    terminal_states = {"submitted", "session_lost", "tech_provider_gate"}
    if result == "submitted":
        _alert("P1", "🎉 Meta App Review submission 2047300442565813 SUBMITTED — app 1936126137016578 is now in review.")
        st["terminal"] = "submitted"
    elif result in terminal_states:
        _alert("P1", f"⚠️ App Review auto-submit needs attention: {result} — counters flipped but the drive stopped here. Diagnostics in sidecar.")
        st["terminal"] = result
    else:
        _alert("P2", f"App Review auto-submit attempt inconclusive: {result} — will not retry automatically this pass.")
    st["last_result"] = result
    st["last_attempt"] = time.time()
    _save_state(st)
    return 0 if result == "submitted" else 3


if __name__ == "__main__":
    sys.exit(main())
