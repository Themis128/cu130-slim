"""Drive the IG 'Get code' recovery lane: fill contact info, tap Continue,
poll SMS via termux, fill code. Run after tapping into the recovery flow."""
import json, subprocess, sys, time
import phone_ig_cdp as ig

def fill_first_input(tab, value):
    return tab.eval(
        "(()=>{const el=document.querySelector('input');"
        "if(!el)return 'no-input';"
        "const s=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el),'value').set;"
        "el.focus();s.call(el,%s);el.dispatchEvent(new Event('input',{bubbles:true}));"
        "return 'ok:'+el.value.length;})()" % json.dumps(value))

def state(tab):
    return tab.eval("location.href+' || '+(document.body?document.body.innerText.slice(0,300):'x')")

def sms_codes(since_min=10):
    """Read recent Instagram codes from the phone SMS inbox via termux ssh."""
    try:
        out = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=no",
             "-p", "8022", "100.84.31.85",
             "termux-sms-list -l 30 -t inbox"],
            capture_output=True, text=True, timeout=20).stdout
        msgs = json.loads(out) if out.strip() else []
    except Exception as e:
        return []
    import re
    hits = []
    now = time.time()
    for m in msgs:
        body = m.get("body", "")
        sender = m.get("address", "")
        if "instagram" not in (sender + body).lower():
            continue
        mm = re.search(r"\b(\d{6})\b", body)
        if mm:
            hits.append((m.get("received", ""), mm.group(1), body[:80]))
    return hits

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "drive"
    if mode == "fill-contact":
        contact = sys.argv[2]
        t = ig.live_tab("instagram.com")
        if not t:
            sys.exit("no ig tab")
        tab = ig.Tab(t)
        print("fill:", fill_first_input(tab, contact))
        time.sleep(1)
        print("continue:", tab.tap_text("Continue"))
        time.sleep(6)
        print(state(tab))
    elif mode == "poll-sms":
        print(json.dumps(sms_codes(), indent=1)[:600])
    elif mode == "fill-code":
        code = sys.argv[2]
        t = ig.live_tab("instagram.com")
        tab = ig.Tab(t)
        print("fill:", fill_first_input(tab, code))
        time.sleep(1)
        for lbl in ("Continue", "Confirm", "Next", "Log in"):
            if tab.tap_text(lbl):
                print("tapped:", lbl); break
        time.sleep(7)
        print(state(tab))
    elif mode == "state":
        t = ig.live_tab("instagram.com")
        if t:
            print(state(ig.Tab(t)))
        else:
            print("no ig tab; threads tabs:",
                  [x["url"][:70] for x in ig.tabs() if x.get("type") == "page"])

if __name__ == "__main__":
    main()
