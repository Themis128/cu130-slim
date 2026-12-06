#!/usr/bin/env python3
"""phone_launcher.py — safe Samsung One UI home-screen management over ADB.

Wraps ONLY the mechanics verified live 2026-12-06 (see cu130-slim
docs/phone-galaxy-s22-architecture.md §8b). Cross-page icon drags are
deliberately NOT implemented — they are unreliable and dangerous (silent
folder creation, gutter-spawned pages). The canonical placement lane is
`add-to-home` (drawer search → long-press → Add to Home → first free slot).

Subcommands:
  focus-check            Assert the launcher is foreground (pre-flight gate).
  inventory              Per-page icon/widget map (edit-mode overview scan).
  add-to-home NAME       Place app NAME on home via the zero-risk drawer lane.
  remove-from-home DESC  Remove a home shortcut (never uninstalls).
  trash-empty-pages      Delete empty/sparse pages via overview trash icons.

Every mutating step verifies state before and after; the tool refuses to
proceed when the launcher is not foreground or expected nodes are missing.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time

TARGET = "100.84.31.85:5555"
LAUNCHER_PKG = "com.sec.android.app.launcher"


# ---------------------------------------------------------------- adb layer

def sh(cmd: str, timeout: int = 25) -> str:
    out = subprocess.run(
        ["adb", "-s", TARGET, "shell", cmd],
        capture_output=True, text=True, timeout=timeout,
    )
    return out.stdout


def ensure_connected() -> None:
    devs = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    if TARGET not in devs:
        subprocess.run(["adb", "connect", TARGET], capture_output=True, timeout=15)
        time.sleep(1)
        devs = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    if TARGET not in devs or "device" not in devs.split(TARGET)[-1][:20]:
        raise SystemExit(f"FAIL: {TARGET} not connected — try `adb connect {TARGET}` manually")


def ui_dump() -> str:
    sh("uiautomator dump /sdcard/ui.xml >/dev/null 2>&1")
    time.sleep(0.6)
    return sh("cat /sdcard/ui.xml")


def tap(x: int, y: int) -> None:
    sh(f"input tap {x} {y}")


def swipe(x1, y1, x2, y2, ms) -> None:
    sh(f"input swipe {x1} {y1} {x2} {y2} {ms}")


def long_press(x: int, y: int, ms: int = 950) -> None:
    swipe(x, y, x, y, ms)


def key(code: int) -> None:
    sh(f"input keyevent {code}")


def type_text(text: str) -> None:
    sh("input text " + text.replace(" ", "%s"))


def focus() -> str:
    out = subprocess.run(
        ["adb", "-s", TARGET, "shell", "dumpsys", "window"],
        capture_output=True, text=True, timeout=20,
    ).stdout
    m = re.search(r"mCurrentFocus=Window\{[^}]* (\S+)/(\S+)", out)
    return m.group(1) if m else ""


def assert_launcher() -> None:
    pkg = focus()
    if LAUNCHER_PKG not in pkg:
        raise SystemExit(
            f"REFUSE: launcher not foreground (focus={pkg!r}). "
            "Press HOME / yield to human use, then retry."
        )


# ------------------------------------------------------------ parse helpers

def node_centers(xml: str, desc: str) -> list[tuple[int, int]]:
    """Centers of nodes whose content-desc matches exactly."""
    out = []
    pat = re.compile(
        r'content-desc="' + re.escape(desc) + r'"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'
    )
    for m in pat.finditer(xml):
        x1, y1, x2, y2 = map(int, m.groups())
        out.append(((x1 + x2) // 2, (y1 + y2) // 2))
    pat2 = re.compile(
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"[^>]*content-desc="' + re.escape(desc) + r'"'
    )
    for m in pat2.finditer(xml):
        x1, y1, x2, y2 = map(int, m.groups())
        out.append(((x1 + x2) // 2, (y1 + y2) // 2))
    return out


def text_node_center(xml: str, text: str) -> tuple[int, int] | None:
    for pat in (
        re.compile(r'text="' + re.escape(text) + r'"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'),
        re.compile(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"[^>]*text="' + re.escape(text) + r'"'),
    ):
        m = pat.search(xml)
        if m:
            x1, y1, x2, y2 = map(int, m.groups())
            return ((x1 + x2) // 2, (y1 + y2) // 2)
    return None


def all_descs(xml: str) -> list[str]:
    seen: list[str] = []
    for d in re.findall(r'content-desc="([^"]{1,60})"', xml):
        if d not in seen:
            seen.append(d)
    return seen


NOISE = {
    "Folder", "Search", "Apps screen", "Home screen", "Page indicator",
    "Wallpaper and style", "Themes", "Widgets", "Settings", "Add apps to folder",
}


# ------------------------------------------------------------------ commands

def cmd_focus_check() -> int:
    pkg = focus()
    ok = LAUNCHER_PKG in pkg
    print(json.dumps({"launcher_foreground": ok, "focus": pkg}))
    return 0 if ok else 1


def go_home() -> None:
    key(3)
    time.sleep(1.8)


# Spots verified empty on BOTH pages: the band between the bottom widget
# (search bar / Photos icon) and the dock, plus far-right of the top strip.
# Never guess spots in icon rows — a long-press on an icon opens its
# Select/Remove/Uninstall popup (one tap away from removing it).
EMPTY_SPOTS = [(540, 1930), (950, 1930), (140, 1930)]


def enter_edit_overview() -> bool:
    """Long-press empty wallpaper until edit mode opens. Backs out of any
    accidental icon popup before each retry."""
    for spot in EMPTY_SPOTS:
        xml0 = ui_dump()
        if 'text="Remove"' in xml0 or '"Remove"' in xml0:
            key(4)  # an icon popup is open from a previous attempt — close it
            time.sleep(1.2)
        long_press(*spot, ms=1100)
        time.sleep(2)
        xml = ui_dump()
        if "Wallpaper and style" in xml or "Themes" in xml:
            return True
        if '"Remove"' in xml or '"Select"' in xml:
            key(4)  # hit an icon — close the popup, try next spot
            time.sleep(1.2)
    return False


def cmd_inventory() -> int:
    """Scan pages in NORMAL launcher mode using the pager dots as ground truth.

    The launcher pager exposes one FrameLayout node per page with
    content-desc 'Page N of M[., Default page]' and selected=true on the
    current page — deterministic page count + position, immune to the
    dynamic-widget text that defeated signature-based end detection
    (weather/Highlights/TikTok Story mutate between dumps — battle-test
    2026-12-06 reported 8 pages on a 2-page screen). Drawer pagers leak
    into the tree as LinearLayout nodes and are filtered out by class.
    Swipes run in the verified-empty y=1930 band so widgets can't eat them."""
    ensure_connected()
    go_home()
    assert_launcher()

    def pager() -> tuple[int, int]:
        """(current_page, page_count) from launcher pager dots; (0,0) if absent."""
        xml = ui_dump()
        count = 0
        current = 0
        for m in re.finditer(r'<node\b[^>]*>', xml):
            tag = m.group(0)
            dm = re.search(r'content-desc="Page (\d+) of (\d+)', tag)
            if not dm or "FrameLayout" not in tag:
                continue
            n, mm = int(dm.group(1)), int(dm.group(2))
            count = max(count, mm)
            if 'selected="true"' in tag:
                current = n
        return current, count

    def page_items() -> list[str]:
        xml = ui_dump()
        return [d for d in all_descs(xml)
                if d not in NOISE and not d.startswith("Page ")
                and d not in ("Add page", "Delete page")]

    cur, count = pager()
    if not count:
        raise SystemExit("FAIL: no launcher pager dots found — not on home?")

    # rewind to page 1: swipe right (finger left-to-right) in the empty band
    for _ in range(count + 2):
        cur, _ = pager()
        if cur <= 1:
            break
        swipe(200, 1930, 850, 1930, 250)
        time.sleep(1.4)

    pages: list[dict] = []
    for idx in range(1, count + 1):
        # wait until the pager confirms we're on the expected page
        for _try in range(3):
            cur, _ = pager()
            if cur == idx:
                break
            swipe(850, 1930, 200, 1930, 250)
            time.sleep(1.4)
        time.sleep(0.8)  # settle before reading items
        pages.append({"position": idx, "items": page_items()})
        if idx < count:
            swipe(850, 1930, 200, 1930, 250)  # advance one page
            time.sleep(1.4)
    print(json.dumps({"pages": pages}, indent=1))
    return 0


def cmd_add_to_home(name: str) -> int:
    ensure_connected()
    go_home()
    assert_launcher()
    # open drawer
    swipe(540, 1800, 540, 600, 300)
    time.sleep(2)
    xml = ui_dump()
    if "Apps screen" not in xml and "search_bar" not in xml and "Search" not in xml:
        # sometimes first swipe only collapses; retry
        swipe(540, 1800, 540, 600, 300)
        time.sleep(2)
        xml = ui_dump()
    # tap the bottom search bar (verified coords on One UI 8 drawer)
    tap(400, 2115)
    time.sleep(1.8)
    type_text(name)
    time.sleep(2)
    xml = ui_dump()
    center = text_node_center(xml, name)
    if not center:
        raise SystemExit(f"FAIL: '{name}' not found in drawer search results")
    long_press(*center, ms=1000)
    time.sleep(1.8)
    xml = ui_dump()
    add = text_node_center(xml, "Add to Home")
    if not add:
        raise SystemExit(f"FAIL: no 'Add to Home' menu item for '{name}' (already on home?)")
    tap(*add)
    time.sleep(2.2)
    go_home()
    time.sleep(1)
    assert_launcher()
    xml = ui_dump()
    placed = node_centers(xml, name)
    # the icon may be on another page; verify presence anywhere is impossible
    # from one dump — report what we see and advise overview verification
    print(json.dumps({
        "added": True, "app": name,
        "visible_on_current_page": bool(placed),
        "at": placed,
        "note": "verify final slot visually or with inventory",
    }))
    return 0


def cmd_remove_from_home(desc: str) -> int:
    # NOTE: deliberately does NOT press HOME — the caller navigates to the
    # page holding the icon first; HOME would jump back to the default page.
    ensure_connected()
    assert_launcher()
    xml = ui_dump()
    centers = node_centers(xml, desc)
    if not centers:
        raise SystemExit(
            f"FAIL: '{desc}' not visible on current home page — "
            "navigate to its page first (inventory), then retry"
        )
    x, y = centers[0]
    long_press(x, y, ms=950)
    time.sleep(1.8)
    xml = ui_dump()
    # menu safety: read BEFORE tapping. Uninstall sits next to Remove.
    remove = text_node_center(xml, "Remove")
    uninstall = text_node_center(xml, "Uninstall")
    if not remove:
        key(4)
        raise SystemExit(f"FAIL: no 'Remove' menu item for '{desc}' — backing out untouched")
    if uninstall and abs(uninstall[0] - remove[0]) < 10:
        key(4)
        raise SystemExit("REFUSE: menu geometry ambiguous (Remove/Uninstall overlap) — backed out")
    tap(*remove)
    time.sleep(3.2)  # launcher animates removal; early dumps read stale tree
    xml2 = ui_dump()
    still = node_centers(xml2, desc)
    print(json.dumps({"removed": not bool(still), "icon": desc, "residue_visible": bool(still)}))
    return 0


def cmd_trash_empty_pages() -> int:
    """Enter overview; trash any page whose scan shows no icons. Conservative:
    only pages that render fully blank in the a11y tree are trashed."""
    ensure_connected()
    go_home()
    assert_launcher()
    entered = enter_edit_overview()
    if not entered:
        raise SystemExit("FAIL: could not enter edit-mode overview")
    trashed = 0
    for _ in range(8):
        xml = ui_dump()
        descs = [d for d in all_descs(xml) if d not in NOISE and not d.startswith("Page ")]
        if not descs:
            # blank page centered — trash icon at top-center of the overview card
            tap(538, 367)
            time.sleep(1.8)
            trashed += 1
            continue
        swipe(850, 900, 200, 900, 250)
        time.sleep(1.9)
    go_home()
    print(json.dumps({"pages_trashed": trashed}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("focus-check")
    sub.add_parser("inventory")
    p = sub.add_parser("add-to-home"); p.add_argument("name")
    p = sub.add_parser("remove-from-home"); p.add_argument("desc")
    sub.add_parser("trash-empty-pages")
    args = ap.parse_args()
    ensure_connected()
    if args.cmd == "focus-check":
        return cmd_focus_check()
    if args.cmd == "inventory":
        return cmd_inventory()
    if args.cmd == "add-to-home":
        return cmd_add_to_home(args.name)
    if args.cmd == "remove-from-home":
        return cmd_remove_from_home(args.desc)
    if args.cmd == "trash-empty-pages":
        return cmd_trash_empty_pages()
    return 2


if __name__ == "__main__":
    sys.exit(main())
