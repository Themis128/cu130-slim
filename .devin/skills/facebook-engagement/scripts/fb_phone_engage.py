#!/usr/bin/env python3
"""FB feed engagement via the phone app — the live lane since Meta's
2026-11-29 password change killed every web token/session (OAuthException
190/460). Owner directives: always use the mobile apps, never browsers.

Drives the Galaxy S22+ Facebook app over ADB with uiautomator2:
scroll feed -> detect organic post -> like (double-tap on media) or
comment (word-by-word typing; `input text` truncates at spaces) -> pace.

Usage:
  fb_phone_engage.py [--likes N] [--comments N] [--serial 100.84.31.85:35129]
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
FB_PKG = "com.facebook.katana"
U2_AGENT_PKG = "com.github.uiautomator"


def _adb_bin() -> str:
    return shutil.which("adb") or str(Path.home() / ".local/bin/adb")


def _adb(serial: str, *args: str, timeout: int = 30) -> str:
    r = subprocess.run(
        [_adb_bin(), "-s", serial, "shell", *args],
        capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def preflight_u2_agent(serial: str) -> None:
    """Ensure the uiautomator2 agent APK is installed on the device.

    uiautomator2 self-installs com.github.uiautomator when the on-device
    version differs from the bundled asset: it UNINSTALLS first, then
    `pm install` — which fails with INSTALL_FAILED_VERIFICATION_FAILURE
    when Android's package verifier is enabled, leaving the device with
    NO agent (observed 2026-11-29 on the S22+, every act failed).

    Heal: keep the verifier disabled (idempotent settings puts) and, if
    the package is missing, install the bundled asset APK manually.
    """
    _adb(serial, "settings", "put", "global",
         "verifier_verify_adb_installs", "0")
    _adb(serial, "settings", "put", "global",
         "package_verifier_enable", "0")
    # clear any stale UiAutomationService registration — a lingering u2
    # session (previous run or ad-hoc connect) makes connect() fail with
    # AccessibilityServiceAlreadyRegisteredError (observed 2026-11-29).
    # force-stop is a no-op when the agent isn't running.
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

# node-description markers that mean "this post is not an engagement target"
SKIP_MARKERS = (
    "Ad\u2022Shared with",          # sponsored
    "Suggested for you",            # suggestions row, not a post action area
    "Hide ad", "Hide post",
    "Sponsored",
)

LIKE_CONFIRM = "Reacted: Like"

# markers proving we're on the FB feed, not a story viewer / post detail /
# composer — the script must not act until one of these is visible
FEED_MARKERS = (
    "What's on your mind", "Stories", "Notifications",
    "Create reel", "create a post",
)


def _feed_visible(d) -> bool:
    texts = dump_texts(d)
    return any(m in " | ".join(texts) for m in FEED_MARKERS)


def ensure_feed(d, serial: str) -> bool:
    """Back out of story viewers / post details / composers until the
    feed markers are visible. Returns True when the feed is showing."""
    for _ in range(4):
        if _feed_visible(d):
            return True
        d.press("back")
        time.sleep(1.5)
    # last resort: restart the main tab activity
    d.shell(["am", "start", "-n",
             f"{FB_PKG}/.activity.FbMainTabActivity"])
    time.sleep(4)
    return _feed_visible(d)


def connect(serial: str):
    import uiautomator2 as u2
    d = u2.connect(serial)
    d.settings["wait_timeout"] = 5
    return d


def dump_texts(d) -> list[str]:
    h = d.dump_hierarchy()
    return re.findall(r'(?:text|content-desc)="([^"]{2,120})"', h)


def is_ad_or_skip(d) -> bool:
    texts = dump_texts(d)
    joined = " | ".join(texts[:12])
    return any(m in joined for m in SKIP_MARKERS)


def find_photo_bounds(d):
    """Return (cx, cy) of the largest visible Photo/Image node, or None."""
    h = d.dump_hierarchy()
    best = None
    for m in re.finditer(
        r'content-desc="(?:Photo|Image|Video)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    ):
        x1, y1, x2, y2 = map(int, m.groups())
        area = (x2 - x1) * (y2 - y1)
        if area < 200_000:  # too small — avatar/icon, not post media
            continue
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        # prefer media in the middle band of the screen
        score = area - abs(cy - 1200) * 500
        if best is None or score > best[0]:
            best = (score, cx, cy)
    return (best[1], best[2]) if best else None


def already_liked(d) -> bool:
    # the node desc is "Reacted: Like, change reaction" — substring match,
    # not list membership (exact match never hits)
    return any(LIKE_CONFIRM in t for t in dump_texts(d))


def like_post(d, dry: bool) -> bool:
    """Like the visible post; verify 'Reacted: Like' afterwards.

    Preferred path: tap the 'Like button' action node — present on feed
    cards AND post-detail views, works in both personal and Page
    context. Double-tap on media is the fallback: in Page context it
    opens the post viewer instead of liking (verified 2026-11-29).
    """
    h = d.dump_hierarchy()
    # candidate post-like buttons: exclude only active/reacted state —
    # tapping a pressed like UNLIKES the post (the 'comment' filter was
    # a 2026-11-29 regression: the post like button's own desc contains
    # 'react to the comment', so filtering on it removed every target)
    cands = []
    for m in re.finditer(
        r'content-desc="(Like[^"]*)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        h,
    ):
        desc = m.group(1)
        low = desc.lower()
        # NOTE: the post's own like button desc is literally
        # "Like button. Double tap and hold to react to the comment." —
        # do NOT filter on 'comment'. Only exclude active/reacted state
        # (tapping a pressed like UNLIKES the post).
        if ("pressed" in low or "unlike" in low
                or "change reaction" in low or "reacted" in low):
            continue
        x1, y1, x2, y2 = map(int, m.groups()[1:])
        cy = (y1 + y2) // 2
        cands.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    double_tap = False
    if cands:
        cands.sort()
        _, cx, cy = cands[0]
    else:
        pt = find_photo_bounds(d)
        if not pt:
            return False
        cx, cy = pt
        double_tap = True
    if dry:
        print(f"[dry] would {'double-tap' if double_tap else 'tap Like button'} at {cx},{cy}")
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
    """Open comment box, type word-by-word (input text truncates at
    spaces), send, verify own comment appears."""
    # find the Comment button
    h = d.dump_hierarchy()
    m = re.search(
        r'content-desc="Comment"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h
    )
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    if dry:
        print(f"[dry] would comment '{text}'")
        return True
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(2.5)
    # focus the AutoCompleteTextView
    field = d(className="android.widget.AutoCompleteTextView")
    if field.exists:
        field.click()
        time.sleep(0.5)
    # uiautomator2 send_keys uses the fastinput IME and handles spaces;
    # fall back to word-by-word `input text` + KEYCODE_SPACE (raw input
    # text truncates at spaces on this field).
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
    # Verify the text actually landed — set_text can silently no-op when
    # the field loses focus to the IME toggle (observed 2026-11-29: typed
    # but empty field → no Send rendered → 'no Send button').
    h2 = d.dump_hierarchy()
    if text not in h2:
        field = d(className="android.widget.AutoCompleteTextView")
        if field.exists:
            field.click()
            time.sleep(0.5)
            try:
                field.set_text(text)
            except Exception:
                pass
        time.sleep(1.0)
        h2 = d.dump_hierarchy()
    # Send button — desc varies by context: "Send", "Send comment",
    # "Send reply"; Page context can also show a "Post" text button.
    # It only renders once the field holds text — poll briefly.
    m2 = None
    for _ in range(3):
        for pat in (
            r'content-desc="Send[^"]*"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            r'text="(?:Send|Post)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        ):
            m2 = re.search(pat, h2)
            if m2:
                break
        if m2:
            break
        time.sleep(1.0)
        h2 = d.dump_hierarchy()
    if not m2:
        print("comment -> no Send button")
        return False
    x1, y1, x2, y2 = map(int, m2.groups())
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(3.0)
    ok = any(t == text or text in t for t in dump_texts(d))
    print(f"comment -> {'OK' if ok else 'unconfirmed'}")
    return ok


def scroll_feed(d):
    d.swipe(540, 1600, 540, 900, 0.35)
    time.sleep(random.uniform(1.5, 3.0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default=ADB_SERIAL_DEFAULT)
    ap.add_argument("--likes", type=int, default=3)
    ap.add_argument("--comments", type=int, default=1)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=600)
    ap.add_argument("--comment-text",
                    default="Fundamentals apply everywhere. Keep sharing good work")
    args = ap.parse_args()

    preflight_u2_agent(args.serial)
    d = connect(args.serial)
    # make sure FB app is foreground on the FEED (not a story viewer or
    # post detail — a stray tap can leave the app anywhere)
    if FB_PKG not in (d.app_current().get("package") or ""):
        d.app_start(FB_PKG)
        time.sleep(4)
    if not ensure_feed(d, args.serial):
        print("feed markers never appeared — aborting", file=sys.stderr)
        return 3

    deadline = time.time() + args.max_seconds
    likes = comments = 0
    seen_posts = 0
    stuck_scrolls = 0

    while time.time() < deadline and (likes < args.likes or comments < args.comments):
        if not _feed_visible(d):
            if not ensure_feed(d, args.serial):
                print("lost the feed mid-run — aborting", file=sys.stderr)
                break
        # a stray comment sheet lets feed markers bleed through — it
        # passes _feed_visible() but its only action nodes are comment
        # like-buttons and 'Send'. Close it before acting.
        if any(t.startswith("Comment as") for t in dump_texts(d)):
            d.press("back")
            time.sleep(1.5)
            continue
        if is_ad_or_skip(d):
            scroll_feed(d)
            continue
        if already_liked(d):
            # this post is already liked — move on, maybe comment instead
            if comments < args.comments:
                if comment_post(d, args.comment_text, args.dry, args.serial):
                    comments += 1
            scroll_feed(d)
            continue
        pt = find_photo_bounds(d)
        if pt is None:
            scroll_feed(d)
            continue
        seen_posts += 1
        # alternate: like most posts, comment occasionally
        if likes < args.likes and (comments >= args.comments or random.random() < 0.7):
            if like_post(d, args.dry):
                likes += 1
        elif comments < args.comments:
            if comment_post(d, args.comment_text, args.dry, args.serial):
                comments += 1
        # human pacing
        time.sleep(random.uniform(8, 18))
        scroll_feed(d)
        # if many scrolls produced no engageable post, the feed may be
        # showing a non-standard surface — recover once before giving up
        if seen_posts == 0:
            stuck_scrolls += 1
            if stuck_scrolls >= 8:
                if not ensure_feed(d, args.serial):
                    break
                stuck_scrolls = 0

    print(json.dumps({"likes": likes, "comments": comments,
                      "posts_seen": seen_posts}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
