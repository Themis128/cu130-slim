#!/usr/bin/env python3
"""IG feed + follow engagement via the phone app — mirror of
fb_phone_engage.py for Instagram. Owner directives: Meta engagement uses
mobile apps ONLY (FB/IG/Threads), never browsers/Graph/sidecars.

Drives the Galaxy S22+ Instagram app over ADB with uiautomator2:
scroll feed -> detect organic post -> like ('Like' action node /
double-tap media fallback) or comment -> pace. Plus the IG growth
lanes FB Pages can't do: follow suggested/niche accounts and
follow-back new followers.

Acts as whichever IG account is ACTIVE in the app — switch to
cloudless.gr first (profile tab -> username header -> switcher sheet;
ig-account-switch-ops/scripts/ig_acct_drive.py switch cloudless.gr).

Usage:
  ig_phone_engage.py [--likes N] [--comments N] [--follows N]
                     [--follow-backs N] [--serial 100.84.31.85:35129]
                     [--dry] [--max-seconds 600]

Requires: uiautomator2 (pip), adb device authorized.
"""
import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ADB_SERIAL_DEFAULT = "100.84.31.85:35129"
IG_PKG = "com.instagram.android"
U2_AGENT_PKG = "com.github.uiautomator"


def _adb_bin() -> str:
    return shutil.which("adb") or str(Path.home() / ".local/bin/adb")


def _adb(serial: str, *args: str, timeout: int = 30) -> str:
    r = subprocess.run(
        [_adb_bin(), "-s", serial, "shell", *args],
        capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def preflight_u2_agent(serial: str) -> None:
    """Same uiautomator2-agent self-heal as fb_phone_engage.py — verifier
    disabled + bundled APK reinstall when com.github.uiautomator went
    missing + force-stop to clear stale UiAutomationService registrations
    (AccessibilityServiceAlreadyRegisteredError, observed 2026-11-29)."""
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
    "Sponsored",
    "See why you",          # "See why you're seeing this post" ad info
    "Suggested for you",    # suggestions row header (like/comment acts)
    "Suggested posts",
)

# IG liked-state descs — presence means "don't like again"
LIKE_CONFIRM = ("Unlike", "Liked")

# tab-bar / feed markers proving we're on a navigable IG surface
FEED_MARKERS = ("Home", "Reels", "Search", "Profile")

# session-dead / checkpoint markers — human gate, never continue
DEAD_MARKERS = (
    "Username, email or mobile", "Forgot password", "Log in",
    "Save your login info", "Suspicious login", "Verify it",
    "Enter the code", "We detected unusual",
)


def dump_texts(d) -> list[str]:
    h = d.dump_hierarchy()
    return re.findall(r'(?:text|content-desc)="([^"]{2,120})"', h)


def _dead_session(d) -> bool:
    return any(m in " | ".join(dump_texts(d)) for m in DEAD_MARKERS)


def _feed_visible(d) -> bool:
    joined = " | ".join(dump_texts(d))
    return sum(m in joined for m in FEED_MARKERS) >= 2


def _click_home_tab(d) -> bool:
    """Tap the bottom-nav Home tab when it is visible.

    IG keeps the tab bar on profile/search/reels surfaces too, so merely
    seeing tab labels is not proof that the main loop is on the home feed.
    Restrict the match to the lower nav zone to avoid post text containing
    the word "Home".
    """
    h = d.dump_hierarchy()
    cands = []
    for m in re.finditer(
        r'content-desc="Home[^"]*"[^>]*'
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    ):
        x1, y1, x2, y2 = map(int, m.groups())
        cy = (y1 + y2) // 2
        if cy > 1900:
            cands.append((cy, (x1 + x2) // 2))
    if not cands:
        return False
    cy, cx = max(cands)
    d.click(cx, cy)
    return True


def ensure_feed(d, serial: str) -> bool:
    """Back out of viewers/sheets, relaunch IG if needed, then explicitly
    select the Home tab. The tab bar is visible on profile/search surfaces
    too; without selecting Home the engagement loop can keep scrolling the
    wrong surface after a follow-back detour."""
    for _ in range(4):
        if _dead_session(d):
            print("SESSION_DEAD markers on screen", file=sys.stderr)
            return False
        if _feed_visible(d):
            if _click_home_tab(d):
                time.sleep(2.0)
            return True
        current = (d.app_current().get("package") or "")
        if IG_PKG not in current:
            d.app_start(IG_PKG)
            time.sleep(4)
        else:
            d.press("back")
            time.sleep(1.5)
    d.shell(["am", "start", "-n",
             f"{IG_PKG}/.activity.MainTabActivity"])
    time.sleep(4)
    if _feed_visible(d):
        if _click_home_tab(d):
            time.sleep(2.0)
        return True
    return False


def connect(serial: str):
    import uiautomator2 as u2
    d = u2.connect(serial)
    d.settings["wait_timeout"] = 5
    return d


def is_ad_or_skip(d) -> bool:
    texts = dump_texts(d)
    joined = " | ".join(texts[:12])
    return any(m in joined for m in SKIP_MARKERS)


def find_media_bounds(d):
    """Return (cx, cy) of the largest visible post-media node, or None."""
    h = d.dump_hierarchy()
    best = None
    for m in re.finditer(
        r'content-desc="(?:Photo|Video|Image|Media)[^"]*"[^>]*'
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    ):
        x1, y1, x2, y2 = map(int, m.groups())
        area = (x2 - x1) * (y2 - y1)
        if area < 200_000:  # avatar/icon, not post media
            continue
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        score = area - abs(cy - 1200) * 500
        if best is None or score > best[0]:
            best = (score, cx, cy)
    return (best[1], best[2]) if best else None


def already_liked(d) -> bool:
    texts = dump_texts(d)
    return any(c in " | ".join(texts) for c in LIKE_CONFIRM)


def like_post(d, dry: bool) -> bool:
    """Like the visible post via the 'Like' action node; double-tap on
    media as fallback (double-tap likes reliably on IG — unlike FB Page
    context — but the node path is still preferred for verifiability)."""
    h = d.dump_hierarchy()
    cands = []
    for m in re.finditer(
        r'content-desc="(Like[^"]*)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    ):
        desc = m.group(1).lower()
        # exclude active state — tapping "Unlike" removes the like
        if "unlike" in desc or "liked" in desc or "pressed" in desc:
            continue
        x1, y1, x2, y2 = map(int, m.groups()[1:])
        cy = (y1 + y2) // 2
        cands.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    double_tap = False
    if cands:
        cands.sort()
        _, cx, cy = cands[0]
    else:
        pt = find_media_bounds(d)
        if not pt:
            return False
        cx, cy = pt
        double_tap = True
    if dry:
        print(f"[dry] would {'double-tap' if double_tap else 'tap Like'} "
              f"at {cx},{cy}")
        return True
    if double_tap:
        d.double_click(cx, cy)
    else:
        d.click(cx, cy)
    time.sleep(2.0)
    ok = already_liked(d)
    print(f"like -> {'OK' if ok else 'unconfirmed'}")
    return ok


def comment_post(d, text: str, dry: bool, serial: str) -> bool:
    """Open the comment sheet, set text, tap Post, verify."""
    h = d.dump_hierarchy()
    m = re.search(
        r'content-desc="Comment[^"]*"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    )
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    if dry:
        print(f"[dry] would comment '{text}'")
        return True
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(2.5)
    # IG comment field is an EditText ("Add a comment for {author}…")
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
    # verify text landed (set_text can silently no-op on focus loss)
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
    # send node — IG comment sheet shows a "Post" text button once the
    # field holds text; poll briefly.
    m2 = None
    for _ in range(3):
        for pat in (
            r'(?:text|content-desc)="Post"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            r'content-desc="Send[^"]*"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        ):
            m2 = re.search(pat, h2)
            if m2:
                break
        if m2:
            break
        time.sleep(1.0)
        h2 = d.dump_hierarchy()
    if not m2:
        print("comment -> no Post button")
        return False
    x1, y1, x2, y2 = map(int, m2.groups())
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(3.0)
    ok = any(t == text or text in t for t in dump_texts(d))
    print(f"comment -> {'OK' if ok else 'unconfirmed'}")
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
        if cy < 250 or cy > 2100:  # header/nav zones aren't follow rows
            continue
        out.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    out.sort()
    return out


def follow_pass(d, target: int, dry: bool) -> int:
    """Tap 'Follow'/'Follow Back' buttons on the CURRENT surface (feed
    suggested rows, Discover People, a followers/likers list). Dedupes
    by position; verifies each tap flips to Following/Requested or the
    button disappears."""
    done = 0
    tapped: list[tuple[int, int]] = []
    for _ in range(target * 3):  # bounded passes over the surface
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
                tapped.append((cx, cy))
                tapped_this_screen = True
                if done >= target:
                    break
                continue
            d.click(cx, cy)
            time.sleep(random.uniform(2.5, 5.0))
            # confirm: the button should flip to Following/Requested or
            # its coordinates should no longer offer Follow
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
            time.sleep(random.uniform(15, 35))  # follow pacing is strict
        if not tapped_this_screen:
            break
        d.swipe(540, 1600, 540, 900, 0.35)
        time.sleep(random.uniform(1.5, 3.0))
    return done


def goto_followers_list(d) -> bool:
    """Profile tab -> followers count -> followers list (Follow back
    rows live here)."""
    # profile tab
    h = d.dump_hierarchy()
    m = re.search(r'content-desc="(?:Your profile|Profile)[^"]*"[^>]*'
                  r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h)
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(3)
    # "N followers" row
    h = d.dump_hierarchy()
    m = re.search(r'(?:text|content-desc)="[^"]*followers?"[^>]*'
                  r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h)
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(3)
    h = d.dump_hierarchy()
    return bool(
        _follow_buttons(d)
        or re.search(r'(?:text|content-desc)="Followers"', h)
        or re.search(r'(?:text|content-desc)="Following"', h)
    )


def scroll_feed(d):
    d.swipe(540, 1600, 540, 900, 0.35)
    time.sleep(random.uniform(1.5, 3.0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default=ADB_SERIAL_DEFAULT)
    ap.add_argument("--likes", type=int, default=3)
    ap.add_argument("--comments", type=int, default=0)
    ap.add_argument("--follows", type=int, default=0,
                    help="tap Follow buttons on the current surface "
                         "(suggested rows / lists)")
    ap.add_argument("--follow-backs", type=int, default=0,
                    help="profile -> followers list -> tap Follow back")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=600)
    ap.add_argument("--comment-text", default="")
    args = ap.parse_args()
    if args.comments > 0 and not args.comment_text.strip():
        print("--comment-text is required when --comments > 0 (no generic praise)", file=sys.stderr)
        return 2

    preflight_u2_agent(args.serial)
    d = connect(args.serial)
    if IG_PKG not in (d.app_current().get("package") or ""):
        d.app_start(IG_PKG)
        time.sleep(5)
    if not ensure_feed(d, args.serial):
        print("feed markers never appeared — aborting", file=sys.stderr)
        return 3

    deadline = time.time() + args.max_seconds
    likes = comments = follows = follow_backs = 0
    seen_posts = stuck_scrolls = 0

    # follow-back lane first (bounded, navigates away and back)
    if args.follow_backs > 0:
        if goto_followers_list(d):
            follow_backs = follow_pass(d, args.follow_backs, args.dry)
        else:
            print("followers list unreachable", file=sys.stderr)
        d.press("back")
        time.sleep(2)
        if not ensure_feed(d, args.serial):
            print("could not restore home feed after follow-back lane — aborting",
                  file=sys.stderr)
            return 3

    while (time.time() < deadline
           and (likes < args.likes or comments < args.comments
                or follows < args.follows)):
        if not _feed_visible(d):
            if not ensure_feed(d, args.serial):
                print("lost the feed mid-run — aborting", file=sys.stderr)
                break
        texts = " | ".join(dump_texts(d))
        if any(t.startswith("Add a comment") for t in dump_texts(d)):
            d.press("back")  # stray comment sheet bleeds markers through
            time.sleep(1.5)
            continue
        # follow lane: "Suggested for you" rows carry Follow buttons —
        # in follow mode they're the TARGET, not a skip
        if follows < args.follows and ("Suggested" in texts
                                       or "Discover" in texts):
            follows += follow_pass(d, args.follows - follows, args.dry)
            scroll_feed(d)
            continue
        if is_ad_or_skip(d):
            scroll_feed(d)
            continue
        if already_liked(d):
            if comments < args.comments:
                if comment_post(d, args.comment_text, args.dry,
                                args.serial):
                    comments += 1
            scroll_feed(d)
            continue
        if find_media_bounds(d) is None:
            scroll_feed(d)
            continue
        seen_posts += 1
        if likes < args.likes and (comments >= args.comments
                                   or random.random() < 0.7):
            if like_post(d, args.dry):
                likes += 1
        elif comments < args.comments:
            if comment_post(d, args.comment_text, args.dry, args.serial):
                comments += 1
        time.sleep(random.uniform(8, 18))
        scroll_feed(d)
        if seen_posts == 0:
            stuck_scrolls += 1
            if stuck_scrolls >= 8:
                if not ensure_feed(d, args.serial):
                    break
                stuck_scrolls = 0

    print(json.dumps({"mode": "dry" if args.dry else "execute",
                      "likes": likes, "comments": comments,
                      "follows": follows, "follow_backs": follow_backs,
                      "posts_seen": seen_posts}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
