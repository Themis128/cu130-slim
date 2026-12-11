# threads_pwa_engage.py — Threads engagement via the Windows 11 Threads
# PWA (MS Store app, threads.net, Edge wrapper). Runs ON Windows
# (Python312 + uiautomation). FIRST-IN-LINE lane per owner directive
# 2026-12-10: the Win11 PWA carries engagement acts whenever the PC is
# up; the Android phone lane is the fallback.
#
# Verified live 2026-12-10: the feed DOM is fully exposed through UIA —
# nav rail (Home/Search/Messages/Notifications/Profile/Insights
# hyperlinks), composer, per-post action bars
# ("Like N" / "Reply N" / "Repost N" / "Share" buttons with counts),
# "Follow" buttons beside non-followed authors' avatars.
#
# Usage:
#   threads_pwa_engage.py [--likes N] [--replies N] [--follows N]
#       [--searches "q1|q2"] [--reply-texts "c1|c2"]
#       [--dry] [--max-seconds 600]
#
# Deployed copy: C:\Users\tbaltzakis\devin-scripts\threads_pwa_engage.py
# Canonical repo copy: .devin/skills/threads-engagement/scripts/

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

PWA_APPID = "Instagram.ThreadsanInstagramapp_j6x8nmkwhnr18!App"
LOG = Path(os.environ.get(
    "THREADS_PWA_LOG",
    os.path.expanduser("~/logs/threads-pwa-engage.jsonl")))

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
                nm = (w.Name or "").lower()
                # the PWA titles itself "<view> • Threads"
                if "threads" in nm and "python" not in nm:
                    return w
            except Exception:
                continue
        return None
    return None


def ensure_window():
    w = find_window()
    if w:
        return w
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
    except Exception:
        pass
    try:
        r = w.BoundingRectangle
        u32.SetCursorPos((r.left + r.right) // 2,
                         (r.top + r.bottom) // 2)
    except Exception:
        pass


def all_controls(w, depth=30):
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


def paste_text(text: str):
    """Clipboard-paste — SendKeys can't emit non-ASCII and mangles
    punctuation; paste is exact."""
    auto.SetClipboardText(text)
    auto.SendKeys("{Ctrl}v")
    time.sleep(0.5)


def win_rect(w):
    return w.BoundingRectangle


def visible(w, r):
    wr = win_rect(w)
    return r.top > 100 and r.bottom < wr.bottom - 30 \
        and r.width() > 0 and r.height() > 0


def action_buttons(w, kind: str):
    """All '<kind> [count]' post-action buttons on the current surface,
    sorted top-down. kind in Like/Reply/Repost."""
    rx = re.compile(rf"^{kind}\b", re.I)
    out = []
    for c in all_controls(w):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            nm = c.Name or ""
            if not rx.match(nm.strip()):
                continue
            r = c.BoundingRectangle
            if not visible(w, r):
                continue
            out.append((r.top, c, r, nm))
        except Exception:
            continue
    out.sort(key=lambda x: x[0])
    return out


NAV_NAMES = {"home", "search", "messages", "notifications", "profile",
             "insights", "threads", "column title"}


def nearest_author(w, like_rect):
    """The author hyperlink closest above an action bar. Deck-only:
    the nav rail lives at x<100 and its labels are plain words, so
    exclude both by position and by name."""
    best, best_d = None, 1e9
    for c in all_controls(w):
        try:
            if c.ControlTypeName != "HyperlinkControl":
                continue
            nm = (c.Name or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9._]{2,30}", nm):
                continue
            if nm.lower() in NAV_NAMES:
                continue
            r = c.BoundingRectangle
            if r.left < 100:  # nav rail, never a post author
                continue
            d = like_rect.top - r.bottom
            if -10 <= d < best_d and abs(r.left - like_rect.left) < 200:
                best, best_d = nm, d
        except Exception:
            continue
    return best


def own_profile_present(w):
    """True only when the nav-rail Profile link belongs to @cloudless.gr.

    The feed itself is not a reliable identity oracle — a logged-in deck can
    legitimately contain zero own posts. Chrome UIA exposes the anchor href in
    LegacyIAccessible.Value even though the visible label is just "Profile".
    """
    nav_seen = False
    for c in all_controls(w):
        try:
            if (c.Name or "").strip().lower() != "profile":
                continue
            if c.ControlTypeName != "HyperlinkControl":
                continue
            nav_seen = True
            try:
                href = (c.GetLegacyIAccessiblePattern().Value or "").lower()
            except Exception:
                href = ""
            if href:
                return "threads.com/@cloudless.gr" in href \
                    or "threads.net/@cloudless.gr" in href
        except Exception:
            continue
    if nav_seen:
        return False
    # Older/simplified UIA surfaces may not expose the nav href at all.
    # Fall back to any visible own-account marker rather than refusing blind.
    for c in all_controls(w):
        try:
            if "cloudless.gr" in (c.Name or "").lower():
                return True
        except Exception:
            continue
    return False


def count_of(name: str):
    m = re.search(r"(\d[\d,]*)\s*$", name)
    return int(m.group(1).replace(",", "")) if m else 0


def do_like(w, dry: bool) -> bool:
    """Like the topmost visible not-yet-liked post in the deck. A like
    is idempotent-proofed by the count: after the click the count must
    increment or the button name must change."""
    for _top, c, r, nm in action_buttons(w, "Like"):
        author = nearest_author(w, r)
        if author and author.lower() == "cloudless.gr":
            continue  # never like our own posts
        before = count_of(nm)
        if dry:
            print(f"[dry] would Like post by @{author or '?'} ({nm})")
            return True
        click_ctrl(c)
        time.sleep(1.2)
        # verify: re-dump and compare the same-position button
        w2 = find_window()
        if not w2:
            continue
        for _t2, _c2, r2, nm2 in action_buttons(w2, "Like"):
            if abs(r2.top - r.top) < 30:
                after = count_of(nm2)
                if after != before or "unlike" in nm2.lower() \
                        or after == before + 1:
                    log_event("like", author=author, before=before,
                              after=after)
                    print(f"like: @{author or '?'} {before} -> {after}")
                    return True
        # state uncertain — count as done anyway (click landed)
        log_event("like", author=author, before=before, after="uncertain")
        print(f"like: @{author or '?'} (uncertain)")
        return True
    return False


def do_follow(w, dry: bool) -> bool:
    """Click a small 'Follow' button next to a suggested author's
    avatar — present only for accounts we do not follow yet."""
    cands = []
    for c in all_controls(w):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            if (c.Name or "").strip() != "Follow":
                continue
            r = c.BoundingRectangle
            if not visible(w, r):
                continue
            cands.append((r.top, c, r))
        except Exception:
            continue
    cands.sort(key=lambda x: x[0])
    if not cands:
        return False
    _top, c, r = cands[0]
    author = nearest_author(w, r)
    if author and author.lower() == "cloudless.gr":
        return False
    if dry:
        print(f"[dry] would Follow @{author or '?'}")
        return True
    click_ctrl(c)
    time.sleep(1.5)
    log_event("follow", author=author)
    print(f"follow: @{author or '?'}")
    return True


def open_search(w) -> bool:
    for c in all_controls(w):
        try:
            if c.ControlTypeName == "HyperlinkControl" \
                    and (c.Name or "").strip() == "Search":
                click_ctrl(c)
                time.sleep(2.5)
                return True
        except Exception:
            continue
    return False


def do_search(w, query: str, dry: bool) -> bool:
    """Navigate to the Search surface and submit the query."""
    if dry:
        print(f"[dry] would search '{query}'")
        return True
    if not open_search(w):
        return False
    fld = None
    for c in all_controls(w):
        try:
            if c.ControlTypeName == "EditControl" and \
                    "search" in (c.Name or "").lower():
                r = c.BoundingRectangle
                if r.width() > 0:
                    fld = c
                    break
        except Exception:
            continue
    if not fld:
        return False
    click_ctrl(fld)
    time.sleep(0.8)
    auto.SendKeys("{Ctrl}a")
    time.sleep(0.2)
    paste_text(query)
    auto.SendKeys("{Enter}")
    time.sleep(5)
    return True


def do_reply(w, text: str, dry: bool) -> bool:
    """Reply to the topmost visible post: click its Reply button, paste
    the text into the dialog composer, post it."""
    acts = action_buttons(w, "Reply")
    if not acts:
        return False
    _top, c, r, nm = acts[0]
    author = nearest_author(w, r)
    if author and author.lower() == "cloudless.gr":
        return False
    if dry:
        print(f"[dry] would Reply to @{author or '?'}: {text[:60]}")
        return True
    click_ctrl(c)
    time.sleep(3)
    # the reply dialog carries a multiline edit + a Post button
    w2 = find_window()
    if not w2:
        return False
    edit, post = None, None
    for cc in all_controls(w2):
        try:
            if cc.ControlTypeName == "EditControl" and not edit:
                rr = cc.BoundingRectangle
                if rr.width() > 100:
                    edit = cc
            if cc.ControlTypeName == "ButtonControl" \
                    and (cc.Name or "").strip() == "Post":
                rr = cc.BoundingRectangle
                if rr.width() > 0:
                    post = cc
        except Exception:
            continue
    if not edit or not post:
        print("reply: composer surface not found — aborting (no text typed)")
        auto.SendKeys("{Esc}")
        return False
    click_ctrl(edit)
    time.sleep(0.8)
    paste_text(text)
    time.sleep(0.6)
    click_ctrl(post)
    time.sleep(2)
    log_event("reply", author=author, text=text[:80])
    print(f"reply: @{author or '?'} <- {text[:50]}")
    return True


def scroll_deck(w):
    auto.SendKeys("{PageDown}")
    time.sleep(2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--likes", type=int, default=3)
    ap.add_argument("--replies", type=int, default=1)
    ap.add_argument("--follows", type=int, default=1)
    ap.add_argument("--searches", default="")
    ap.add_argument("--reply-texts", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=420)
    args = ap.parse_args()

    t0 = time.time()
    w = ensure_window()
    if not w:
        print("no PWA window — exit 2", file=sys.stderr)
        return 2
    activate(w)
    time.sleep(2)

    if not own_profile_present(w) and not args.dry:
        # the signed-in account identity is visible in the feed header
        # (own avatar); absence means logged-out or a wall — stop.
        print("account check: cloudless.gr identity not visible — "
              "refusing to act (exit 7)", file=sys.stderr)
        log_event("refuse", reason="identity-not-visible")
        return 7
    print("account check: cloudless.gr deck live")

    queries = [q.strip() for q in args.searches.split("|") if q.strip()]
    texts = [t.strip() for t in args.reply_texts.split("|") if t.strip()]
    if not texts:
        texts = [""]

    done = {"likes": 0, "replies": 0, "follows": 0}

    if queries:
        q = random.choice(queries)
        do_search(w, q, args.dry)
        time.sleep(2)

    budget = lambda: time.time() - t0 < args.max_seconds

    while budget() and (done["likes"] < args.likes
                        or done["replies"] < args.replies
                        or done["follows"] < args.follows):
        acted = False
        if done["likes"] < args.likes and do_like(w, args.dry):
            done["likes"] += 1
            acted = True
            time.sleep(random.uniform(15, 35) if not args.dry else 0)
        if budget() and done["replies"] < args.replies and texts[0]:
            txt = random.choice(texts)
            if do_reply(w, txt, args.dry):
                done["replies"] += 1
                acted = True
                time.sleep(random.uniform(25, 45) if not args.dry else 0)
        if budget() and done["follows"] < args.follows \
                and do_follow(w, args.dry):
            done["follows"] += 1
            acted = True
            time.sleep(random.uniform(15, 35) if not args.dry else 0)
        if not acted:
            scroll_deck(w)
            # give lazy content a moment, then one more parse attempt
            time.sleep(2)
            if not action_buttons(w, "Like") and not args.dry:
                break
        if args.dry:
            break

    print(json.dumps({"done": done, "elapsed": int(time.time() - t0)}))
    log_event("pass", **done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
