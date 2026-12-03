"""Log into instagram.com on phone Chrome via CDP. SMS-2FA via Termux."""
import json, subprocess, sys, time, urllib.request

sys.path.insert(0, ".")
from phone_cdp import Tab, tabs, new_tab, _get, adb

def shot_text(tab):
    return tab.evaluate("document.body ? document.body.innerText.slice(0,600) : ''") or ""

def poll_url(substr, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        for t in tabs():
            if substr in t.get("url",""):
                return t
        time.sleep(1)
    return None

def open_tab(url):
    new_tab(url)
    t = poll_url("instagram.com", 15)
    if not t:
        sys.exit("no instagram tab appeared")
    return Tab(t["webSocketDebuggerUrl"])

def fill(tab, sel, val):
    esc = json.dumps(val)
    return tab.evaluate(
        "(()=>{const el=document.querySelector(%s);if(!el)return 'missing';"
        "const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;"
        "el.focus();s.call(el,%s);el.dispatchEvent(new Event('input',{bubbles:true}));return 'ok'})()"
        % (json.dumps(sel), esc))

def main():
    user, pw = sys.argv[1], sys.argv[2]
    tab = open_tab("https://www.instagram.com/accounts/login/")
    time.sleep(4)
    print("[fill]", fill(tab, "input[name='username']", user), fill(tab, "input[name='password']", pw))
    # focus password field, real Enter keyevent submits Bloks form
    tab.evaluate("document.querySelector(\"input[name='password']\")?.focus(); 'ok'")
    adb("shell", "input", "keyevent", "66")
    time.sleep(6)
    for i in range(24):
        ts = [t for t in tabs() if "instagram.com" in t.get("url","")]
        if not ts:
            time.sleep(2); continue
        cur = ts[0]
        url = cur["url"]
        try:
            tab2 = Tab(cur["webSocketDebuggerUrl"])
            txt = shot_text(tab2)
        except Exception as e:
            print("[poll] eval fail", e); time.sleep(2); continue
        print(f"[poll {i}] {url[:90]} | {txt[:160].strip()[:140]}")
        low = txt.lower()
        if "two-factor" in low or "verification code" in low or "enter the code" in low or "security code" in low:
            print("2FA-DETECTED")
            return cur
        if "incorrect" in low or "wrong password" in low:
            print("BAD-PASSWORD"); sys.exit(4)
        if "instagram.com/?" in url or url.rstrip("/").endswith("instagram.com") or "?deoia" in url:
            print("LOGGED-IN")
            sys.exit(0)
        if "/challenge" in url or "suspicious" in low or "unusual" in low:
            print("CHALLENGE-PAGE")
            return cur
        time.sleep(3)
    print("TIMEOUT"); sys.exit(5)

if __name__ == "__main__":
    main()
