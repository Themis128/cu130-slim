#!/usr/bin/env python3
"""phone_ac_reset.py — drive the Galaxy S22+ FB/IG app UI over ADB for the
Meta Accounts Center password-recovery lane.

Subcommands:
  state                    foreground package + first text nodes
  texts [--with-bounds]    visible text nodes
  node <substr>            print bounds of nodes whose text contains substr
  tap-text <substr>        tap center of first matching node
  tap-idx <substr> <i>     tap the i-th matching node
  tap <x> <y>              raw tap
  swipe-up                 scroll one screenful
  type <s>                 set text on the focused field (uiautomator2 first,
                           falls back to `input text` with %s escaping)
  key [KEYCODE]            keyevent (default KEYCODE_ENTER)
  back / home
  shot <out.png>           screencap to a local path
  wait-text <substr> [s]   poll until a node containing substr appears

Device resolution: $ADB_SERIAL > first Tailscale 100.x serial > any
network serial > first device (same order as phone-access phone MCP).
"""
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


def pick_serial():
    env = __import__("os").environ.get("ADB_SERIAL")
    if env:
        return env
    out = subprocess.run(["adb", "devices"], capture_output=True,
                         text=True, timeout=15).stdout
    devs = [l.split()[0] for l in out.splitlines()[1:]
            if len(l.split()) == 2 and l.split()[1] == "device"]
    for s in devs:
        if s.startswith("100."):
            return s
    for s in devs:
        if ":" in s:
            return s
    return devs[0] if devs else "192.168.1.77:5555"


DEV = pick_serial()


def adb(*a, raw=False):
    return subprocess.run(["adb", "-s", DEV, *a],
                          capture_output=True, text=not raw, timeout=20)


def dump_xml():
    adb("shell", "uiautomator", "dump", "/sdcard/window_dump.xml")
    return adb("shell", "cat", "/sdcard/window_dump.xml").stdout or ""


def nodes(substr=None):
    """(text, cx, cy, clickable) for every node; filtered to substring
    (case-insensitive) when given. Includes content-desc matches."""
    out = []
    try:
        root = ET.fromstring(dump_xml())
    except ET.ParseError:
        return out
    for n in root.iter("node"):
        t = n.get("text", "") or n.get("content-desc", "") or ""
        if not t.strip():
            continue
        if substr and substr.lower() not in t.lower():
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        out.append((t, (x1 + x2) // 2, (y1 + y2) // 2,
                    n.get("clickable") == "true"))
    return out


def tap_node(substr, idx=0):
    hits = nodes(substr)
    if len(hits) <= idx:
        print(f"NO MATCH {substr!r} ({len(hits)} hits, wanted #{idx})",
              file=sys.stderr)
        for t, *_ in nodes()[:25]:
            print("  " + t, file=sys.stderr)
        return 1
    t, x, y, _ = hits[idx]
    adb("shell", "input", "tap", str(x), str(y))
    print(f"tapped {x},{y}  {t[:60]!r}")
    return 0


def set_text(s):
    try:
        import uiautomator2 as u2
        d = u2.connect(DEV)
        d.set_fastinput_ime(True)
        d.clear_text()
        d.send_keys(s)
        d.set_fastinput_ime(False)
        print("typed via uiautomator2 fastinput")
        return 0
    except Exception:
        adb("shell", "input", "text", s.replace(" ", "%s"))
        print("typed via input text")
        return 0


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        return 2
    cmd, rest = a[0], a[1:]
    if cmd == "state":
        r = adb("shell", "dumpsys", "window").stdout
        m = re.search(r"mCurrentFocus=\S+ (\S+)/(\S+)", r)
        print("focus:", f"{m.group(1)}/{m.group(2)}" if m else "?")
        for t, *_ in nodes()[:15]:
            print("  " + t[:80])
    elif cmd == "texts":
        wb = "--with-bounds" in rest
        for t, x, y, c in nodes():
            print(f"{t[:90]}" + (f"  [{x},{y}]{' clickable' if c else ''}"
                                 if wb else ""))
    elif cmd == "node":
        for t, x, y, c in nodes(rest[0]):
            print(f"[{x},{y}] {'clickable ' if c else ''}{t[:80]}")
    elif cmd == "tap-text":
        return tap_node(rest[0])
    elif cmd == "tap-idx":
        return tap_node(rest[0], int(rest[1]))
    elif cmd == "tap":
        adb("shell", "input", "tap", rest[0], rest[1])
        print(f"tapped {rest[0]},{rest[1]}")
    elif cmd == "swipe-up":
        adb("shell", "input", "swipe", "540", "1800", "540", "600", "300")
    elif cmd == "type":
        return set_text(rest[0])
    elif cmd == "key":
        adb("shell", "input", "keyevent", rest[0] if rest else "KEYCODE_ENTER")
    elif cmd == "back":
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
    elif cmd == "home":
        adb("shell", "input", "keyevent", "KEYCODE_HOME")
    elif cmd == "shot":
        img = adb("exec-out", "screencap", "-p", raw=True).stdout
        open(rest[0], "wb").write(img)
        print(f"saved {len(img)}b -> {rest[0]}")
    elif cmd == "wait-text":
        deadline = time.time() + (float(rest[1]) if len(rest) > 1 else 30)
        while time.time() < deadline:
            if nodes(rest[0]):
                print("found:", rest[0])
                return 0
            time.sleep(2)
        print(f"TIMEOUT waiting for {rest[0]!r}", file=sys.stderr)
        return 1
    else:
        print(f"unknown: {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
