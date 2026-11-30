#!/usr/bin/env python3
"""fb_afad_approve.py — close Meta's afad number-match loop end to end.

When a facebook-browser-sidecar (:9226) login lands on the
auth_platform/afad gate ("Open the notification on your other device,
then tap NN"), the approval card lives on the PHONE's FB app. This
drives the whole circuit:

  1. read the expected number NN off the sidecar page
     (debug/page-text via docker exec + node fetch — the sidecar port
     is compose-internal)
  2. find the newest FB approve_from_another_device push on the phone
     (dumpsys notification; both use_case=two_factor and
     use_case=login_challenges)
  3. open it (fb:// deep link, shade-tap fallback), verify the card
     shows our infra device string (linux/wsl/chrome/edge/docker)
  4. tap the node whose text == NN
  5. poll /session/validate until logged_in

Safety: refuses when the device string is not allowlisted or the card
offers no matching number (stale card for an older attempt — retried
on next call while the afad page still waits).

Usage:
  fb_afad_approve.py            # one shot — needs an afad page waiting
  fb_afad_approve.py --wait 600 # wait up to N s for the gate to appear
"""
import json
import os
import re
import subprocess
import sys
import time

SIDECAR_CONTAINER = os.environ.get(
    "FB_SIDECAR_CONTAINER", "facebook-browser-sidecar")
ADB_EXE = "/mnt/c/Users/tbaltzakis/AppData/Local/Android/Sdk/platform-tools/adb.exe"
LINUX_ADB = os.path.expanduser("~/.local/platform-tools/adb")
MAX_PUSH_AGE_S = 600
ALLOW_RE = re.compile(r"linux|wsl|windows|chrome|edge|docker", re.I)
TG = os.path.expanduser(
    "~/cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py")

ADB = os.environ.get("ADB") or (
    LINUX_ADB if os.path.exists(LINUX_ADB) else ADB_EXE)


def pick_serial():
    env = os.environ.get("ADB_SERIAL")
    if env:
        return env
    try:
        out = subprocess.run([ADB, "devices"], capture_output=True,
                             text=True, timeout=15).stdout
        devs = [l.split()[0] for l in out.splitlines()[1:]
                if len(l.split()) == 2 and l.split()[1] == "device"]
        for s in devs:
            if s.startswith("100."):
                return s
        for s in devs:
            if ":" in s:
                return s
        return devs[0] if devs else ""
    except Exception:
        return ""


SER = pick_serial()


def sh(*args, timeout=30):
    return subprocess.run([ADB, "-s", SER, *args],
                          capture_output=True, text=True,
                          timeout=timeout).stdout


def tg(text):
    try:
        subprocess.run(["python3", TG, "ops", f"fb-afad-approve: {text}"],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def sidecar(path, payload=None, timeout=60):
    js = ("let d='';process.stdin.on('data',c=>d+=c).on('end',async()=>{"
          "const r=JSON.parse(d);"
          "const res=await fetch('http://localhost:9226'+r.path,{"
          "method:r.method,headers:{'Content-Type':'application/json'},"
          "body:r.body?JSON.stringify(r.body):undefined});"
          "process.stdout.write(await res.text());})")
    req = json.dumps({"path": path,
                      "method": "POST" if payload is not None else "GET",
                      "body": payload})
    try:
        out = subprocess.run(
            ["docker", "exec", "-i", SIDECAR_CONTAINER, "node", "-e", js],
            input=req, capture_output=True, text=True, timeout=timeout)
        if out.returncode != 0:
            return {}
        return json.loads(out.stdout or "{}")
    except Exception:
        return {}


def expected_number():
    """Digits the afad page asks to match, or '' when not on the gate."""
    text = sidecar("/debug/page-text", timeout=40).get("text", "")
    m = re.search(r"then tap (\d+) to verify", text)
    return m.group(1) if m else ""


def dump_ui():
    sh("shell", "uiautomator dump", timeout=45)
    return sh("shell", "cat /sdcard/window_dump.xml", timeout=30)


def node_xy(node):
    b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', node)
    if not b:
        return None
    x1, y1, x2, y2 = map(int, b.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def find_pushes():
    """[(approval_id, epoch, use_case)] newest first."""
    out = sh("shell", "dumpsys notification --noredact", timeout=45)
    found = {}
    for m in re.finditer(
            r"approval_id=(\d+)&use_case=(two_factor|login_challenges)",
            out):
        aid, uc = m.group(1), m.group(2)
        seg = out[max(0, m.start() - 3000):m.start()]
        ts = re.findall(r'"time":(\d{10})', seg)
        found[aid] = (int(ts[-1]) if ts else int(time.time()), uc)
    return sorted(((a, t, u) for a, (t, u) in found.items()),
                  key=lambda kv: -kv[1])


def card_device_text(xml):
    texts = re.findall(r'(?:text|content-desc)="([^"]{2,120})"', xml)
    for t in texts:
        if re.search(r"attempt from|log ?in from|login on", t, re.I):
            return t
    return ""


def open_card(aid, uc):
    for attempt in range(2):
        if attempt:
            sh("shell", "input", "keyevent", "KEYCODE_HOME", timeout=15)
            time.sleep(2)
        sh("shell", "am", "start", "-a", "android.intent.action.VIEW",
           "-d", f"fb://approve_from_another_device/open?approval_id={aid}&use_case={uc}",
           "com.facebook.katana", timeout=20)
        time.sleep(6)
        xml = dump_ui()
        if re.search(r"trying to log ?in|tap the number|is this you",
                     xml, re.I):
            return xml
    # shade fallback — tap the katana approval notification body
    sh("shell", "cmd", "statusbar", "expand-notifications", timeout=15)
    time.sleep(2)
    xml = dump_ui()
    m = re.search(r'text="[^"]*trying to log ?in[^"]*"[^>]*'
                  r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
    if m:
        x1, y1, x2, y2 = map(int, m.groups())
        sh("shell", "input", "tap", str((x1 + x2) // 2),
           str((y1 + y2) // 2), timeout=15)
        time.sleep(6)
        xml = dump_ui()
    return xml


def approve_number(expected, aid, uc):
    xml = open_card(aid, uc)
    if "tap the number" not in xml.lower():
        if re.search(r"trying to log ?in|is this you", xml, re.I):
            # yes/no variant — let phone_fb_approve handle it
            return "not-number-match"
        return "no-card"
    dev = card_device_text(xml)
    if dev and not ALLOW_RE.search(dev):
        return f"refused:not-allowlisted:{dev[:60]}"
    offered, xy = [], None
    for m in re.finditer(r'<node[^>]*text="(\d{1,3})"[^>]*>', xml):
        offered.append(m.group(1))
        if m.group(1) == expected:
            xy = node_xy(m.group(0))
    if not xy:
        return f"no-match(exp={expected} offered={'/'.join(offered)})"
    sh("shell", "input", "tap", str(xy[0]), str(xy[1]), timeout=15)
    time.sleep(4)
    return "tapped"


def main():
    wait = 0
    if "--wait" in sys.argv:
        i = sys.argv.index("--wait")
        wait = int(sys.argv[i + 1])
    deadline = time.time() + wait
    while True:
        exp = expected_number()
        if exp:
            break
        if time.time() >= deadline:
            print("no afad number-match gate waiting")
            return 2
        time.sleep(10)
    print(f"afad expects: {exp}")
    for aid, ts, uc in find_pushes():
        if time.time() - ts > MAX_PUSH_AGE_S:
            continue
        res = approve_number(exp, aid, uc)
        print(f"aid={aid} uc={uc} -> {res}")
        if res == "tapped":
            for _ in range(12):
                time.sleep(5)
                if sidecar("/session/validate", timeout=40).get("logged_in"):
                    tg(f"APPROVED afad number-match aid={aid}")
                    print("session restored")
                    return 0
            return 1
    print("no usable push")
    return 1


if __name__ == "__main__":
    sys.exit(main())
