#!/usr/bin/env python3
"""tiktok_profile_edit.py — drive TikTok profile editing on the S22+ over ADB.

UI variants handled (verified 2026-11-30, TikTok business profile @cloudless.gr):

  OLD consumer UI : Edit profile has an explicit "Website" field row -> fills it.
  CURRENT biz UI  : fields are photo/header/Name/Username/Bio + an "Others"
                    section of clickable link rows (TikTok Studio, Business
                    Suite). NO "Website" text field exists. Each row has a
                    "Menu" (ellipsis) ImageView — but row taps AND menu taps
                    are INERT to injected `input tap` (verified: no popup
                    window, no activity change; real-finger taps may differ).
                    The add/edit affordance for these links lives in
                    TikTok Studio (creator dashboard), not this screen.

Entry path that works: TikTok deep-link to own profile
(`am start -a VIEW -d https://www.tiktok.com/@<handle>`) -> tap the BIO
text block -> opens ProfileEditActivity. The bottom "Profile" nav tab also
works once the main feed is reached (force-stop + relaunch restores last
activity — a video watch page ignores KEYCODE_BACK; use the deep link).

Usage:
  tiktok_profile_edit.py probe                 # dump node map of current screen
  tiktok_profile_edit.py open-edit [handle]    # navigate to Edit profile
  tiktok_profile_edit.py set-website <url>     # fill Website field if present,
                                             # else print the Others/manual path

Env: ANDROID_SERIAL or first `device`-state adb target.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

PKG = "com.zhiliaoapp.musically"
HANDLE_DEFAULT = "cloudless.gr"


def sh(*args: str) -> str:
    return subprocess.run(["adb", "shell", *args],
                          capture_output=True, text=True).stdout.strip()


def tap(x: int, y: int) -> None:
    sh("input", "tap", str(x), str(y))
    time.sleep(1.0)


def type_text(t: str) -> None:
    # input text: escape chars that break the IME injection
    esc = (t.replace("%", "%25").replace(" ", "%s")
             .replace(":", "%3a").replace("/", "%2f")
             .replace("&", "%26").replace("<", "%3c").replace(">", "%3e"))
    sh("input", "text", esc)


def key(code: str) -> None:
    sh("input", "keyevent", code)
    time.sleep(0.8)


def dump_nodes() -> list[dict]:
    sh("uiautomator", "dump", "/sdcard/_tt_ui.xml")
    subprocess.run(["adb", "pull", "/sdcard/_tt_ui.xml", "/tmp/_tt_ui.xml"],
                   capture_output=True)
    try:
        root = ET.parse("/tmp/_tt_ui.xml").getroot()
    except Exception:
        return []
    nodes = []
    for n in root.iter("node"):
        b = n.get("bounds", "")
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        nodes.append({
            "text": n.get("text") or "",
            "desc": n.get("content-desc") or "",
            "id": n.get("resource-id") or "",
            "cls": (n.get("class") or "").rsplit(".", 1)[-1],
            "clickable": n.get("clickable") == "true",
            "bounds": (x1, y1, x2, y2),
            "center": ((x1 + x2) // 2, (y1 + y2) // 2),
        })
    return nodes


def find(nodes: list[dict], text: str = "", desc: str = "",
         contains: bool = True) -> list[dict]:
    queries = [q.lower() for q in (text, desc) if q]
    if not queries:
        return []
    out = []
    for n in nodes:
        hay = (n["text"] + " " + n["desc"]).lower()
        if contains:
            if any(q in hay for q in queries):
                out.append(n)
        elif any(q == hay.strip() for q in queries):
            out.append(n)
    return out


def cmd_probe() -> int:
    nodes = dump_nodes()
    print(f"{len(nodes)} nodes\n")
    for n in nodes:
        label = n["text"] or n["desc"]
        if not label:
            continue
        print(f"{n['bounds']} click={int(n['clickable'])} {n['cls']:<16} "
              f"{label[:60]!r}")
    return 0


def _profile_nodes() -> list[dict] | None:
    """Return nodes if own-profile page is showing, else None."""
    nodes = dump_nodes()
    likes = find(nodes, text="Likes")
    bottom = max((n["bounds"][3] for n in likes), default=0)
    cands = [n for n in nodes
             if n["clickable"] and not n["text"] and not n["desc"]
             and n["bounds"][3] - n["bounds"][1] > 60
             and n["bounds"][1] > bottom]
    if not cands:
        return None
    return nodes


def cmd_open_edit(handle: str) -> int:
    # Deep-link own profile. If TikTok restored a non-profile surface (drafts
    # inbox, video watch), force-stop and retry — a cold start honors the link.
    for attempt in range(2):
        if attempt:
            sh("am", "force-stop", PKG)
            time.sleep(1.5)
        sh("am", "start", "-a", "android.intent.action.VIEW",
           "-d", f"https://www.tiktok.com/@{handle}")
        time.sleep(6 if attempt == 0 else 8)
        nodes = _profile_nodes()
        if nodes is None:
            continue
        # Bio block = the wide clickable strip under the stats row.
        likes = find(nodes, text="Likes")
        bottom = max((n["bounds"][3] for n in likes), default=0)
        cands = [n for n in nodes
                 if n["clickable"] and not n["text"] and not n["desc"]
                 and n["bounds"][3] - n["bounds"][1] > 60
                 and n["bounds"][1] > bottom]
        bio = max(cands, key=lambda n: n["bounds"][2] - n["bounds"][0])
        tap(*bio["center"])
        time.sleep(2.5)
        nodes = dump_nodes()
        if any("Edit profile" in (n["text"] + n["desc"]) for n in nodes):
            print("Edit profile open")
            return 0
    print("Edit profile did not open — run `probe` and check layout")
    return 1


def cmd_set_website(url: str) -> int:
    rc = cmd_open_edit(HANDLE_DEFAULT)
    if rc != 0:
        return rc
    nodes = dump_nodes()
    # OLD UI: explicit Website field row.
    web = find(nodes, text="Website") or find(nodes, desc="Website")
    if web:
        row = web[0]
        tap(*row["center"])
        time.sleep(1.5)
        key("KEYCODE_MOVE_END")
        type_text(url)
        # Save: top-right "Save" button or KEYCODE_BACK-then-confirm flow
        save = find(nodes, text="Save", desc="Save")
        time.sleep(0.5)
        nodes2 = dump_nodes()
        save = find(nodes2, text="Save", desc="Save") or save
        if save:
            tap(*save[0]["center"])
        print("website field filled — verify on profile")
        return 0
    # CURRENT biz UI: no Website field — scroll to reveal the "Others" link
    # rows (they sit below the fold), then report what's actually there.
    others = find(nodes, text="Others")
    links: list[str] = []
    if others:
        # swipe up inside the form to reveal rows under "Others"
        sh("input", "swipe", "540", "1900", "540", "900", "400")
        time.sleep(1.2)
        nodes = dump_nodes()
        oy = others[0]["bounds"][3]
        for n in nodes:
            label = n["text"] or n["desc"]
            if label and n["bounds"][1] >= oy - 40 and n["clickable"]:
                links.append(label)
    print("NO 'Website' field in this TikTok version.")
    print(f"Others link rows present: {links or 'none visible'}")
    print("Row/Menu taps are inert over ADB (verified 2026-11-30) — add the")
    print("link manually: Profile -> TikTok Studio -> profile links, or")
    print("Edit profile -> Others -> row menu (real finger).")
    print(f"Target URL: {url}")
    return 3


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "probe":
        return cmd_probe()
    if cmd == "open-edit":
        return cmd_open_edit(sys.argv[2] if len(sys.argv) > 2 else HANDLE_DEFAULT)
    if cmd == "set-website":
        if len(sys.argv) < 3:
            print("usage: tiktok_profile_edit.py set-website <url>")
            return 2
        return cmd_set_website(sys.argv[2])
    print(f"unknown command {cmd}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
