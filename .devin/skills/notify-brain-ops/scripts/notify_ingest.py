#!/usr/bin/env python3
"""notify_ingest.py — deterministic notification-surface sweep for the meta-brain.

Runs every 30 min from the WSL user crontab. Reads every alert/notification
surface the estate has, classifies findings through the ntfy-triage ROUTES
table, fingerprint-dedupes them, and stages NEW actionable items into the
serena meta-brain-ledger (add-only contract — the brain owns the ledger, we
only append `### notify-*` items).

It never fixes, restarts, or alerts by itself. Staging is the job; the
meta-brain tick (.devin/skills/meta-brain-ops) triages and delegates.

Surfaces covered
----------------
1. ops_incidents      — `docker exec social-api ops_incident.py list`
                        (escalated rows always stage; open rows >60 min old
                        mean the 5-min ops-agent sweep is wedged)
2. ntfy               — ntfy_triage.py digest --days 1 --json, open clusters
3. gmail watches      — DevinGmailWatch estate liveness on the Windows side
                        (watches.log + sweep state-file mtimes via /mnt/c)
4. domain mail        — cloudless.gr Maildir watcher state mtimes +
                        mail-pipeline probe freshness
5. report delivery    — WSL report-delivery-watch state-file freshness

Slack, Telegram channels, the Gmail archive lane and the [phone] ntfy mirror
already land in telegram_channel_messages -> ops_incidents, so surface 1
covers them transitively; the ntfy digest covers what never became an
incident (non-incident alert chatter).

Usage:
    notify_ingest.py            # sweep + stage (cron form)
    notify_ingest.py --dry-run  # sweep, print what would be staged
    notify_ingest.py --json     # machine-readable run summary
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
LEDGER = REPO / ".serena" / "memories" / "meta-brain-ledger.md"
STATE_DIR = Path.home() / ".local" / "state" / "notify-brain"
SEEN_FILE = STATE_DIR / "seen.json"
LAST_FILE = STATE_DIR / "last-ingest.json"
LOG_FILE = Path.home() / "logs" / "notify-ingest.log"
NTFY_TRIAGE = REPO / ".devin" / "skills" / "ntfy-triage-ops" / "scripts" / "ntfy_triage.py"
WIN_GW = Path("/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/skills/gmail-telegram-watch/scripts")
WIN_STATE = Path("/mnt/c/Users/tbaltzakis/.local/state")
# The report-delivery watcher is a WSL user-cron job — its live state file is
# in the WSL home, NOT the Windows mirror (the /mnt/c copy is a stale relic
# nothing updates). Probing the Windows path false-positive flagged the lane
# as dead every morning.
WSL_RD_STATE = Path.home() / ".local" / "state" / "report-delivery-watch" / "state.json"

MAX_STAGE_PER_RUN = 8
SEEN_TTL_DAYS = 7                 # a signature re-firing a week later re-stages
OPEN_INCIDENT_STALE_MIN = 60      # ops-agent sweep fires every 5 min
OPEN_INCIDENT_STORM = 10          # this many open rows = sweep likely dead

# Liveness checks: (id, path, max age in minutes, lane, note).
# A stale state file = a dead watcher = the notification channel itself is
# blind, which is a finding ("silence is a failure mode").
LIVENESS = [
    ("gmail-devinwatch", WIN_GW / "watches.log", 60,
     "gmail-telegram-watch",
     "DevinGmailWatch runner stale — all watches/*.json thread watches blind"),
    ("gmail-selftest", WIN_GW / "self-test.log", 8 * 60,
     "gmail-telegram-watch",
     "GmailWatchSelfTest stale (6h cadence) — watch estate unverified"),
    ("gmail-inbox-sweep", WIN_GW / "inbox-watch-state.json", 60,
     "gmail-telegram-watch",
     "InboxMailWatch (baltzakis.themis) sweep stale"),
    ("gmail-alt-inbox", WIN_GW / "alt-inbox-watch-state.json", 60,
     "gmail-telegram-watch",
     "AltInboxMailWatch (themis.baltzakis) sweep stale"),
    ("gmail-case-sweep", WIN_GW / "case-watch-state.json", 60,
     "gmail-telegram-watch",
     "CaseMailWatch (authority domains) sweep stale"),
    ("mail-pipeline", WIN_GW / "mail-pipeline-state.json", 120,
     "cloudless-mail-watch-ops + omv-ha-mail",
     "inbound mail pipeline probe stale (30 min cadence)"),
    # Fires 10/14/20 EET — the overnight gap (20:45 -> 10:45) is 14h, so the
    # limit must exceed that: 16h gives ~2h margin. The watcher heartbeats
    # state.json on every run, so a stale file now means cron really died.
    ("report-delivery", WSL_RD_STATE, 16 * 60,
     "report-delivery-ops",
     "report-delivery-watch state stale (fires 10/14/20 EET, 14h overnight gap)"),
]

INCIDENT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s+(\w+)\s+(\w+)\s+(\S+)/(\S+)\s+(\S+)\s+::\s+(.*)$"
)

# Findings that never deserve a ledger item: positive confirmations, resolved
# chatter, digest/intel lanes, other brains' delegation echoes (treaty: never
# re-delegate an eng-brain item), and pure informational log-triage output.
DROP_RE = re.compile(
    r"eng-brain delegated|:white_check_mark:|✅|\bVERIFIED\b|\brecovered\b"
    r"|\bis back\b|\[digest\]|\[intel\]|zcode.*success|new post\(s\)"
    r"|heartbeat - success|nightly-maintenance success", re.I)
INFORMATIONAL_LANES = {"log-triage digest (informational)"}


def _norm_words(text: str) -> set[str]:
    return set(re.sub(r"[^a-z0-9 ]", " ", text.lower()).split())


def _similar(a: str, b: str) -> bool:
    """Jaccard word overlap — catches the same escalation appearing both as
    an ops_incident row and as an ntfy cluster."""
    wa, wb = _norm_words(a), _norm_words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= 0.5

try:
    sys.path.insert(0, str(NTFY_TRIAGE.parent))
    import ntfy_triage  # noqa: E402

    def route_for(sig: str) -> dict:
        return ntfy_triage.route_for(sig)
except Exception:  # triage module unavailable — still stage, unmapped

    def route_for(sig: str) -> dict:
        return {"skill": "manual-triage", "probe": None, "note": "no ROUTES match"}


def run(cmd: list[str], timeout: int = 40) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, 124, "", str(e))


def iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fp(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def slugify(text: str, n: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:n] or "item").rstrip("-")


# ---------------------------------------------------------------- surfaces


def surface_incidents() -> tuple[list[dict], dict]:
    """Open/escalated rows from the ops-agent incident store."""
    findings, detail = [], {"surface": "ops_incidents"}
    rows: list[dict] = []
    for status in ("escalated", "open"):
        r = run(["docker", "exec", "social-api", "python3",
                 "/app/scripts/ops_incident.py", "list", "--status", status,
                 "--limit", "30"])
        if r is None or r.returncode != 0:
            detail[status] = f"unreachable rc={r.returncode if r else 'spawn'}"
            continue
        n = 0
        for line in r.stdout.splitlines():
            m = INCIDENT_RE.match(line.strip())
            if m:
                ts, st, sev, src, kind, target, title = m.groups()
                rows.append({"ts": ts, "status": st, "sev": sev,
                             "source": src, "kind": kind,
                             "target": target, "title": title})
                n += 1
        detail[status] = n

    if "escalated" not in detail and "open" not in detail:
        findings.append({
            "id": "ops-incidents-surface-down",
            "title": "ops_incidents unreadable — docker exec social-api failed",
            "lane": "social-stack-ops",
            "evidence": f"both list calls failed: {detail}. If social-api is down "
                        "the whole notification ingest chain (TG/Slack/ntfy/Gmail "
                        "archives) is blind.",
        })
        return findings, detail

    now = time.time()
    stale_open = []
    for r in rows:
        age_min = None
        try:
            age_min = (now - time.mktime(time.strptime(r["ts"], "%Y-%m-%d %H:%M"))) / 60
        except ValueError:
            pass
        if r["status"] == "escalated":
            if DROP_RE.search(r["title"]):
                continue
            route = route_for(f"{r['source']}/{r['kind']} {r['title']}")
            if route["skill"] in INFORMATIONAL_LANES:
                continue
            findings.append({
                "id": slugify(f"{r['source']}-{r['kind']}-{r['target']}"),
                "title": f"ops-agent escalated: {r['title'][:90]}",
                "lane": route["skill"],
                "evidence": f"[{r['ts']}] {r['source']}/{r['kind']} on {r['target']} "
                            f"sev={r['sev']} — ops-agent RCA exhausted, needs "
                            f"brain-level delegation. Route hint: {route['note']}",
            })
        elif r["status"] == "open" and age_min is not None and age_min > OPEN_INCIDENT_STALE_MIN:
            stale_open.append((age_min, r))

    opens = detail.get("open", 0)
    if opens >= OPEN_INCIDENT_STORM or stale_open:
        worst = sorted(stale_open, reverse=True)[:3]
        findings.append({
            "id": "ops-agent-sweep-suspect",
            "title": f"ops-agent sweep suspect — {opens} open incidents, "
                     f"{len(stale_open)} stale >{OPEN_INCIDENT_STALE_MIN}min",
            "lane": "incident-resolution-ops",
            "evidence": "5-min sweep should triage faster than this. Oldest: "
                        + "; ".join(f"{int(a)}m {r['source']}/{r['kind']}"
                                    for a, r in worst)
                        + ". Check celery beat + ops_agent_sweep heartbeat.",
        })
    return findings, detail


def surface_ntfy() -> tuple[list[dict], dict]:
    """Open ntfy clusters — catches alert chatter that never became an incident."""
    findings, detail = [], {"surface": "ntfy"}
    r = run(["python3", str(NTFY_TRIAGE), "digest", "--days", "1",
             "--open-only", "--json"], timeout=90)
    if r is None or r.returncode != 0:
        detail["error"] = (r.stderr or "spawn failed")[:200]
        return findings, detail
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        detail["error"] = "bad json"
        return findings, detail
    detail["open_clusters"] = len(data.get("issues", []))
    for c in data.get("issues", []):
        if DROP_RE.search(c["sig"]) or c.get("skill") in INFORMATIONAL_LANES:
            continue
        findings.append({
            "id": slugify(f"ntfy-{c['sig'][:60]}"),
            "title": f"ntfy open cluster: {c['sig'][:90]} (x{c['count']})",
            "lane": c.get("skill") or "manual-triage",
            "evidence": f"topics={','.join(c['topics'])} prio={c['prio']} "
                        f"window {c['first']}..{c['last']} sample: "
                        f"{(c.get('sample') or '')[:160]}",
        })
    return findings, detail


def surface_liveness() -> tuple[list[dict], dict]:
    """Watcher-of-watchers: state-file freshness on every notification lane."""
    findings, detail = [], {"surface": "liveness"}
    now = time.time()
    for lid, path, max_age_min, lane, note in LIVENESS:
        try:
            if path.is_dir():
                files = [p for p in path.iterdir() if p.is_file()]
                mtime = max((p.stat().st_mtime for p in files), default=0)
            else:
                mtime = path.stat().st_mtime
        except OSError:
            detail[lid] = "missing"
            findings.append({
                "id": slugify(f"dead-lane-{lid}"),
                "title": f"notification lane unreadable: {lid}",
                "lane": lane,
                "evidence": f"{path} missing/unreadable — {note}. If the mount "
                            "or host is down this is expected during WSL flaps; "
                            "verify before delegating.",
            })
            continue
        age_min = (now - mtime) / 60
        detail[lid] = f"{int(age_min)}m"
        if age_min > max_age_min:
            findings.append({
                "id": slugify(f"stale-lane-{lid}"),
                "title": f"dead watcher: {lid} stale {int(age_min)}m "
                         f"(limit {max_age_min}m)",
                "lane": lane,
                "evidence": f"{path} last touched {iso(mtime)} — {note}. "
                            "Silence here means the channel is blind, not idle.",
            })
    return findings, detail


# ---------------------------------------------------------------- staging


def load_seen() -> dict:
    try:
        seen = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cutoff = time.time() - SEEN_TTL_DAYS * 86400
    return {k: v for k, v in seen.items()
            if isinstance(v, dict) and _parse_iso(v.get("first", "")) > cutoff}


def _parse_iso(s: str) -> float:
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC).timestamp()
    except (ValueError, TypeError):
        return 0.0


def ledger_ids() -> set[str]:
    try:
        return set(re.findall(r"^### (notify-\S+)", LEDGER.read_text(encoding="utf-8"), re.M))
    except OSError:
        return set()


def stage(findings: list[dict], dry: bool) -> list[str]:
    """Append new findings to the ledger (add-only contract). Returns ids."""
    seen = load_seen()
    existing = ledger_ids()
    staged = []
    for f in findings:
        # date suffix: after SEEN_TTL expiry a re-firing signature gets a new
        # id and re-stages — a closed ledger item must not mute a recurrence
        iid = f"notify-{f['id']}-{datetime.now(UTC):%m%d}"
        ffp = fp(f["surface"], f["id"], f["title"])
        if iid in existing or ffp in seen:
            continue
        if not dry:
            block = (
                f"### {iid} — state: actionable\n"
                f"source: notify-ingest | surface: {f['surface']} | lane: {f['lane']}\n"
                f"{f['title']}\n{f['evidence']}\n"
                f"first_seen: {iso()}\nlast_reported: -\n\n"
            )
            with LEDGER.open("a", encoding="utf-8") as fh:
                fh.write(block)
        seen[ffp] = {"id": iid, "first": iso()}
        staged.append(iid)
        existing.add(iid)
        if len(staged) >= MAX_STAGE_PER_RUN:
            break
    if not dry:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        SEEN_FILE.write_text(json.dumps(seen, indent=1), encoding="utf-8")
    return staged


def heartbeat(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{iso()} {msg}\n")
    except OSError:
        pass


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    findings: list[dict] = []
    details: dict[str, dict] = {}
    for fn in (surface_incidents, surface_ntfy, surface_liveness):
        try:
            f, d = fn()
        except Exception as e:  # never let one surface kill the sweep
            f, d = [], {"surface": fn.__name__, "error": str(e)[:200]}
        for item in f:
            item["surface"] = fn.__name__.replace("surface_", "")
            item["lane"] = item.get("lane") or "manual-triage"
        # cross-surface dedup: a finding that matches an already-collected
        # one (e.g. the same escalation echoed as an ntfy cluster) is dropped
        for item in f:
            if not any(_similar(item["title"], old["title"]) for old in findings):
                findings.append(item)
        details[fn.__name__] = d

    staged = stage(findings, args.dry_run)
    summary = {
        "ts": iso(),
        "findings": len(findings),
        "staged": staged,
        "surfaces": details,
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_FILE.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    heartbeat(f"findings={len(findings)} staged={len(staged)} "
              f"surfaces={','.join(details)}")

    if args.json:
        print(json.dumps(summary, indent=1))
    else:
        for f in findings:
            marker = "STAGED" if any(
                s == f"notify-{f['id']}" or s.startswith(f"notify-{f['id']}-")
                for s in staged) else "found"
            print(f"[{marker:6}] {f['surface']:14} {f['lane']:38} {f['title']}")
        print(f"\n{len(findings)} findings, {len(staged)} staged"
              + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
