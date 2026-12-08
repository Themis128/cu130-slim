#!/usr/bin/env python3
"""Phone-ADB LinkedIn invite lane.

Sends plain connection invites to the linkedin_only cohort through the owner's
phone (Galaxy S22+) — the only LinkedIn surface not fingerprint-poisoned or
captcha-walled (verified 2026-12-07). Browser lanes are dead for auth; the
phone app session is the living lane. li_at is single-lane: never transplant.

Flow per target (all coordinates parsed from uiautomator XML, never hardcoded):
  deep-link profile -> verify identity -> More sheet -> "Invite X to connect"
  -> verify "Pending" -> register in the platform ledger.

Notes are Premium-gated ("Personalize invite" hits a paywall on free tier);
when Premium activates, set LI_PHONE_INVITE_NOTE=1 to use the note path.

Runs in WSL (Ubuntu-24.04) where `adb` reaches the phone over tailnet;
uses docker.exe for cohort pull + registration inside social-api.

Usage:
  python3 li_phone_invites.py [--limit 5] [--dry-run] [--slug x] [--name x]
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

# 2026-12-07 battle-test lesson: the lane runs under pythonw (popup-free) where
# stdout goes nowhere — mirror every print into a log file so runs are auditable.
_LOG_PATH = os.environ.get("LI_PHONE_INVITES_LOG", os.path.expanduser("~/li_phone_invites.log"))


def log_line(line):
    # file first: under pythonw sys.stdout is None and print() raises — the
    # file mirror is the durable record, stdout is best-effort
    try:
        with open(_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except (AttributeError, OSError):
        pass


PHONE = "100.84.31.85:5555"
APP = "com.linkedin.android"
PACE_SECS = (150, 300)  # human pacing between invites


def sh(cmd, timeout=30):
    # binary capture + explicit utf-8: native Windows python decodes text=True as
    # cp1252, which CRASHES on unicode bytes in profile XML (smart quotes in
    # names/bios) — the decode error silently empties stdout and the dump "fails"
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    r.stdout = (r.stdout or b"").decode("utf-8", errors="replace")
    r.stderr = (r.stderr or b"").decode("utf-8", errors="replace")
    return r


def _adb_bin():
    # scheduled-task environments miss user PATH entries — prefer the absolute
    # SDK/scrcpy locations observed on the host, fall back to bare resolution
    for cand in (
        os.path.expanduser(r"~\Android\Sdk\platform-tools\adb.exe"),
        r"C:\Users\tbaltzakis\Android\Sdk\platform-tools\adb.exe",
    ):
        if os.path.isfile(cand):
            return cand
    return "adb"


def adb(*args, timeout=30):
    return sh([_adb_bin(), "-s", PHONE] + list(args), timeout=timeout)


def adb_shell(cmd, timeout=30):
    return adb("shell", cmd, timeout=timeout)


def connect_phone():
    # cold wireless-adb handshakes over tailscale take 30-50s even when the
    # device is already paired — 10s timeouts false-negative the whole lane
    for _ in range(3):
        try:
            sh([_adb_bin(), "connect", PHONE], timeout=50)
            out = adb_shell("echo ok", timeout=20)
            if "ok" in (out.stdout or ""):
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def ui_dump(retries=3):
    last = None
    for attempt in range(retries):
        try:
            # freshness: remove any prior capture first — a failed dump must
            # never leave the previous profile's XML to be read as current
            adb_shell("rm -f /sdcard/_li_ui.xml")
            adb_shell("uiautomator dump /sdcard/_li_ui.xml >/dev/null 2>&1")
            out = adb_shell("cat /sdcard/_li_ui.xml", timeout=15)
            txt = out.stdout or ""
            end = txt.rfind("</hierarchy>")
            if end == -1:
                raise RuntimeError("no ui dump")
            return ET.fromstring(txt[: end + len("</hierarchy>")])
        except Exception as e:  # transient: screen transition / dump race
            last = e
            time.sleep(1.5)
    raise RuntimeError(f"no ui dump after {retries} tries: {last}")


def nodes(root):
    """Yield (text_or_desc, cx, cy) for every node with any label."""
    for el in root.iter("node"):
        label = el.get("content-desc") or el.get("text") or ""
        b = el.get("bounds") or ""
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        yield label, (x1 + x2) // 2, (y1 + y2) // 2


def find(root, *needles, exact=False):
    """First node whose label contains a needle (or equals it when exact)."""
    for label, cx, cy in nodes(root):
        low = label.strip().lower()
        if exact:
            if any(low == n for n in needles):
                return label, cx, cy
        elif any(n in low for n in needles):
            return label, cx, cy
    return None


def tap(x, y):
    adb_shell(f"input tap {x} {y}")


def open_profile(slug):
    adb_shell(f'am start -a android.intent.action.VIEW -d "https://www.linkedin.com/in/{slug}" {APP} >/dev/null 2>&1')
    time.sleep(7)


def verify_profile(root, name):
    """True when the dump looks like a profile page for the right person."""
    # a real profile page always carries both exact photo descriptions;
    # the search-fallback page never has a cover photo. The name must appear
    # too — but NOT from a search pill, which the photo pair already excludes.
    if not find(root, "cover photo") or not find(root, "profile photo"):
        return False
    tokens = [t for t in (name or "").lower().split() if len(t) > 1]
    if not tokens:
        return False
    # first AND last token must both appear somewhere in the dump — a
    # first-name-only match can be a different person (same first name).
    # Fail closed: a false negative costs a skip, a false positive sends
    # an invite to the wrong person.
    probes = {tokens[0], tokens[-1]} if len(tokens) > 1 else set()
    if not probes:
        return False
    blob = " ".join(label.lower() for label, _, _ in nodes(root))
    return all(t in blob for t in probes)


def send_invite(slug, name, dry=False):
    """Drive one plain invite. Returns (status, detail)."""
    open_profile(slug)
    root = None
    # cold app starts load profiles slowly — retry verification with backoff
    # instead of skipping genuinely inviteable leads on a half-rendered page
    for attempt in range(3):
        try:
            root = ui_dump()
        except Exception as e:
            if attempt == 2:
                return "error", f"dump-fail {e}"
            time.sleep(3)
            continue
        if verify_profile(root, name):
            break
        if attempt < 2:
            time.sleep(4)
    else:
        return "skip", "no-profile-resolve"
    if not verify_profile(root, name):
        return "skip", "no-profile-resolve"
    more = find(root, "more", exact=True)
    if not more:
        return "skip", "no-more-button"
    if dry:
        return "dry", "profile-verified"
    tap(more[1], more[2])
    time.sleep(3)
    try:
        sheet = ui_dump()
    except Exception as e:
        return "error", f"sheet-dump-fail {e}"
    pending = find(sheet, "pending")
    if pending:
        adb_shell("input keyevent 4")  # close sheet
        return "already", "invite-already-pending"
    invite = find(sheet, "to connect")
    if not invite:
        adb_shell("input keyevent 4")
        return "skip", "no-invite-option"
    # final wrong-person guard: the invite row itself names the target —
    # require first AND last name tokens; fail closed on any mismatch
    tokens = [t for t in (name or "").lower().split() if len(t) > 1]
    probes = {tokens[0], tokens[-1]} if len(tokens) > 1 else set()
    row = invite[0].lower()
    if not probes or not all(t in row for t in probes):
        adb_shell("input keyevent 4")
        return "skip", "invite-name-mismatch"
    tap(invite[1], invite[2])
    time.sleep(3)
    # verify: reopen More sheet, expect Pending
    try:
        root2 = ui_dump()
    except Exception:
        return "uncertain", "post-tap-dump-fail"
    more2 = find(root2, "more", exact=True)
    if not more2:
        return "uncertain", "post-tap-no-more"
    tap(more2[1], more2[2])
    time.sleep(3)
    try:
        sheet2 = ui_dump()
    except Exception:
        return "uncertain", "verify-dump-fail"
    ok = find(sheet2, "pending")
    adb_shell("input keyevent 4")  # close sheet
    adb_shell("input keyevent 4")  # back out of profile
    if ok:
        return "sent", "pending-verified"
    return "uncertain", "no-pending-after-tap"


def docker_py(code, timeout=120):
    return sh(["docker.exe", "exec", "social-api", "python3", "-c", code], timeout=timeout)


def cohort(limit):
    code = (
        "import asyncio, json\n"
        "from app.services.linkedin_invite_outreach import _cohort_targets\n"
        "async def go():\n"
        f"    t = await _cohort_targets(set(), limit={limit})\n"
        "    print(json.dumps(t, default=str))\n"
        "asyncio.run(go())\n"
    )
    out = docker_py(code)
    for line in reversed((out.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("["):
            return json.loads(line)
    raise RuntimeError(f"cohort-pull-fail: {(out.stderr or out.stdout or '')[:200]}")


def stamp_skip(target, reason):
    pid = target.get("person_id") or ""
    if not pid:
        return False
    code = (
        "import asyncio\n"
        "from datetime import UTC, datetime\n"
        "from app.services.linkedin_invite_outreach import _stamp_cohort\n"
        "async def go():\n"
        f"    patch = {{'linkedin_invite_unavailable': True, 'linkedin_invite_skip_reason': {json.dumps(reason)},\n"
        f"             'linkedin_invite_skip_at': datetime.now(UTC).isoformat()}}\n"
        f"    await _stamp_cohort({json.dumps('__PID__')}, patch)\n"
        "    print('ok')\n"
        "asyncio.run(go())\n"
    ).replace("__PID__", pid)
    out = docker_py(code)
    return "ok" in (out.stdout or "")


def register(target):
    # two-part contract: _register_cohort_invite tracks the prospect for the
    # acceptance loop, _stamp_cohort writes linkedin_invite_at — the field the
    # cohort scan filters on; without the stamp the person resurfaces every run
    payload = json.dumps(target)
    pid = target.get("person_id") or ""
    code = (
        "import asyncio, json\n"
        "from datetime import UTC, datetime\n"
        "from app.services.linkedin_invite_outreach import _register_cohort_invite, _stamp_cohort\n"
        "async def go():\n"
        f"    await _register_cohort_invite(json.loads({json.dumps(payload)}), plain=True)\n"
        f"    await _stamp_cohort({json.dumps(pid)}, {{'linkedin_invite_at': datetime.now(UTC).isoformat(), 'linkedin_invite_via': 'phone_adb'}}, touch=True)\n"
        "    print('ok')\n"
        "asyncio.run(go())\n"
    )
    out = docker_py(code)
    return "ok" in (out.stdout or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--slug", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--person-id", default="")
    args = ap.parse_args()

    if not connect_phone():
        log_line(json.dumps({"error": "phone-unreachable"}))
        return 1

    if args.slug:
        targets = [{"slug": args.slug, "name": args.name, "person_id": args.person_id}]
    else:
        targets = cohort(args.limit)

    results = []
    for i, t in enumerate(targets):
        status, detail = send_invite(t["slug"], t.get("name", ""), dry=args.dry_run)
        reg = False
        if status == "sent" and t.get("person_id"):
            reg = register(t)
        if status == "skip" and detail == "no-invite-option":
            stamp_skip(t, detail)
        results.append({"slug": t["slug"], "status": status, "detail": detail, "registered": reg})
        log_line(json.dumps(results[-1]))
        if status == "sent" and i < len(targets) - 1:
            import random

            time.sleep(random.uniform(*PACE_SECS))
    sent = sum(1 for r in results if r["status"] == "sent")
    log_line(json.dumps({"done": True, "sent": sent, "total": len(results)}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # never die silent — the logfile is the only audit lane
        import traceback

        log_line(json.dumps({"error": "crash", "detail": f"{type(e).__name__}: {e}"}))
        log_line(traceback.format_exc()[-500:])
        sys.exit(1)
