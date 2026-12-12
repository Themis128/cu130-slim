#!/usr/bin/env python3
"""inbox-triage-ops — report intent-triage state from inbox_snapshots.

Reads the durable triage output written by inbox_snapshot.capture()
(meta.intent per row) straight from postgres — no API auth needed.
Sections: last batch freshness, intent distribution, unread-but-untriaged,
and recent business/question ("hot") threads.

Usage:
    inbox_triage_report.py [--json] [--hours N] [--limit N]
    inbox_triage_report.py --watch          # ARMED/STALE/DEAD verdict line
"""
import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime

PG = ["docker", "exec", "social-postgres", "psql", "-U", "social_user",
      "-d", "social_automation", "-tA", "-c"]

# Beat cadence is 6h; triage data older than this means capture is dead.
STALE_HOURS = 7
HOT_INTENTS = ("business", "question")


def _psql(sql: str) -> str:
    out = subprocess.run(PG + [sql], capture_output=True, text=True, timeout=30)
    return out.stdout.strip() or out.stderr.strip()[:200]


def _rows(sql: str) -> list[list[str]]:
    return [r.split("|") for r in _psql(sql).splitlines() if "|" in r]


def latest_batch() -> tuple[str, str, int] | None:
    rows = _rows(
        "SELECT batch_id::text, max(captured_at)::text, count(*) "
        "FROM inbox_snapshots GROUP BY batch_id "
        "ORDER BY max(captured_at) DESC LIMIT 1;"
    )
    return (rows[0][0], rows[0][1], int(rows[0][2])) if rows else None


def intent_dist(batch_id: str) -> list[list[str]]:
    return _rows(
        "SELECT coalesce(meta->>'intent','(none)'), count(*) "
        f"FROM inbox_snapshots WHERE batch_id='{batch_id}' "
        "GROUP BY 1 ORDER BY 2 DESC;"
    )


def unread_untriaged(batch_id: str) -> list[list[str]]:
    return _rows(
        "SELECT platform, count(*) FROM inbox_snapshots "
        f"WHERE batch_id='{batch_id}' AND unread AND thread_id IS NOT NULL "
        "AND preview IS NOT NULL AND meta->>'intent' IS NULL GROUP BY 1;"
    )


def hot_threads(hours: int, limit: int) -> list[list[str]]:
    intents = ", ".join(f"'{i}'" for i in HOT_INTENTS)
    return _rows(
        "SELECT platform, sender_name, meta->>'intent', "
        "left(coalesce(preview,''),60), last_activity_at::text "
        "FROM inbox_snapshots "
        f"WHERE meta->>'intent' IN ({intents}) "
        f"AND captured_at > now() - interval '{hours} hours' "
        "ORDER BY captured_at DESC "
        f"LIMIT {limit};"
    )


def batch_age_hours(captured_at: str) -> float | None:
    try:
        ts = datetime.fromisoformat(captured_at.replace(" ", "T"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return (datetime.now(UTC) - ts).total_seconds() / 3600
    except ValueError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--watch", action="store_true",
                    help="single ARMED/STALE/DEAD verdict line")
    ap.add_argument("--hours", type=int, default=24, help="hot-thread lookback")
    ap.add_argument("--limit", type=int, default=15)
    args = ap.parse_args()

    batch = latest_batch()
    if batch is None:
        print("DEAD: no inbox_snapshots rows — capture never ran")
        return 2
    batch_id, captured_at, n_rows = batch
    age = batch_age_hours(captured_at)

    if args.watch:
        if age is None:
            verdict = "DEAD"
        elif age <= STALE_HOURS:
            verdict = "ARMED"
        elif age <= STALE_HOURS * 2:
            verdict = "STALE"
        else:
            verdict = "DEAD"
        print(f"{verdict}: last batch {batch_id[:8]} captured {captured_at} "
              f"({age:.1f}h ago)" if age is not None else f"{verdict}: {captured_at}")
        return 0 if verdict == "ARMED" else 1

    report = {
        "batch_id": batch_id,
        "captured_at": captured_at,
        "age_hours": round(age, 2) if age is not None else None,
        "rows": n_rows,
        "intent_dist": dict(intent_dist(batch_id)),
        "unread_untriaged": dict(unread_untriaged(batch_id)),
        "hot_threads": [
            {"platform": r[0], "sender": r[1], "intent": r[2],
             "preview": r[3], "last_activity_at": r[4]}
            for r in hot_threads(args.hours, args.limit)
        ],
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"batch {batch_id[:8]} — {n_rows} rows, captured {captured_at}"
          + (f" ({age:.1f}h ago)" if age is not None else ""))
    print("\nintent distribution:")
    for intent, count in intent_dist(batch_id):
        print(f"  {intent}: {count}")
    untriaged = unread_untriaged(batch_id)
    print("\nunread but untriaged (classifier skipped/failed):")
    for platform, count in untriaged:
        print(f"  {platform}: {count}")
    if not untriaged:
        print("  (none)")
    print(f"\nhot threads (business/question, last {args.hours}h):")
    for r in hot_threads(args.hours, args.limit):
        print(f"  {r[4][:16]} {r[0]:<18} {r[1] or '?':<20} [{r[2]}] {r[3]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
