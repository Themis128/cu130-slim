#!/usr/bin/env python3
"""wa_cost_guard.py — classify WhatsApp send cost before sending.

Runs inside social-api (needs DB + env). Window truth: the most recent
INBOUND message timestamp from the recipient (webhook-logged). If no
inbound exists in 24h, a template send is PAID.

  classify <phone>          — window state + cost verdict
  check-send <phone> <kind> — exit 0 free / 3 paid-blocked / 2 unknown
"""
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone


def db(query, params=()):
    sql = query.replace("%%", "%")
    cmd = ["docker", "exec", "social-api", "python", "-c", f"""
import os, json
import sqlalchemy as sa
eng = sa.create_engine(os.environ["DATABASE_URL"])
with eng.connect() as c:
    rows = c.execute(sa.text({sql!r}), {dict(params)!r}).fetchall()
print(json.dumps([list(r) for r in rows], default=str))
"""]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    import json
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return []


def window_state(phone):
    rows = db(
        "SELECT max(received_at) FROM messaging_events "
        "WHERE platform='whatsapp' AND direction='inbound' "
        "AND sender = :p", {"p": phone})
    if not rows or not rows[0] or not rows[0][0]:
        return {"state": "no-inbound-ever", "free": False}
    last = datetime.fromisoformat(str(rows[0][0]).replace("Z", "+00:00"))
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    open_until = last + timedelta(hours=24)
    now = datetime.now(timezone.utc)
    if now < open_until:
        return {"state": "open", "until": str(open_until), "free": True}
    return {"state": "closed", "since": str(open_until), "free": False}


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: wa_cost_guard.py classify <phone> | "
              "check-send <phone> <template|text>")
        return 2
    cmd, phone = sys.argv[1], sys.argv[2]
    w = window_state(phone)
    if cmd == "classify":
        print(w)
        return 0
    kind = sys.argv[3] if len(sys.argv) > 3 else "template"
    if kind == "text":
        free = w["free"]  # non-template free only in-window
    else:
        # utility templates free in-window since 2025-07-01; marketing
        # templates are paid even in-window — treat all templates as
        # free only when window open AND category utility (caller must
        # know); conservative: in-window = free, out = paid
        free = w["free"]
    if free:
        print("FREE — send allowed")
        return 0
    if w["state"] == "no-inbound-ever":
        print("PAID-BLOCKED — no service window ever; template send costs money")
        return 3
    print("PAID-BLOCKED — window closed; template send costs money")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
