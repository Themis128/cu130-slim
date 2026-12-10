#!/usr/bin/env python3
"""li_phone - LinkedIn DM driver over Galaxy S22+ ADB (phone-app lane).

Fallback lane for linkedin-messaging-ops when the browser sidecar (:9225)
is circuit-open / session-dead and the debug Chrome (:9229) is down. Drives
the phone's native LinkedIn app (com.linkedin.android) via uiautomator +
Termux clipboard paste (required for non-ASCII text - `input text` is
ASCII-only and APPENDS at cursor).

Commands:
    status                      phone focus/cover/lock check
    open                        launch LinkedIn app + open Messaging tab
    search <query>              focus message search, type query, list results
    open-thread <name>          tap the Messages-section conversation matching name
    read [n]                    scroll thread to bottom, print last n messages
    send <text|@file>           clipboard-set -> paste -> verify -> Send -> verify
    watch <name> [name...]      poll threads; print ALERT|<name>|<sender>|<body>
                                on new inbound (deduped via state file)
    watch ... --tg              also fire telegram-alert-ops tg_alert.py per alert

Env overrides:
    ADB_SERIAL   device serial (default: first 100.* device, else first device)
    LI_SSH       termux ssh target (default u0_a357@100.84.31.85 -p 8022)
    LI_STATE     watch state file (default ~/.local/state/li-reply-watch/state.json)
    LI_TG_ALERT  tg_alert.py path for --tg
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

PKG = "com.linkedin.android"
SSH_TARGET = "u0_a357@100.84.31.85"
STATE_DEFAULT = Path.home() / ".local/state/li-reply-watch/state.json"
TG_ALERT_DEFAULT = (
    "/home/tbaltzakis/cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py"
)


def adb_serial() -> str:
    import os

    if os.environ.get("ADB_SERIAL"):
        return os.environ["ADB_SERIAL"]
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=15).stdout
    serials = [ln.split()[0] for ln in out.splitlines()[1:] if ln.strip().endswith("device")]
    for s in serials:
        if s.startswith("100."):
            return s
    if not serials:
        raise SystemExit("no adb devices connected")
    return serials[0]


SERIAL = adb_serial()


def sh(args: str, timeout: int = 30) -> str:
    r = subprocess.run(
        ["adb", "-s", SERIAL, "shell", args],
        capture_output=True, text=True, timeout=timeout,
    )
    return r.stdout


def key(code: int | str) -> None:
    sh(f"input keyevent {code}")


def tap(x: int, y: int) -> None:
    sh(f"input tap {x} {y}")


def swipe_up() -> None:
    sh("input swipe 540 1800 540 400 350")


def dump_xml() -> ET.Element:
    for _ in range(3):
        sh("uiautomator dump /sdcard/_ui.xml >/dev/null 2>&1")
        time.sleep(0.6)
        raw = sh("cat /sdcard/_ui.xml", timeout=20)
        try:
            return ET.fromstring(raw)
        except ET.ParseError:
            time.sleep(1)
    raise SystemExit("uiautomator dump failed 3x - screen may be covered/locked")


def nodes(root: ET.Element):
    for n in root.iter("node"):
        yield n


def attr(n, name: str) -> str:
    return n.get(name, "") or ""


def center(bounds: str) -> tuple[int, int] | None:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
    if not m:
        return None
    l, t, r, b = map(int, m.groups())
    return ((l + r) // 2, (t + b) // 2)


def find(root: ET.Element, *, rid: str | None = None, text: str | None = None,
         desc: str | None = None, cls: str | None = None):
    """Yield (node, center) matching ALL given predicates (substring match)."""
    for n in nodes(root):
        if rid and not attr(n, "resource-id").endswith(rid):
            continue
        if text and text.lower() not in attr(n, "text").lower():
            continue
        if desc and desc.lower() not in attr(n, "content-desc").lower():
            continue
        if cls and cls not in attr(n, "class"):
            continue
        c = center(attr(n, "bounds"))
        if c:
            yield n, c


def tap_node(root: ET.Element, **kw) -> bool:
    for _, c in find(root, **kw):
        tap(*c)
        return True
    return False


def type_text(s: str) -> None:
    sh("input text " + s.replace(" ", "%s"))


def clipboard_set(text: str) -> None:
    """Set phone clipboard via Termux over tailnet ssh (stdin -> file -> clipboard)."""
    import os
    target = os.environ.get("LI_SSH", SSH_TARGET)
    host = target.split("@")[-1]
    user = target.split("@")[0] if "@" in target else "u0_a357"
    port = "8022"
    if ":" in host:
        host, port = host.rsplit(":", 1)
    subprocess.run(
        ["ssh", "-p", port, f"{user}@{host}", "cat > /data/data/com.termux/files/home/.clip.txt"],
        input=text, text=True, timeout=30, check=True,
    )
    subprocess.run(
        ["ssh", "-p", port, f"{user}@{host}",
         'termux-clipboard-set "$(cat /data/data/com.termux/files/home/.clip.txt)"'],
        timeout=30, check=True, capture_output=True,
    )


def clear_field() -> None:
    """Clear focused EditText: home + forward-delete x90 in ONE adb call."""
    sh("input keyevent 122; for i in $(seq 90); do input keyevent 112; done", timeout=120)


class BusyError(Exception):
    """Phone is locked, covered, or a user app holds focus - do not hijack."""


def focus_check() -> str:
    out = sh("dumpsys window | grep mCurrentFocus", timeout=15)
    return out.strip()


def focus_state() -> str:
    """'linkedin' | 'idle' (launcher/systemui) | 'busy' (user app) | 'locked'."""
    f = focus_check()
    if "CoverHome" in f or "keyguard" in f.lower() or "Keyguard" in f:
        return "locked"
    if "linkedin" in f:
        return "linkedin"
    if "notificationshade" in f.lower() or "quicksettings" in f.lower():
        return "busy"  # user pulled down shade/quick settings
    if "launcher" in f or "systemui" in f:
        return "idle"
    return "busy"


def cmd_status(_a):
    root = dump_xml()
    print("focus:", focus_check())
    acts = subprocess.run(
        ["adb", "-s", SERIAL, "shell", "dumpsys activity activities | grep -m2 ResumedActivity"],
        capture_output=True, text=True, timeout=15,
    ).stdout.strip()
    print(acts)
    print("nodes:", sum(1 for _ in nodes(root)))


def cmd_open(_a):
    root = ensure_search(dump_xml())
    ok = any(True for _ in find(root, rid="toolbar_edit_te")) or \
         any(True for _ in find(root, rid="pill_inbox_search_box"))
    print("messaging surface ready" if ok else "WARN: unexpected surface", file=sys.stderr if not ok else sys.stdout)


def ensure_search(root: ET.Element | None = None) -> ET.Element:
    """Normalize to the message-search screen; survives app restarts,
    WebViewerActivity deep-links, launcher, and foreign-app focus theft."""
    root = dump_xml() if root is None else root
    for _ in range(6):
        if any(True for _ in find(root, rid="toolbar_edit_te")):
            return root
        if tap_node(root, rid="pill_inbox_search_box") or tap_node(root, desc="Search messages"):
            time.sleep(2.5)
            return dump_xml()
        if any(True for _ in find(root, rid="messaging_toolbar_title")):
            key(4)  # inside a conversation -> back to results/list
            time.sleep(1.5)
            root = dump_xml()
            continue
        if tap_node(root, rid="home_messaging") or tap_node(root, desc="messaging"):
            time.sleep(3)
            root = dump_xml()
            continue
        state = focus_state()
        if state == "busy":
            raise BusyError(f"user app has focus: {focus_check()[:100]}")
        if state == "locked":
            raise BusyError("phone locked or cover closed")
        if state == "linkedin":
            key(4)  # unknown LinkedIn surface (webviewer etc.) -> back out
            time.sleep(2)
        else:
            # idle (launcher/systemui) -> safe to relaunch LinkedIn
            sh(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
            time.sleep(7)
        root = dump_xml()
    return root


def do_search(root: ET.Element, query: str) -> ET.Element:
    """Ensure search screen, clear stale query, type `query`, return results dump."""
    root = ensure_search(root)
    field = next(iter(find(root, rid="toolbar_edit_te")), None)
    if field and attr(field[0], "text"):
        tap_node(root, rid="clear_b") or tap_node(root, desc="Clear search field")
        time.sleep(1)
        root = dump_xml()
        field = next(iter(find(root, rid="toolbar_edit_te")), None)
    if field:
        tap(*field[1])
    else:
        tap_node(root, rid="pill_inbox_search_box") or tap_node(root, desc="Search messages")
        time.sleep(2.5)
        root = dump_xml()
        field = next(iter(find(root, rid="toolbar_edit_te")), None)
        if field:
            tap(*field[1])
    time.sleep(0.8)
    type_text(query)
    time.sleep(3)
    return dump_xml()


def cmd_search(a):
    root = do_search(dump_xml(), a.query)
    for n, c in find(root, rid="people_result_name"):
        print("PERSON:", attr(n, "text"))
    for n, c in find(root, rid="title"):
        print("MSG:", attr(n, "text"))
    for n, _ in find(root, rid="messaging_conversation_timestamp"):
        print("  @", attr(n, "text"))


def cmd_open_thread(a):
    root = do_search(dump_xml(), a.name)
    # tap the Messages-section conversation whose desc contains the name
    hits = [c for n, c in find(root, rid="messaging_conversation_list_item_container")
            if a.name.lower() in attr(n, "content-desc").lower()]
    if not hits:
        # fall back: title text match inside results
        hits = [c for n, c in find(root, rid="title")
                if a.name.lower() in attr(n, "text").lower()]
    if not hits:
        raise SystemExit(f"thread not found for '{a.name}'")
    tap(*hits[0])
    time.sleep(3)
    print("opened:", a.name)


def parse_messages(root: ET.Element):
    """Return list of dicts {sender, time, body} in document order."""
    msgs = []
    cur_sender, cur_time = "", ""
    for n in nodes(root):
        rid = attr(n, "resource-id")
        if rid.endswith("sender_name"):
            cur_sender = attr(n, "text")
        elif rid.endswith("messaging_header_time"):
            cur_time = attr(n, "text")
        elif rid.endswith("/body") or rid.endswith(":id/body"):
            body = html.unescape(attr(n, "text"))
            if body.strip():
                msgs.append({"sender": cur_sender, "time": cur_time, "body": body})
    return msgs


def cmd_read(a):
    n_scroll = a.scroll
    for _ in range(n_scroll):
        swipe_up()
        time.sleep(0.8)
    root = dump_xml()
    msgs = parse_messages(root)
    for m in msgs[-(a.n or 15):]:
        print(f"[{m['time']}] {m['sender']}: {m['body'][:500]}")
    if not msgs:
        print("(no messages on screen - scroll may be needed)", file=sys.stderr)


def cmd_send(a):
    text = Path(a.text[1:]).read_text() if a.text.startswith("@") else a.text
    text = text.strip()
    if not text:
        raise SystemExit("empty message")
    root = dump_xml()
    # ensure composer exists (we should be inside a thread)
    if not any(True for _ in find(root, rid="keyboard_text_input_container")):
        raise SystemExit("not in a thread - open-thread first")
    clipboard_set(text)
    tap_node(root, rid="keyboard_text_input_container")
    time.sleep(1)
    key(279)  # KEYCODE_PASTE
    time.sleep(1.5)
    root = dump_xml()
    field = next(iter(find(root, rid="keyboard_text_input_container")), None)
    ftext = attr(field[0], "text") if field else ""
    # clipboard can be clobbered by alert daemons - verify before sending
    if not ftext.strip():
        raise SystemExit("paste failed - field empty")
    if text[:30] not in ftext:
        clear_field()
        time.sleep(0.5)
        key(279)
        time.sleep(1.5)
        root = dump_xml()
        field = next(iter(find(root, rid="keyboard_text_input_container")), None)
        ftext = attr(field[0], "text") if field else ""
        if text[:30] not in ftext:
            raise SystemExit(f"field content mismatch after repaste: {ftext[:120]!r} - NOT SENT")
    # tap Send
    if not tap_node(root, desc="Send"):
        key(66)  # ENTER fallback
        time.sleep(1)
    time.sleep(3)
    root = dump_xml()
    msgs = parse_messages(root)
    last = msgs[-1]["body"] if msgs else ""
    ok = text[:30] in last or any(text[:30] in m["body"] for m in msgs[-3:])
    print("SENT" if ok else "WARN: send unverified", "-", last[:120])
    if not ok:
        sys.exit(2)


def state_load() -> dict:
    try:
        return json.loads(STATE_DEFAULT.read_text())
    except Exception:
        return {}


def state_save(st: dict) -> None:
    STATE_DEFAULT.parent.mkdir(parents=True, exist_ok=True)
    STATE_DEFAULT.write_text(json.dumps(st, indent=1))


def tg_alert(msg: str) -> None:
    import os
    tool = os.environ.get("LI_TG_ALERT", TG_ALERT_DEFAULT)
    subprocess.run([sys.executable, tool, "P2", msg], timeout=60,
                   capture_output=True)


def cmd_watch(a):
    st = state_load()
    alerts = []
    for name in a.names:
        try:
            root = do_search(dump_xml(), name)
            if focus_state() != "linkedin":
                raise BusyError(f"focus stolen during search: {focus_check()[:100]}")
            hits = [c for n, c in find(root, rid="messaging_conversation_list_item_container")
                    if name.lower() in attr(n, "content-desc").lower()]
            if not hits:
                print(f"SKIP|{name}|thread not found")
                continue
            tap(*hits[0])
            time.sleep(3)
            for _ in range(a.scroll):
                swipe_up()
                time.sleep(0.7)
            if focus_state() != "linkedin":
                raise BusyError(f"focus stolen while reading thread: {focus_check()[:100]}")
            root = dump_xml()
            msgs = parse_messages(root)
            if not msgs:
                print(f"SKIP|{name}|no messages parsed")
                continue
            last = msgs[-1]
            sender = last["sender"]
            if "Themistoklis" in sender:
                print(f"OK|{name}|last message is ours")
                continue
            if not sender:
                print(f"SKIP|{name}|last message has unknown sender")
                continue
            inbound = last
            sig = f"{inbound['sender']}|{inbound['body'][:80]}|{inbound['time']}"
            if st.get(name) == sig:
                print(f"OK|{name}|already alerted")
                continue
            st[name] = sig
            state_save(st)
            line = f"ALERT|{name}|{inbound['sender']}|{inbound['body'][:200]}"
            print(line)
            alerts.append(line)
        except BusyError as e:
            print(f"SKIP|{name}|{e}")
        except Exception as e:
            print(f"ERR|{name}|{e}")
    if a.tg:
        for line in alerts:
            _, name, sender, body = line.split("|", 3)
            tg_alert(f"LinkedIn reply from {name} ({sender}): {body}")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("open")
    s = sub.add_parser("search"); s.add_argument("query")
    t = sub.add_parser("open-thread"); t.add_argument("name")
    r = sub.add_parser("read")
    r.add_argument("-n", type=int, default=15)
    r.add_argument("--scroll", type=int, default=8)
    s2 = sub.add_parser("send"); s2.add_argument("text", help="message text or @/path/file")
    w = sub.add_parser("watch")
    w.add_argument("names", nargs="+")
    w.add_argument("--scroll", type=int, default=8)
    w.add_argument("--tg", action="store_true", help="send telegram alert per new reply")
    a = p.parse_args()
    {"status": cmd_status, "open": cmd_open, "search": cmd_search,
     "open-thread": cmd_open_thread, "read": cmd_read, "send": cmd_send,
     "watch": cmd_watch}[a.cmd](a)


if __name__ == "__main__":
    main()
