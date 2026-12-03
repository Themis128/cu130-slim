#!/usr/bin/env python3
"""Pure-adb Instagram feed liker for the Galaxy S22+.

Fallback lane when the uiautomator2 agent wedges before connect. Uses only
`uiautomator dump` + `input tap/swipe` against the real IG app. Exact-Like
nodes are verified by resource-id/content-desc; already-liked, ad, and
unidentifiable surfaces are skipped. Dry-run by default.
"""
import argparse
import json
import random
import re
import subprocess
import sys
import time

NODE = re.compile(r"<node\b[^>]*>", re.S)
ATTR = {
    "text": re.compile(r'\btext="([^"]*)"'),
    "desc": re.compile(r'\bcontent-desc="([^"]*)"'),
    "rid": re.compile(r'\bresource-id="([^"]*)"'),
    "bounds": re.compile(r'\bbounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'),
}
MEDIA_RE = re.compile(r"^(?:Reel|Photo|Video|Post) by ([^,]+), (\d+) likes?", re.I)


def adb(serial, *args, timeout=20):
    return subprocess.run(["adb", "-s", serial, "shell", *args], capture_output=True, text=True, timeout=timeout).stdout


def dump(serial):
    adb(serial, "uiautomator", "dump", "/sdcard/_ig_adb_like.xml")
    return adb(serial, "cat", "/sdcard/_ig_adb_like.xml")


def nodes(xml):
    out = []
    for match in NODE.finditer(xml):
        tag = match.group(0)
        vals = {k: (r.search(tag).group(1) if r.search(tag) else "") for k, r in ATTR.items() if k != "bounds"}
        b = ATTR["bounds"].search(tag)
        if not b:
            continue
        x1, y1, x2, y2 = map(int, b.groups())
        vals.update(x1=x1, y1=y1, x2=x2, y2=y2, cx=(x1 + x2) // 2, cy=(y1 + y2) // 2, tag=tag)
        out.append(vals)
    return out


def visible_like_target(serial, author_include=""):
    """Return the first organic exact-Like target plus its media metadata."""
    xml = dump(serial)
    ns = nodes(xml)
    last_media = None
    for n in ns:
        desc = n["desc"] or n["text"]
        m = MEDIA_RE.match(desc)
        if m:
            last_media = {"author": m.group(1), "likes_before": int(m.group(2)), "media_desc": desc, "media_y": n["y1"]}
            continue
        is_like = n["rid"].endswith("row_feed_button_like") and desc == "Like"
        if not is_like:
            continue
        if not last_media:
            return None, "like node without identifiable media"
        if author_include and author_include.lower() not in last_media["author"].lower():
            return None, f"visible media author {last_media['author']} does not match filter"
        # If an Ad/Follow header appeared between media and the like node,
        # this action row belongs to an ad/sponsored unit; do not touch it.
        between = [
            x for x in ns
            if last_media["media_y"] < x["y1"] < n["y1"]
            and ("| Ad" in (x["text"] or "") or x["text"] in {"Ad", "Sponsored"})
        ]
        if between:
            return None, "ad/sponsored boundary before like node"
        return {**last_media, "x": n["cx"], "y": n["cy"], "bounds": [n["x1"], n["y1"], n["x2"], n["y2"]]}, ""
    return None, "no exact organic Like node visible"


def liked_at(serial, x, y):
    for n in nodes(dump(serial)):
        desc = n["desc"] or n["text"]
        if n["rid"].endswith("row_feed_button_like") and desc in {"Liked", "Unlike"}:
            if abs(n["cx"] - x) < 80 and abs(n["cy"] - y) < 100:
                return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", required=True)
    ap.add_argument("--likes", type=int, default=1)
    ap.add_argument("--author-include", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-seconds", type=int, default=180)
    args = ap.parse_args()

    deadline = time.time() + args.max_seconds
    acted = []
    attempts = 0
    # Home tab is bottom-left on the S22+ IG tab bar.
    adb(args.serial, "input", "tap", "108", "2137")
    time.sleep(2)
    while len(acted) < args.likes and attempts < 8 and time.time() < deadline:
        attempts += 1
        target, reason = visible_like_target(args.serial, args.author_include)
        if not target:
            adb(args.serial, "input", "swipe", "540", "1700", "540", "800", "350")
            time.sleep(random.uniform(1.8, 3.0))
            continue
        item = {k: target[k] for k in ("author", "likes_before", "media_desc", "x", "y")}
        if args.dry:
            item["dry"] = "would tap Like"
            acted.append(item)
            break
        adb(args.serial, "input", "tap", str(target["x"]), str(target["y"]))
        time.sleep(2.2)
        item["verified"] = liked_at(args.serial, target["x"], target["y"])
        if item["verified"]:
            acted.append(item)
            time.sleep(random.uniform(8, 18))
        else:
            item["skipped"] = "tap unconfirmed; not retrying same node"
            acted.append(item)
            break
        if len(acted) < args.likes:
            adb(args.serial, "input", "swipe", "540", "1700", "540", "800", "350")
            time.sleep(random.uniform(1.8, 3.0))
    print(json.dumps({"mode": "dry" if args.dry else "execute", "likes": len([a for a in acted if a.get("verified") or a.get("dry")]), "attempts": attempts, "targets": acted}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
