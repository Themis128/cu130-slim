# tt_pwa_engage.py — TikTok engagement via the Windows 11 TikTok PWA
# (Edge minimal-ui app, tiktok.com). Runs ON Windows (Python312 +
# uiautomation). Mirrors tiktok_phone_engage.py semantics for the
# scheduled lane — no phone foreground contention.
#
# Verified live 2026-12-09: the PWA exposes the full DOM through UIA —
# nav (For You/Explore/Search Edit), video rail buttons
# ("Like video N likes", "Read or add comments N comments",
# "Share video N shares"), author links, comment box.
#
# Usage:
#   tt_pwa_engage.py [--likes N] [--comments N] [--follows N]
#       [--searches "q1|q2"] [--comment-texts "c1|c2"]
#       [--dry] [--max-seconds 600]
#
# Deployed copy: C:\Users\tbaltzakis\devin-scripts\tt_pwa_engage.py
# Canonical repo copy: .devin/skills/tiktok-engagement/scripts/

import argparse
import ctypes
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import uiautomation as auto

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PWA_APPID = ("BytedancePte.Ltd.TikTok_6yccndn6064se!App")
WINDOW_MATCH = "tiktok.com"  # window title contains site name 'TikTok'
LOG = Path(os.environ.get(
    "TIKTOK_PWA_LOG",
    os.path.expanduser("~/logs/tiktok-pwa-engage.jsonl")))
SUGGESTIONS_LOG = Path(os.environ.get(
    "TIKTOK_SUGGESTIONS_LOG",
    os.path.expanduser("~/logs/tiktok-search-suggestions.jsonl")))

u32 = ctypes.windll.user32


def log_event(kind: str, **kw):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "kind": kind, **kw},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass


def find_window():
    for _attempt in range(3):
        try:
            children = auto.GetRootControl().GetChildren()
        except Exception:
            time.sleep(1)
            continue
        for w in children:
            try:
                if w.Name and "tiktok" in w.Name.lower():
                    return w
            except Exception:
                continue
        return None
    return None


def ensure_window():
    w = find_window()
    if w:
        return w
    # launch the PWA via its AppsFolder id
    subprocess.Popen(
        ["explorer.exe", f"shell:AppsFolder\\{PWA_APPID}"],
        creationflags=0x08000000)  # CREATE_NO_WINDOW
    for _ in range(30):
        time.sleep(2)
        w = find_window()
        if w:
            return w
    return None


def activate(w):
    try:
        w.SetActive()
        w.SetFocus()
    except Exception:
        pass
    r = w.BoundingRectangle
    u32.SetCursorPos((r.left + r.right) // 2, (r.top + r.bottom) // 2)


def all_controls(w, depth=30):
    """Flattened (control, rect-str) walk of the window's UIA tree."""
    out = []

    def walk(c, d):
        if d <= 0 or len(out) > 4000:
            return
        out.append(c)
        try:
            for ch in c.GetChildren():
                walk(ch, d - 1)
        except Exception:
            pass

    walk(w, depth)
    return out


def find_named(w, pattern: str, kinds=None, topmost=True):
    """Controls whose Name matches regex `pattern`. kinds = set of
    ControlTypeName to restrict (default Button/Edit/Hyperlink/Text)."""
    rx = re.compile(pattern, re.I)
    cands = []
    for c in all_controls(w):
        try:
            ct = c.ControlTypeName
            if kinds and ct not in kinds:
                continue
            name = c.Name or ""
            if rx.search(name):
                r = c.BoundingRectangle
                if r.width() <= 0 or r.height() <= 0:
                    continue
                cands.append((r.top, ct, c, r))
        except Exception:
            continue
    cands.sort(key=lambda x: x[0])
    return cands[0][2] if cands else None


def center(rect):
    return ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)


def click_ctrl(c):
    r = c.BoundingRectangle
    x, y = center(r)
    u32.SetCursorPos(x, y)
    time.sleep(0.15)
    u32.mouse_event(0x0002, 0, 0, 0, None)  # LEFTDOWN
    u32.mouse_event(0x0004, 0, 0, 0, None)  # LEFTUP
    time.sleep(0.4)


def type_text(w, text: str):
    """Click the Search edit, paste the query via clipboard (SendKeys
    can't emit non-ASCII — Greek queries need this), then caller
    submits."""
    fld = find_named(w, r"^Search$|search", kinds={"EditControl"})
    if not fld:
        return False
    try:
        auto.SetClipboardText(text)
    except Exception:
        return False
    click_ctrl(fld)
    time.sleep(0.6)
    auto.SendKeys("{Ctrl}a")
    time.sleep(0.2)
    auto.SendKeys("{Ctrl}v")
    time.sleep(0.8)
    return True


def page_texts(w):
    out = []
    for c in all_controls(w):
        try:
            n = (c.Name or "").strip()
            if 2 <= len(n) <= 120:
                out.append(n)
        except Exception:
            pass
    return out


def joined_texts(w):
    return " | ".join(dict.fromkeys(page_texts(w)))


def harvest_suggestions(w, query: str):
    """Collect suggestion rows under 'Related searches'/'Others
    searched' headers while the search field is focused."""
    texts = page_texts(w)
    sugg, seen = [], False
    skip = {"see more", "refresh", "more", "close", "search", "videos",
            "top", "users", "photos", "sounds", "live"}
    for t in texts:
        low = t.lower()
        if "related" in low or "others searched" in low or "may like" in low:
            seen = True
            continue
        if seen and low not in skip and not t.startswith("@") \
                and t not in sugg:
            sugg.append(t)
        if len(sugg) >= 20:
            break
    if sugg:
        try:
            SUGGESTIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
            with SUGGESTIONS_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "query": query, "suggestions": sugg[:20]},
                    ensure_ascii=False) + "\n")
        except OSError:
            pass


def run_search(w, query: str, dry: bool) -> bool:
    """Focus Search field -> type -> submit (Enter or Search button)."""
    if dry:
        print(f"[dry] would search '{query}'")
        return True
    if not type_text(w, query):
        return False
    time.sleep(1.2)
    harvest_suggestions(w, query)
    # submit: prefer a clickable 'Search' button; Enter works on web
    btn = find_named(w, r"^Search$", kinds={"ButtonControl"})
    if btn:
        click_ctrl(btn)
    else:
        auto.SendKeys("{Enter}")
    time.sleep(5)
    # masonry cards lazy-load — scroll until 'Watch in full screen'
    # buttons appear or we give up (~20s)
    deadline = time.time() + 20
    while time.time() < deadline and not _on_results(w):
        auto.SendKeys("{PageDown}")
        time.sleep(2.5)
    jt = joined_texts(w)
    return _on_results(w) or (
        not find_named(w, r"edit profile", kinds={"ButtonControl"})
        and ("videos" in jt.lower()
             or query[:12].lower() in jt.lower()))


def open_video_result(w, index: int) -> bool:
    """Click the index-th 'Watch in full screen' card — the dedicated
    video-open button on web search results (masonry layout)."""
    cands = []
    for c in all_controls(w):
        try:
            if c.ControlTypeName == "ButtonControl" and \
                    "watch in full screen" in (c.Name or "").lower():
                r = c.BoundingRectangle
                if r.width() > 80:
                    cands.append((r.top, r.left, c))
        except Exception:
            continue
    cands.sort(key=lambda x: (x[0], x[1]))
    if not cands:
        return False
    pick = cands[min(index, len(cands) - 1)]
    click_ctrl(pick[2])
    time.sleep(4)
    jt = joined_texts(w)
    return "like video" in jt.lower() or "comments" in jt.lower()


def like_video(w, dry: bool) -> bool:
    btn = find_named(w, r"like video", kinds={"ButtonControl"})
    if not btn:
        return False
    name = btn.Name or ""
    if "liked" in name.lower():
        return False
    if dry:
        print(f"[dry] would like ({name[:40]})")
        return True
    click_ctrl(btn)
    time.sleep(2)
    btn2 = find_named(w, r"like video|video liked", kinds={"ButtonControl"})
    ok = bool(btn2 and ("liked" in (btn2.Name or "").lower()
                        or "likes" in (btn2.Name or "").lower()))
    # count bump is weak evidence; presence is enough — log and move on
    print(f"like -> {'OK' if ok else 'unconfirmed'} ({name[:40]})")
    log_event("like", ok=ok)
    return True


def comment_video(w, text: str, dry: bool) -> bool:
    btn = find_named(w, r"comments", kinds={"ButtonControl"})
    if not btn:
        return False
    if dry:
        print(f"[dry] would comment '{text[:40]}…'")
        return True
    click_ctrl(btn)
    time.sleep(3)
    # comment box: EditControl near the comments panel
    fld = None
    for c in all_controls(w):
        try:
            if c.ControlTypeName == "EditControl" and \
                    (c.Name or "") != "Search":
                r = c.BoundingRectangle
                if r.width() > 50:
                    fld = c
                    break
        except Exception:
            continue
    if not fld:
        auto.SendKeys("{Esc}")
        return False
    click_ctrl(fld)
    time.sleep(0.5)
    try:
        auto.SetClipboardText(text)
        auto.SendKeys("{Ctrl}a")
        time.sleep(0.2)
        auto.SendKeys("{Ctrl}v")
    except Exception:
        fld.SendKeys(text, interval=0.02)
    time.sleep(0.8)
    # web TikTok: Enter posts the comment
    auto.SendKeys("{Enter}")
    time.sleep(2.5)
    print(f"comment -> posted '{text[:40]}…'")
    log_event("comment", text=text[:80])
    return True


def follow_author(w, dry: bool) -> bool:
    """Author link -> profile -> Follow button."""
    author = None
    for c in all_controls(w):
        try:
            if c.ControlTypeName == "HyperlinkControl":
                n = c.Name or ""
                r = c.BoundingRectangle
                # author handle links sit above the action rail
                badge = {"live", "shop", "series", "events", "following",
                         "for you", "explore", "following"}
                if r.top > 500 and "@" not in n and len(n) < 60 and \
                        n.strip().lower() not in badge and \
                        not any(b in n.lower() for b in
                                ("watch more", "category", "sound",
                                 "hashtag", "location")):
                    author = c
                    break
        except Exception:
            continue
    if not author:
        return False
    if dry:
        print(f"[dry] would follow via '{(author.Name or '')[:40]}'")
        return True
    click_ctrl(author)
    time.sleep(4)
    btn = find_named(w, r"^Follow$|^Following$", kinds={"ButtonControl"})
    if not btn:
        auto.SendKeys("{Esc}")
        return False
    if "follow" in (btn.Name or "").lower() and \
            "following" not in (btn.Name or "").lower():
        click_ctrl(btn)
        time.sleep(2)
        print("follow -> OK")
        log_event("follow", ok=True)
        return True
    auto.SendKeys("{Esc}")
    return False


def _on_results(w) -> bool:
    # own profile also shows 'Watch in full screen' buttons on the
    # Videos tab — never treat it as a results surface
    if find_named(w, r"edit profile", kinds={"ButtonControl"}):
        return False
    return bool(find_named(w, r"watch in full screen",
                           kinds={"ButtonControl"}))


def back_to_results(w):
    """Return to the search-results masonry from a video/profile view:
    Esc for modals, browser Back for real navigation, then scroll."""
    deadline = time.time() + 15
    while time.time() < deadline and not _on_results(w):
        auto.SendKeys("{Esc}")
        time.sleep(1.2)
        if _on_results(w):
            break
        back = find_named(w, r"^Back$", kinds={"ButtonControl"})
        if back:
            click_ctrl(back)
            time.sleep(2.5)
        else:
            # no on-page Back — browser-back key (VK_BROWSER_BACK)
            auto.SendKeys("{BrowserBack}")
            time.sleep(2.5)
            if not _on_results(w):
                break
    if _on_results(w):
        auto.SendKeys("{PageDown}")
        time.sleep(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--likes", type=int, default=5)
    ap.add_argument("--comments", type=int, default=2)
    ap.add_argument("--follows", type=int, default=2)
    ap.add_argument("--searches", default=None)
    ap.add_argument("--comment-texts", default=None)
    ap.add_argument("--comment-text",
                    default="Interesting — following this space closely")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=600)
    args = ap.parse_args()

    queries = ([q.strip() for q in args.searches.split("|") if q.strip()]
               if args.searches else [None])
    comments_pool = ([c.strip() for c in args.comment_texts.split("|")
                      if c.strip()]
                     if args.comment_texts else [args.comment_text])

    w = ensure_window()
    if not w:
        print("TikTok PWA window not found", file=sys.stderr)
        return 2
    activate(w)
    time.sleep(2)

    # stranded on profile/video page? get back to a surface with search
    # ('For You' is a ButtonControl on the profile page, Hyperlink on feed)
    if not find_named(w, r"^Search$", kinds={"EditControl"}):
        fy = find_named(w, r"for you",
                        kinds={"HyperlinkControl", "ButtonControl"})
        if fy:
            click_ctrl(fy)
            time.sleep(3)

    query = random.choice(queries) if queries else None
    if query and not run_search(w, query, args.dry):
        print("search did not produce results", file=sys.stderr)
        return 4
    if query:
        print(f"search '{query}' -> results")

    deadline = time.time() + args.max_seconds
    likes = comments = follows = videos = 0
    max_videos = max(args.likes + args.comments + args.follows, 4)

    while (time.time() < deadline and videos < max_videos
           and (likes < args.likes or comments < args.comments
                or follows < args.follows)):
        # never act on our own profile surface
        if find_named(w, r"edit profile", kinds={"ButtonControl"}):
            fy = find_named(w, r"for you",
                            kinds={"HyperlinkControl", "ButtonControl"})
            if fy:
                click_ctrl(fy)
                time.sleep(3)
            if find_named(w, r"edit profile",
                          kinds={"ButtonControl"}):
                print("stuck on own profile — abort", file=sys.stderr)
                break
        if not open_video_result(w, videos):
            # already on a result video? rail presence counts as opened
            if "like video" in joined_texts(w).lower():
                pass
            else:
                # recover to the masonry and retry once before giving up
                back_to_results(w)
                auto.SendKeys("{PageDown}")
                time.sleep(2)
                if not open_video_result(w, videos) and \
                        "like video" not in joined_texts(w).lower():
                    if videos == 0 and query:
                        print("no video results", file=sys.stderr)
                    break
        videos += 1

        acted = False
        if comments < args.comments and random.random() < 0.5:
            if comment_video(w, random.choice(comments_pool), args.dry):
                comments += 1
                acted = True
        if not acted and likes < args.likes:
            if like_video(w, args.dry):
                likes += 1
                acted = True
        if follows < args.follows:
            if follow_author(w, args.dry):
                follows += 1
        if videos < max_videos:
            back_to_results(w)

    print(json.dumps({"likes": likes, "comments": comments,
                      "follows": follows, "videos": videos}))
    log_event("pass", likes=likes, comments=comments,
              follows=follows, videos=videos, query=query,
              dry=args.dry)
    return 0


if __name__ == "__main__":
    sys.exit(main())
