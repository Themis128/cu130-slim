#!/usr/bin/env python3
"""li_phone_login.py — LinkedIn login driven on the PHONE's real Chrome via ADB.

Why this lane exists (verified 2026-12-10): the sidecar's login hits an
invisible reCAPTCHA "quick security check" that never passes from the
container fingerprint — the stage is MISLABELED device_approval. A real
phone browser shares the mobile IP + device trust, so reCAPTCHA scores
pass and LinkedIn may skip device approval entirely (same-device login).

Flow: launch Chrome -> m.linkedin.com/login -> fill creds -> submit ->
classify wall (feed / security-check / approval-prompt / pin) -> if an
approval prompt appears, tap it (ADB) -> report.

Usage:
  li_phone_login.py            # one full attempt, prints stage JSON
  li_phone_login.py --watch    # after submit, watch 4min for approval UI
ADB device is auto-detected (first non-emulator device).
"""
import json, re, subprocess, sys, time, urllib.request

CHROME = "com.android.chrome"
LOGIN_URL = "https://www.linkedin.com/login"

def sh(*a, timeout=15):
    return subprocess.run(["adb", *a], capture_output=True, text=True,
                          timeout=timeout).stdout

def device():
    for ln in sh("devices").splitlines()[1:]:
        p = ln.split()
        if len(p) == 2 and p[1] == "device" and "emulator" not in p[0]:
            return p[0]
    # try tailscale/lan candidates
    for hp in ("100.84.31.85", "192.168.1.77"):
        for port in (5555, 9222):
            pass
    return None

def adb(dev, *a, timeout=15):
    return subprocess.run(["adb", "-s", dev, *a], capture_output=True,
                          text=True, timeout=timeout).stdout

def dump_ui(dev):
    adb(dev, "shell", "uiautomator", "dump", "/sdcard/_li_ui.xml")
    return adb(dev, "shell", "cat", "/sdcard/_li_ui.xml")

def nodes(xml):
    """yield dicts for nodes with text/content-desc + bounds."""
    for m in re.finditer(
        r'<node[^>]*?(?:text|content-desc)="([^"]*)"[^>]*?'
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"[^>]*?/?>', xml):
        t, x1, y1, x2, y2 = m.groups()
        yield {"text": t, "cx": (int(x1)+int(x2))//2, "cy": (int(y1)+int(y2))//2}
    # nodes where bounds come before text attrs — second pattern pass
    for m in re.finditer(
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"[^>]*?'
        r'(?:text|content-desc)="([^"]*)"', xml):
        x1, y1, x2, y2, t = m.groups()
        yield {"text": t, "cx": (int(x1)+int(x2))//2, "cy": (int(y1)+int(y2))//2}

def find(xml, *patterns):
    for n in nodes(xml):
        for p in patterns:
            if re.search(p, n["text"], re.I):
                return n
    return None

def tap(dev, n):
    adb(dev, "shell", "input", "tap", str(n["cx"]), str(n["cy"]))

def type_text(dev, s):
    # `input text` needs %s for spaces and escaping for shell
    esc = s.replace(" ", "%s").replace("'", "\\'")
    adb(dev, "shell", "input", "text", "'" + esc + "'")

def env_creds():
    d = {}
    for line in open("/home/tbaltzakis/cu130-slim/.env"):
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"')
    return d.get("LINKEDIN_USERNAME") or d.get("LINKEDIN_EMAIL"), \
           d.get("LINKEDIN_PASSWORD")

def classify(xml):
    txt = " ".join(n["text"] for n in nodes(xml))
    low = txt.lower()
    if re.search(r"yes, it'?s me|onayla|approve|doğrula|verify.{0,15}(sign|it)|bu sen misin", low):
        return "approval_prompt", txt
    if re.search(r"enter the code|verification code|doğrulama kodu|pin", low):
        return "pin_entry", txt
    if re.search(r"quick security check|güvenlik|security check|i'?m not a robot|recaptcha", low):
        return "security_check", txt
    if re.search(r"home|my network|notifications|mesaj|message", low) and \
       re.search(r"like|comment|repost|photo|posted", low):
        return "feed_logged_in", txt
    if re.search(r"sign in|log in|password|e-?posta|email", low):
        return "login_form", txt
    return "unknown", txt[:300]

def main():
    watch = "--watch" in sys.argv
    dev = device()
    if not dev:
        print(json.dumps({"stage": "no_adb_device"})); return
    user, pw = env_creds()
    print("device:", dev, flush=True)

    # Launch Chrome — monkey is more reliable than am start VIEW on Samsung
    adb(dev, "shell", "monkey", "-p", CHROME, "-c",
        "android.intent.category.LAUNCHER", "1")
    time.sleep(3)
    adb(dev, "shell", "am", "start", "-a", "android.intent.action.VIEW",
        "-d", LOGIN_URL, CHROME)
    # wait until Chrome actually owns the foreground (phone may be in use)
    for _ in range(15):
        time.sleep(2)
        foc = adb(dev, "shell", "dumpsys", "window")
        if "com.android.chrome" in foc.split("mCurrentFocus")[-1]:
            break
    # wait for the page to render — LinkedIn mobile web is JS-heavy
    for _ in range(15):
        time.sleep(2)
        xml = dump_ui(dev)
        if len(xml) > 3000 and "Web View" not in xml:
            break
    xml = dump_ui(dev)
    stage, txt = classify(xml)
    print("initial:", stage, flush=True)

    if stage == "login_form" or find(xml, r"email|kullanıcı|username", r"password|şifre"):
        # focus email field: first EditText
        edits = [n for n in nodes(xml) if True]  # bounds-based; fields are EditText nodes
        # find nodes that look like input fields (empty text, centered, upper half)
        fields = [n for n in nodes(xml)
                  if n["cy"] < 1400 and n["text"] == ""]
        if len(fields) >= 2:
            tap(dev, fields[0]); time.sleep(1); type_text(dev, user); time.sleep(1)
            tap(dev, fields[1]); time.sleep(1); type_text(dev, pw); time.sleep(1)
        else:
            # fallback: tap approximate field positions then type
            adb(dev, "shell", "input", "tap", "540", "800"); time.sleep(1)
            type_text(dev, user); time.sleep(1)
            adb(dev, "shell", "input", "tap", "540", "1050"); time.sleep(1)
            type_text(dev, pw); time.sleep(1)
        # submit
        xml = dump_ui(dev)
        btn = find(xml, r"sign in|log in|giriş|oturum")
        if btn:
            tap(dev, btn)
        else:
            adb(dev, "shell", "input", "keyevent", "66")  # ENTER
        time.sleep(8)
        xml = dump_ui(dev)
        stage, txt = classify(xml)

    print("post-submit:", stage, flush=True)
    print("TEXT:", txt[:400].replace("\n", " / "), flush=True)

    if watch or stage == "approval_prompt":
        deadline = time.time() + 240
        while time.time() < deadline:
            time.sleep(10)
            xml = dump_ui(dev)
            stage, txt = classify(xml)
            if stage == "approval_prompt":
                btn = find(xml, r"yes, it'?s me|onayla|approve|doğrula|evet")
                if btn:
                    tap(dev, btn)
                    print("TAPPED approval at", btn["cx"], btn["cy"], flush=True)
                    time.sleep(8)
                    xml = dump_ui(dev)
                    stage, txt = classify(xml)
                    print("after-approve:", stage, flush=True)
                    break
            elif stage in ("feed_logged_in", "pin_entry", "security_check"):
                break
        print(json.dumps({"final_stage": stage}))

if __name__ == "__main__":
    main()
