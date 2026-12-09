#!/usr/bin/env python3
"""TikTok engagement via the phone app — mirror of
threads_phone_engage.py for com.zhiliaoapp.musically (@cloudless.gr).

Owner directive: social engagement uses mobile apps ONLY.
TikTok specifics verified live 2026-11-30 (One UI / TikTok current build):

- Video action rail descs: "Like video. N likes" (liked state shows
  text "Video liked"), "Read or add comments. N comments",
  "Add or remove this video from Favorites.", "Share video. N shares".
- Comments: tap the comments rail -> sheet with EditText
  "Add comment..." -> d.send_keys(text) -> SUBMIT IS THE RIGHTMOST
  KEYBOARD-TOOLBAR ICON (~x973,y1265, bounds ~[900,1220][1046,1310]).
  KEYCODE_ENTER only inserts a newline — it does NOT post.
  Success = field resets to "Add comment..." and count increments.
- Search: bottom-nav "Search" -> type in field -> tap the "Search"
  button (top-right of the field row) -> results grid; tap a video
  thumbnail (large clickable node, left column ~x273) to open it.
  Tabs: Top / Videos / Users / Photos / Sounds / LIVE.
- Follow: "Follow <name>" desc on the result-card header, or the
  profile-header button; success state = "Following" + "Message".
- Profile open: tap "<name> profile" desc.
- Feed markers: "For You", "Following", "Home", "Friends", "Create",
  "Inbox", "Profile", "Search".

Usage:
  tiktok_phone_engage.py [--serial 192.168.1.77:40825]
      [--likes N] [--comments N] [--follows N]
      [--search "query"] [--comment-text "..."]
      [--dry] [--max-seconds 600]

Without --search the driver scrolls the For You feed. With --search it
opens Search, runs the query, and engages the top video results in
order (like -> optional comment -> follow the author when a
"Follow <name>" affordance is on the card).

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

ADB_SERIAL_DEFAULT = os.environ.get("PHONE_SERIAL", "192.168.1.77:40825")
TT_PKG = "com.zhiliaoapp.musically"
U2_AGENT_PKG = "com.github.uiautomator"


def _adb_bin() -> str:
    return shutil.which("adb") or str(Path.home() / ".local/bin/adb")


def _adb(serial: str, *args: str, timeout: int = 30) -> str:
    r = subprocess.run(
        [_adb_bin(), "-s", serial, "shell", *args],
        capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def preflight_u2_agent(serial: str) -> None:
    """Same self-heal as ig/threads scripts — verifier off + agent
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
    "LIVE now",              # live rows in search/feed chrome
    "Sponsored",             # ad badge variants
)

# session-dead / checkpoint markers — human gate, never continue
DEAD_MARKERS = (
    "Log in to TikTok", "Sign up for TikTok", "Verify it's you",
    "Suspicious activity", "Enter the code", "Check your email",
)

# tab-bar markers proving we're on a navigable TikTok surface
FEED_MARKERS = ("For You", "Following", "Home", "Profile", "Inbox")


def dump_texts(d) -> list[str]:
    h = d.dump_hierarchy()
    return re.findall(r'(?:text|content-desc)="([^"]{2,140})"', h)


def _dead_session(d) -> bool:
    return any(m in " | ".join(dump_texts(d)) for m in DEAD_MARKERS)


def _feed_visible(d) -> bool:
    joined = " | ".join(dump_texts(d))
    return sum(m in joined for m in FEED_MARKERS) >= 2


def ensure_feed(d, serial: str) -> bool:
    """Back out of sheets/composers until the tab bar is visible."""
    for _ in range(4):
        if _dead_session(d):
            print("SESSION_DEAD markers on screen", file=sys.stderr)
            return False
        if _feed_visible(d):
            return True
        d.press("back")
        time.sleep(1.5)
    d.shell(["am", "start", "-n",
             f"{TT_PKG}/com.ss.android.ugc.aweme.splash.SplashActivity"])
    time.sleep(5)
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


def on_video(d) -> bool:
    """True when a video action rail is on screen."""
    h = d.dump_hierarchy()
    return ("Like video" in h or '"Like"' in h) and \
        ("comments" in h or "Share video" in h)


def _rail_button(d, pattern: str):
    """Bounds-center of an action-rail desc matching regex pattern."""
    h = d.dump_hierarchy()
    cands = []
    for m in re.finditer(pattern + r'"[^>]*'
                         r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h):
        x1, y1, x2, y2 = map(int, m.groups()[-4:])
        cy = (y1 + y2) // 2
        cands.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    if not cands:
        return None
    cands.sort()
    return cands[0][1], cands[0][2]


def already_liked(d) -> bool:
    return "Video liked" in " | ".join(dump_texts(d))


def like_video(d, dry: bool) -> bool:
    pt = _rail_button(d, r'(?:text|content-desc)="Like')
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


def comment_video(d, text: str, dry: bool) -> bool:
    """Rail comments -> sheet -> type -> rightmost keyboard-toolbar
    send icon. Enter does NOT submit (inserts newline)."""
    pt = _rail_button(d, r'content-desc="[^"]*comments')
    if not pt:
        return False
    cx, cy = pt
    if dry:
        print(f"[dry] would comment '{text[:40]}…'")
        return True
    d.click(cx, cy)
    time.sleep(3.0)
    if "Add comment" not in " | ".join(dump_texts(d)):
        d.press("back")
        time.sleep(1.5)
        return False
    field = d(className="android.widget.EditText")
    if not field.exists:
        d.press("back")
        return False
    field.click()
    time.sleep(0.8)
    try:
        d.send_keys(text)
    except Exception:
        for i, word in enumerate(text.split()):
            d.send_keys(word)
            if i < len(text.split()) - 1:
                _adb(os.environ.get("PHONE_SERIAL",
                                    ADB_SERIAL_DEFAULT),
                     "shell", "input", "keyevent",
                     "KEYCODE_SPACE")
            time.sleep(0.15)
    time.sleep(1.0)
    # submit = rightmost clickable in the keyboard toolbar row
    h = d.dump_hierarchy()
    cands = []
    for m in re.finditer(
            r'<node[^>]*clickable="true"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"[^>]*>', h):
        x1, y1, x2, y2 = map(int, m.groups())
        if 1180 < y1 < 1420 and x1 > 850:
            cands.append((x1, y1, x2, y2))
    if not cands:
        print("comment -> no send target")
        d.press("back")
        return False
    x1, y1, x2, y2 = max(cands, key=lambda b: b[0])
    d.click((x1 + x2) // 2, (y1 + y2) // 2)
    time.sleep(2.5)
    ok = "Add comment..." in " | ".join(dump_texts(d))
    print(f"comment -> {'OK' if ok else 'unconfirmed'}")
    return ok


def _follow_targets(d) -> list[tuple[int, int, int]]:
    """'Follow <name>' descs (video-card headers, profile buttons)."""
    h = d.dump_hierarchy()
    out = []
    for m in re.finditer(
            r'(?:text|content-desc)="Follow [^"]+"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h):
        x1, y1, x2, y2 = map(int, m.groups())
        cy = (y1 + y2) // 2
        if cy < 250 or cy > 2150:
            continue
        out.append((abs(cy - 1200), (x1 + x2) // 2, cy))
    out.sort()
    return out


def follow_author(d, dry: bool) -> bool:
    btns = _follow_targets(d)
    if not btns:
        return False
    _, cx, cy = btns[0]
    if dry:
        print(f"[dry] would tap Follow at {cx},{cy}")
        return True
    d.click(cx, cy)
    time.sleep(2.5)
    ok = "Following" in " | ".join(dump_texts(d)) or \
        "Message" in " | ".join(dump_texts(d))
    print(f"follow -> {'OK' if ok else 'unconfirmed'}")
    return ok


def go_home(d) -> bool:
    """Tap the bottom-nav Home tab. Profile/inbox/search surfaces share
    the tab bar (so _feed_visible passes there) but have no Search bar —
    run_search needs the For-You feed. Returns True if Home was tapped
    or we are already on a feed surface."""
    h = d.dump_hierarchy()
    m = re.search(
        r'(?:text|content-desc)="Home"[^>]*'
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', h)
    if not m:
        return _feed_visible(d)
    x1, y1, x2, y2 = map(int, m.groups())
    cy = (y1 + y2) // 2
    if cy < 1800:  # not the bottom-nav Home (e.g. a 'Home' label up top)
        return _feed_visible(d)
    joined = " | ".join(dump_texts(d))
    if "For You" in joined or "Following" in joined:
        return True  # already on the feed
    d.click((x1 + x2) // 2, cy)
    time.sleep(3)
    return _feed_visible(d)


NODE = (r'<node[^>]*?(?:text|content-desc)="{label}"[^>]*?'
        r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"[^>]*>')


def _pick_node(info: str, label: str, topmost: bool = False):
    """Bounds of a clickable node labelled `label`. Feed captions can
    contain the same words — restrict to clickable=true and prefer the
    topmost match (chrome sits above content)."""
    best = None
    for m in re.finditer(NODE.format(label=re.escape(label)), info):
        node = m.group(0)
        if 'clickable="true"' not in node:
            continue
        x1, y1, x2, y2 = map(int, m.groups()[-4:])
        key = y1 if topmost else -y1
        if best is None or key < best[0]:
            best = (key, (x1 + x2) // 2, (y1 + y2) // 2)
    return (best[1], best[2]) if best else None


def run_search(d, query: str) -> bool:
    """Top search affordance -> type query -> tap Search button."""
    info = d.dump_hierarchy()
    pt = _pick_node(info, "Search", topmost=True)
    if not pt:
        return False
    d.click(*pt)
    time.sleep(4)
    # clear any existing text: tap clear affordance if present
    info = d.dump_hierarchy()
    m = re.search(r'content-desc="Clear search field"[^>]*'
                  r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', info)
    if m:
        x1, y1, x2, y2 = map(int, m.groups())
        d.click((x1 + x2) // 2, (y1 + y2) // 2)
        time.sleep(0.8)
    try:
        d.send_keys(query)
    except Exception:
        for word in query.split():
            d.send_keys(word)
            time.sleep(0.15)
    time.sleep(1.0)
    info = d.dump_hierarchy()
    # harvest "Related to your search" suggestions before submitting —
    # feeds search-driven content mining (trendwatch lane). Collect
    # texts that follow the first "related" header in dump order.
    ordered = re.findall(
        r'(?:text|content-desc)="([^"]{2,80})"', info)
    sugg = []
    seen_related = False
    skip = {"see more", "down", "refresh", "more", "close", "search"}
    for t in ordered:
        low = t.strip().lower()
        if "related to your search" in low or "others searched" in low:
            seen_related = True
            continue
        if (seen_related and low not in skip
                and not low.startswith("@") and t.strip() not in sugg):
            sugg.append(t.strip())
        if len(sugg) >= 20:
            break
    if sugg:
        out = Path(os.environ.get(
            "TIKTOK_SUGGESTIONS_LOG",
            os.path.expanduser("~/logs/tiktok-search-suggestions.jsonl")))
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("a") as f:
                f.write(json.dumps({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "query": query, "suggestions": sugg[:20]}) + "\n")
        except OSError:
            pass
    pt = _pick_node(info, "Search", topmost=True)
    if not pt:
        return False
    d.click(*pt)
    time.sleep(6)
    return query[:12] in " | ".join(dump_texts(d)) or \
        "Videos" in " | ".join(dump_texts(d))


def open_next_result(d, index: int) -> bool:
    """Tap the index-th video thumbnail in the results grid.
    Left column ~x273; rows step ~1085px starting y~885."""
    cy = 885 + index * 1085
    if cy > 2100:
        # scroll results once for deeper picks
        d.swipe(540, 1800, 540, 700, 0.4)
        time.sleep(2)
        cy = 885 + (index % 2) * 1085
    d.click(273, min(cy, 2000))
    time.sleep(5)
    return on_video(d)


def scroll_feed(d):
    d.swipe(540, 1700, 540, 600, 0.35)
    time.sleep(random.uniform(1.5, 3.0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default=ADB_SERIAL_DEFAULT)
    ap.add_argument("--likes", type=int, default=2)
    ap.add_argument("--comments", type=int, default=1)
    ap.add_argument("--follows", type=int, default=1)
    ap.add_argument("--search", default=None,
                    help="run a TikTok search query first")
    ap.add_argument("--searches", default=None,
                    help="pipe-separated query pool — one picked per run")
    ap.add_argument("--comment-text",
                    default="Interesting — following this space closely")
    ap.add_argument("--comment-texts", default=None,
                    help="pipe-separated comment pool — one picked per comment")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=600)
    args = ap.parse_args()

    if args.searches:
        args.search = random.choice(
            [q.strip() for q in args.searches.split("|") if q.strip()])
    comment_pool = ([c.strip() for c in args.comment_texts.split("|")
                     if c.strip()]
                    if args.comment_texts else [args.comment_text])

    preflight_u2_agent(args.serial)
    d = connect(args.serial)
    if TT_PKG not in (d.app_current().get("package") or ""):
        d.app_start(TT_PKG)
        time.sleep(6)
    if _dead_session(d):
        print("dead session markers — aborting", file=sys.stderr)
        return 3

    if args.search:
        print(f"search query: {args.search}")
        go_home(d)  # profile/inbox surfaces have no Search bar
        if not ensure_feed(d, args.serial):
            print("could not reach feed before search", file=sys.stderr)
            return 4
        if not run_search(d, args.search):
            # stale surface (results grid/inbox) — reseed and retry once
            ensure_feed(d, args.serial)
            if not run_search(d, args.search):
                print("search did not produce results", file=sys.stderr)
                return 4
        print(f"search '{args.search}' -> results")

    deadline = time.time() + args.max_seconds
    likes = comments = follows = 0
    videos = 0
    max_videos = max(args.likes + args.comments + args.follows, 4)

    while (time.time() < deadline
           and videos < max_videos
           and (likes < args.likes or comments < args.comments
                or follows < args.follows)):
        if not on_video(d):
            if args.search:
                if not open_next_result(d, videos):
                    print("no more video results", file=sys.stderr)
                    break
            else:
                if not ensure_feed(d, args.serial):
                    print("lost the feed mid-run — aborting",
                          file=sys.stderr)
                    break
                scroll_feed(d)
                continue
        videos += 1
        if is_ad_or_skip(d):
            scroll_feed(d)
            continue

        acted = False
        if comments < args.comments and random.random() < 0.5:
            if comment_video(d, random.choice(comment_pool), args.dry):
                comments += 1
                acted = True
        if not acted and likes < args.likes:
            if like_video(d, args.dry):
                likes += 1
                acted = True
        if follows < args.follows:
            if follow_author(d, args.dry):
                follows += 1
        time.sleep(random.uniform(6, 14))
        if args.search:
            # go back to results grid for the next video
            d.press("back")
            time.sleep(2.5)
        else:
            scroll_feed(d)

    print(json.dumps({"likes": likes, "comments": comments,
                      "follows": follows, "videos": videos}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
