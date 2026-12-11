#!/usr/bin/env python3
"""engagement_act_recorder.py — record phone-ADB/PWA engagement acts into
the SocialAuto engagement_actions table so the central brain, analytics and
the 7d engagement stats can SEE them.

Phone/PWA lanes (threads_pwa_engage, fb_phone_engage, ig_phone_engage,
tiktok phone) perform REAL acts the APIs cannot — but historically never
wrote them back, so the brain scored those channels as dead. This recorder
closes that blind spot: wrappers pipe the pass's act lines here.

Usage:
  tail-of-pass-output | engagement_act_recorder.py --platform threads --lane threads-pwa-engage

Parsed act line shapes (verified against the lane scripts 2026-12-12):
  like: @author ...        like -> OK          follow: @author
  comment -> OK            reply: @author      comment: @author

Never fails the caller: all errors are swallowed, exit is always 0 —
a recording outage must never break an engagement lane.
"""

import argparse
import json
import re
import subprocess
import sys

ACT_RE = re.compile(
    r"^(?:\[dry\] would )?(like|follow|comment|reply|repost)\s*[:\->]+\s*@?([\w.\-]+)?", re.I
)


def sql_escape(s: str) -> str:
    return s.replace("'", "''")


def insert_act(platform: str, action: str, author: str, lane: str, post_id: str) -> bool:
    meta = json.dumps({"source": "phone-pwa-lane", "lane": lane, "recorded_by": "engagement_act_recorder"})
    sql = (
        "INSERT INTO engagement_actions "
        "(id, platform, target_post_id, target_author, action, score, jitter_seconds, status, acted_at, created_at, meta_data) "
        "VALUES (gen_random_uuid(), "
        f"'{sql_escape(platform)}', '{sql_escape(post_id)}', '{sql_escape(author)}', '{sql_escape(action)}', "
        f"0, 0, 'acted', now(), now(), '{sql_escape(meta)}'::jsonb);\n"
    )
    try:
        r = subprocess.run(
            ["docker", "exec", "-i", "social-postgres", "sh", "-c",
             "psql -U $POSTGRES_USER -d $POSTGRES_DB -q -v ON_ERROR_STOP=1"],
            input=sql.encode(), capture_output=True, timeout=30,
        )
        if r.returncode != 0:
            sys.stderr.write(f"act-recorder insert rc={r.returncode}: {r.stderr.decode()[:160]}\n")
        return r.returncode == 0
    except Exception as exc:
        sys.stderr.write(f"act-recorder insert error: {exc}\n")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True)
    ap.add_argument("--lane", default="unknown")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    recorded = skipped = 0
    for line in sys.stdin:
        line = line.strip()
        m = ACT_RE.match(line)
        if not m:
            continue
        if line.startswith("[dry]"):
            continue
        if "unconfirmed" in line or "no Post button" in line:
            continue
        action = m.group(1).lower()
        if action == "reply":
            action = "comment"
        author = m.group(2)
        if author and author.lower() in ("ok", "unconfirmed", "no", "would"):
            author = None
        author = author or f"unknown-{args.platform}-feed"
        post_id = f"lane:{args.lane}:{action}:{author}"
        if args.dry:
            print(f"[dry] would record {args.platform}/{action} @{author}")
            continue
        if insert_act(args.platform, action, author, args.lane, post_id):
            recorded += 1
        else:
            skipped += 1
    print(f"act-recorder: {args.platform} recorded={recorded} skipped={skipped}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
