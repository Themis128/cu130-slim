#!/usr/bin/env python3
"""article_verify.py — verify a LinkedIn article/newsletter actually posted.

Checks the SocialAuto newsletter_issues row AND the live article URL.
Run from the WSL host (uses docker exec; no container deps).

Usage:
  article_verify.py SLUG_OR_ISSUE_ID [--json]

Exit codes: 0 published+live, 1 not published / URL dead, 2 row missing.
"""

import json
import subprocess
import sys
import urllib.request

PSQL = [
    "docker", "exec", "social-postgres", "psql",
    "-U", "social_user", "-d", "social_automation", "-t", "-A", "-F", "|",
    "-c",
]


def db_row(key: str):
    is_uuid = "-" in key and len(key) == 36
    col = "id" if is_uuid else "slug"
    q = (
        "select coalesce(status::text,''),coalesce(attempts,-1),"
        "coalesce(to_char(published_at,'YYYY-MM-DD\"T\"HH24:MI:SSZ'),''),"
        "coalesce(article_url,''),coalesce(left(last_error,300),'') "
        f"from newsletter_issues where {col}='{key}'"
    )
    out = subprocess.run(PSQL + [q], capture_output=True, text=True, timeout=30)
    line = out.stdout.strip()
    if not line:
        return None
    status, attempts, published_at, url, err = (line.split("|") + [""] * 5)[:5]
    return {
        "status": status,
        "attempts": int(attempts),
        "published_at": published_at,
        "article_url": url,
        "last_error": err,
    }


def url_alive(url: str) -> bool:
    if not url:
        return False
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception:
        try:
            req = urllib.request.Request(url,
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status == 200
        except Exception:
            return False


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    as_json = "--json" in sys.argv
    if not args:
        print(__doc__)
        return 2
    row = db_row(args[0])
    if row is None:
        print(json.dumps({"error": "issue not found", "key": args[0]})
              if as_json else f"issue not found: {args[0]}")
        return 2
    row["url_alive"] = url_alive(row["article_url"]) if row["article_url"] else None
    row["key"] = args[0]
    if as_json:
        print(json.dumps(row, indent=2))
    else:
        print(f"status      : {row['status']}  (attempts={row['attempts']})")
        print(f"published_at: {row['published_at'] or '-'}")
        print(f"article_url : {row['article_url'] or '-'}")
        if row["url_alive"] is not None:
            print(f"url_alive   : {row['url_alive']}")
        if row["last_error"]:
            print(f"last_error  : {row['last_error']}")
    ok = row["status"] == "published" and row["url_alive"] is not False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
