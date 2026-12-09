#!/usr/bin/env python3
"""Threads feed engagement via the phone app — mirror of
ig_phone_engage.py for com.instagram.barcelona (Threads).

Owner directive: Meta engagement uses mobile apps ONLY — never
browsers/Graph/sidecars. Threads specifics verified live 2026-11-30:

- Post action rail descs: "Like", "Reply", "Repost", "Share"
  (counts suffix them: "Like 18", "Reply 13", "Repost 1").
- Reply opens a "Reply to <user>" composer (EditText
  permalink_inline_composer) with a "Post" submit button.
- Repost opens a "Repost options" sheet -> tap "Repost only"
  (or "Quote" for quote-posts).
- Profile-page post taps route straight to the reply composer —
  there is NO repost/like rail on profile posts. Reposts only work
  on feed posts.
- Search returns ACCOUNTS ONLY (no post results on mobile) —
  niche targeting = search -> open profile -> Follow, or engage
  inside big-account threads in the For You feed.

Usage:
  threads_phone_engage.py [--serial 192.168.1.77:45241]
      [--likes N] [--replies N] [--reposts N] [--follows N]
      [--dry] [--max-seconds 600]
      [--reply-text "..."]

Requires: uiautomator2 (pip), adb device authorized.
PHONE_SERIAL env overrides the default serial (wireless-debugging
port churns; rediscover via `adb.exe mdns services` on Windows).
"""
import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ADB_SERIAL_DEFAULT = os.environ.get("PHONE_SERIAL", "192.168.1.77:45241")
TH_PKG = "com.instagram.barcelona"
U2_AGENT_PKG = "com.github.uiautomator"


def _adb_bin() -> str:
    return shutil.which("adb") or str(Path.home() / ".local/bin/adb")


def _adb(serial: str, *args: str, timeout: int = 30) -> str:
    r = subprocess.run(
        [_adb_bin(), "-s", serial, "shell", *args],
        capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def preflight_u2_agent(serial: str) -> None:
    """Same self-heal as ig_phone_engage.py — verifier off + agent
    reinstall + force-stop to clear stale UiAutomationService
    registrations (AccessibilityServiceAlreadyRegisteredError)."""
    _adb(serial, "settings", "put", "global",
         "verifier_verify_adb_installs", "0")
    _adb(serial, "settings", "put", "global",
         "package_verifier_enable", "0")
    _adb(serial, "am", "force-stop", U2_AGENT_PKG)
    time.sleep(1)
    if U2_AGENT_PKG in _adb(serial, "pm", "list", "packages"):
        return

    import uiautomator2
    apk = (Path(uiautomator2.__file__).parent / "assets"
           / "app-uiautomator.apk")
    remote = "/data/local/tmp/app-uiautomator.apk"
    print(f"u2 agent {U2_AGENT_PKG} missing — installing {apk.name}…")
    subprocess.run([_adb_bin(), "-s", serial, "push", str(apk), remote],
                   capture_output=True, timeout=60)
    r = subprocess.run(
        [_adb_bin(), "-s", serial, "shell", "pm", "install",
         "-r", "-t", remote],
        capture_output=True, text=True, timeout=120)
    tail = ((r.stdout or "") + (r.stderr or "")).strip()[-200:]
    if "Success" not in tail:
        print(f"agent install FAILED: {tail}", file=sys.stderr)
        sys.exit(2)
    print("agent installed:", tail.splitlines()[-1] if tail else "ok")


# "this screen is not an engagement target" markers
SKIP_MARKERS = (
    "Ad",                     # Threads labels ads with an "Ad" badge
    "Suggested for you",      # suggestion rows inside profiles/search
)

# liked-state descs — presence means "don't like again"
LIKE_CONFIRM = ("Unlike",)

# tab-bar / feed markers proving we're on a navigable Threads surface
FEED_MARKERS = ("For you", "Following", "Feed", "Search", "Profile")

# session-dead / checkpoint markers — human gate, never continue
DEAD_MARKERS = (
    "Log in", "Save your login info", "Suspicious login",
    "Verify it", "Enter the code", "We detected unusual",
)


def dump_texts(d) -> list[str]:
    h = d.dump_hierarchy()
    return re.findall(r'(?:text|content-desc)="([^"]{2,140})"', h)


def _dead_session(d) -> bool:
    return any(m in " | ".join(dump_texts(d)) for m in DEAD_MARKERS)


def _feed_visible(d) -> bool:
    joined = " | ".join(dump_texts(d))
    return sum(m in joined for m in FEED_MARKERS) >= 2


def ensure_feed(d, serial: str) -> bool:
    """Back out of composers/sheets until the tab bar is visible."""
    for _ in range(4):
        if _dead_session(d):
            print("SESSION_DEAD markers on screen", file=sys.stderr)
            return False
        if _feed_visible(d):
            return True
        d.press("back")
        time.sleep(1.5)
    d.shell(["am", "start", "-n",
             f"{TH_PKG}/.mainactivity.BarcelonaActivity"])
    time.sleep(4)
    return _feed_visible(d)


def connect(serial: str):
    import uiautomator2 as u2
    d = u2.connect(serial)
    d.settings["wait_timeout"] = 5
    return d


def is_ad_or_skip(d) -> bool:
    texts = dump_texts(d)
    joined = " | ".join(texts[:12])
    return any(m in joined for m in SKIP_MARKERS)


def _action_button(d, name: str):
    """Find bounds of a post action ('Like', 'Reply', 'Repost', 'Share')
    on the CURRENT post. Action descs may carry counts ('Like 18') —
    match the leading word, prefer the row nearest vertical center."""
    h = d.dump_hierarchy()
    cands = []
    for m in re.finditer(
        r'content-desc="' + re.escape(name) + r'(?:\s[\d.,KM]+)?"'
        r'[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h):
        x1, y1, x2, y2 = map(int, m.groups())
        cy = (y1 + y2) // 2
        cands.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    if not cands:
        return None
    cands.sort()
    return cands[0][1], cands[0][2]


def already_liked(d) -> bool:
    return any(c in " | ".join(dump_texts(d)) for c in LIKE_CONFIRM)


def like_post(d, dry: bool) -> bool:
    pt = _action_button(d, "Like")
    if not pt:
        return False
    cx, cy = pt
    if dry:
        print(f"[dry] would tap Like at {cx},{cy}")
        return True
    d.click(cx, cy)
    time.sleep(2.0)
    ok = already_liked(d)
    print(f"like -> {'OK' if ok else 'unconfirmed'}")
    return ok


def reply_post(d, text: str, dry: bool, serial: str) -> bool:
    """Tap Reply -> composer 'Reply to <user>' -> set text -> Post."""
    pt = _action_button(d, "Reply")
    if not pt:
        return False
    cx, cy = pt
    if dry:
        print(f"[dry] would reply '{text}'")
        return True
    d.click(cx, cy)
    time.sleep(2.5)
    # stray composer check — if we're not in a reply composer, bail
    if "Reply to" not in " | ".join(dump_texts(d)):
        d.press("back")
        time.sleep(1.5)
        return False
    field = d(className="android.widget.EditText")
    if field.exists:
        field.click()
        time.sleep(0.5)
    try:
        d.set_input_ime(True)
        field.set_text(text) if field.exists else d.send_keys(text)
    except Exception:
        for i, word in enumerate(text.split()):
            d.send_keys(word)
            if i < len(text.split()) - 1:
                subprocess.run(
                    [_adb_bin(), "-s", serial, "shell", "input",
                     "keyevent", "KEYCODE_SPACE"],
                    capture_output=True, timeout=10)
            time.sleep(0.15)
    time.sleep(1.0)
    h2 = d.dump_hierarchy()
    if text not in h2:
        field = d(className="android.widget.EditText")
        if field.exists:
            field.click()
            time.sleep(0.5)
            try:
                field.set_text(text)
            except Exception:
                pass
        time.sleep(1.0)
        h2 = d.dump_hierarchy()
    m2 = None
    for _ in range(3):
        m2 = re.search(
            r'(?:text|content-desc)="Post"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h2)
        if m2:
            break
        time.sleep(1.0)
        h2 = d.dump_hierarchy()
    if not m2:
        print("reply -> no Post button")
        d.press("back")
        time.sleep(1.5)
        return False
    x1, y1, x2, y2 = map(int, m2.groups())
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(3.0)
    ok = "Posted" in " | ".join(dump_texts(d))
    print(f"reply -> {'OK' if ok else 'unconfirmed'}")
    return ok


def repost_post(d, dry: bool) -> bool:
    """Tap Repost -> 'Repost options' sheet -> 'Repost only'."""
    pt = _action_button(d, "Repost")
    if not pt:
        return False
    cx, cy = pt
    if dry:
        print(f"[dry] would repost at {cx},{cy}")
        return True
    d.click(cx, cy)
    time.sleep(2.5)
    h = d.dump_hierarchy()
    if "Repost options" not in h and "Repost only" not in h:
        print("repost -> no options sheet")
        d.press("back")
        time.sleep(1.5)
        return False
    m = re.search(
        r'text="Repost only"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h)
    if not m:
        print("repost -> no 'Repost only' row")
        d.press("back")
        time.sleep(1.5)
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(3.0)
    # sheet dismisses on success; the repost count may not visibly change
    ok = "Repost options" not in " | ".join(dump_texts(d))
    print(f"repost -> {'OK' if ok else 'unconfirmed'}")
    return ok


def _follow_buttons(d) -> list[tuple[int, int, int]]:
    """Tap-targets of 'Follow'/'Follow Back' buttons on screen.
    Returns [(dist_from_center_y, cx, cy)] sorted by preference."""
    h = d.dump_hierarchy()
    out = []
    for m in re.finditer(
        r'(?:text|content-desc)="(Follow(?: Back)?)"[^>]*'
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    ):
        x1, y1, x2, y2 = map(int, m.groups()[1:])
        cy = (y1 + y2) // 2
        if cy < 250 or cy > 2100:
            continue
        out.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    out.sort()
    return out


def follow_pass(d, target: int, dry: bool) -> int:
    """Tap 'Follow' buttons on the CURRENT surface (feed suggested
    rows, search account rows need profile open, Discover lists).
    Dedupes by position; verifies the flip to Following/Requested."""
    done = 0
    tapped: list[tuple[int, int]] = []
    for _ in range(target * 3):
        if done >= target:
            break
        btns = _follow_buttons(d)
        tapped_this_screen = False
        for _, cx, cy in btns:
            if any(abs(cx - px) < 15 and abs(cy - py) < 15
                   for px, py in tapped):
                continue
            if dry:
                print(f"[dry] would tap Follow at {cx},{cy}")
                done += 1
                tapped_this_screen = True
                continue
            d.click(cx, cy)
            time.sleep(random.uniform(2.5, 5.0))
            h = d.dump_hierarchy()
            still = any(
                abs((int(m.group(3)) + int(m.group(5))) // 2 - cy) < 15
                and abs((int(m.group(2)) + int(m.group(4))) // 2 - cx) < 15
                for m in re.finditer(
                    r'(?:text|content-desc)="(Follow(?: Back)?)"[^>]*'
                    r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h))
            ok = not still or "Requested" in h or "Following" in h
            print(f"follow @{cx},{cy} -> {'OK' if ok else 'unconfirmed'}")
            tapped.append((cx, cy))
            tapped_this_screen = True
            if ok:
                done += 1
            if done >= target:
                break
            time.sleep(random.uniform(15, 35))
        if not tapped_this_screen:
            break
        d.swipe(540, 1600, 540, 900, 0.35)
        time.sleep(random.uniform(1.5, 3.0))
    return done


def scroll_feed(d):
    d.swipe(540, 1600, 540, 900, 0.35)
    time.sleep(random.uniform(1.5, 3.0))



def verify_business_account(d) -> str:
    """Open the own-profile tab and read whose account is live.

    Returns "cloudless" / "personal" / "unknown". Owner directive
    2026-12-09: business engagement acts must NEVER run as the personal
    t_baltzakis profile — the pass aborts unless the business account is
    confirmed live on the phone app.
    """
    try:
        profile = d(description="Profile") or d(text="Profile")
        if not profile.exists:
            return "unknown"
        profile.click()
        time.sleep(4)
        texts = " | ".join(dump_texts(d))
        handle_area = texts.lower()
        if "cloudless.gr" in handle_area or "cloudless" in handle_area:
            d.press("back")
            time.sleep(2)
            return "cloudless"
        if "t_baltzakis" in handle_area or "themistoklis" in handle_area:
            d.press("back")
            time.sleep(2)
            return "personal"
        d.press("back")
        time.sleep(2)
        return "unknown"
    except Exception:
        try:
            d.press("back")
        except Exception:
            pass
        return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default=ADB_SERIAL_DEFAULT)
    ap.add_argument("--likes", type=int, default=3)
    ap.add_argument("--replies", type=int, default=1)
    ap.add_argument("--reposts", type=int, default=0)
    ap.add_argument("--follows", type=int, default=0,
                    help="tap Follow buttons on the current surface")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=600)
    ap.add_argument("--reply-text",
                    default="Good point — this is where most teams "
                            "leave money on the table")
    args = ap.parse_args()

    preflight_u2_agent(args.serial)
    d = connect(args.serial)
    if TH_PKG not in (d.app_current().get("package") or ""):
        d.app_start(TH_PKG)
        time.sleep(5)
    if not ensure_feed(d, args.serial):
        print("feed markers never appeared — aborting", file=sys.stderr)
        return 3

    if not args.dry:
        who = verify_business_account(d)
        if who != "cloudless":
            print("account gate: phone Threads app is %s, not cloudless.gr — "
                  "refusing business acts on the wrong account" % who,
                  file=sys.stderr)
            return 7
        print("account gate: cloudless.gr confirmed live")
        if not ensure_feed(d, args.serial):
            print("feed lost after account check — aborting", file=sys.stderr)
            return 3

    deadline = time.time() + args.max_seconds
    likes = replies = reposts = follows = 0
    seen_posts = stuck_scrolls = 0

    while (time.time() < deadline
           and (likes < args.likes or replies < args.replies
                or reposts < args.reposts or follows < args.follows)):
        if not _feed_visible(d):
            if not ensure_feed(d, args.serial):
                print("lost the feed mid-run — aborting", file=sys.stderr)
                break
        # stray reply composer bleeds markers through — back out
        if "Reply to" in " | ".join(dump_texts(d)):
            d.press("back")
            time.sleep(1.5)
            continue
        if is_ad_or_skip(d):
            scroll_feed(d)
            continue
        if not find_post(d):
            scroll_feed(d)
            continue
        seen_posts += 1
        acted = False
        if replies < args.replies and random.random() < 0.5:
            if reply_post(d, args.reply_text, args.dry, args.serial):
                replies += 1
                acted = True
        if not acted and likes < args.likes:
            if like_post(d, args.dry):
                likes += 1
                acted = True
        if reposts < args.reposts and random.random() < 0.3:
            if repost_post(d, args.dry):
                reposts += 1
        if (follows < args.follows
                and "Suggested" in " | ".join(dump_texts(d))):
            follows += follow_pass(d, args.follows - follows, args.dry)
        time.sleep(random.uniform(8, 18))
        scroll_feed(d)
        if seen_posts == 0:
            stuck_scrolls += 1
            if stuck_scrolls >= 8:
                if not ensure_feed(d, args.serial):
                    break
                stuck_scrolls = 0

    print(json.dumps({"likes": likes, "replies": replies,
                      "reposts": reposts, "follows": follows,
                      "posts_seen": seen_posts}))
    return 0


def find_post(d):
    """True when a post action rail is on screen (Like+Reply pair)."""
    h = d.dump_hierarchy()
    return ("Reply" in h and ("Like" in h or "Repost" in h
                             or "Share" in h))


if __name__ == "__main__":
    sys.exit(main())
