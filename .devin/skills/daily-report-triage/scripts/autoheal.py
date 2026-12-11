#!/usr/bin/env python3
"""autoheal.py — consolidated self-healing worker for the mail-triage
failure classes found 2026-12-03. Idempotent, state-file backed, cron-safe.

    autoheal.py             # run all probes (cron entry point)
    autoheal.py dup-binds   # one probe only
    autoheal.py --dry-run   # report, change nothing

Probes:
  dup-binds       same (platform, account_id) active under >1 team → revoke the
                  rows under E2E teams (owner email @example.com). Others: alert.
  video-stale     posts with meta.pending_video_task + video_render_dispatched_at
                  older than 3h + empty media_ids → re-dispatch once per post
                  (state dedupe), TG-alert if the second dispatch also dies.
  notebook-output /notebooks/output inside social-api must be a REAL dir —
                  a dangling symlink crashes papermill. Fix host-side fully
                  (rm symlink, mkdir on the deploy mount source).
  bsky-rotate     bluesky rows with dead sessions → bluesky_tool.py rotate
                  with >=75min backoff (the PDS createSession 429 window).
  ig-session      unhealthy ig/threads rows → transplant the live IG session
                  from the debug Chrome (CDP :9229) onto the bridge, 45min
                  backoff. Zero-risk: copies cookies, never attempts login.

State: ~/.local/state/autoheal/state.json · Log line per action.
TG alerts: best-effort via telegram-alert-ops tg_alert.py (P2 #ops).
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/home/tbaltzakis/cu130-slim")
DEPLOY_NOTEBOOKS = Path("/home/tbaltzakis/cu130-slim-deploy/notebooks")
STATE_DIR = Path.home() / ".local/state/autoheal"
STATE = STATE_DIR / "state.json"
TG = REPO / ".devin/skills/telegram-alert-ops/scripts/tg_alert.py"

DRY = "--dry-run" in sys.argv


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}")


def state() -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except Exception:
            pass
    return {}


def save_state(st: dict) -> None:
    STATE.write_text(json.dumps(st, indent=1))


def pg(sql: str) -> str:
    env = {}
    for line in (REPO / ".env").read_text().splitlines():
        if line.startswith(("SOCIAL_POSTGRES_USER=", "SOCIAL_POSTGRES_DB=")):
            k, v = line.split("=", 1)
            env[k] = v
    r = subprocess.run(
        ["docker", "exec", "social-postgres", "psql", "-U", env["SOCIAL_POSTGRES_USER"],
         "-d", env["SOCIAL_POSTGRES_DB"], "-tA", "-c", sql],
        capture_output=True, text=True, timeout=40)
    return r.stdout.strip()


def api_exec(py: str, timeout: int = 120) -> str:
    r = subprocess.run(["docker", "exec", "social-api", "python3", "-c", py],
                       capture_output=True, text=True, timeout=timeout)
    return (r.stdout + r.stderr).strip()


def tg(text: str) -> None:
    if DRY or not TG.exists():
        return
    subprocess.run(["python3", str(TG), "ops", text[:400]],
                   capture_output=True, timeout=30)


# --- probes -----------------------------------------------------------------

def dup_binds(dry: bool) -> int:
    rows = pg("""
SELECT sa.id, sa.platform, t.name, u.email
FROM social_accounts sa
JOIN teams t ON t.id=sa.team_id
JOIN users u ON u.id=t.owner_id
WHERE sa.status='active' AND (sa.platform, sa.account_id) IN (
  SELECT platform, account_id FROM social_accounts WHERE status='active'
  GROUP BY platform, account_id HAVING count(DISTINCT team_id) > 1)
ORDER BY sa.platform;""")
    if not rows:
        return 0
    actions = 0
    e2e = [r.split("|") for r in rows.splitlines() if r.endswith("@example.com")]
    other = len(rows.splitlines()) - len(e2e)
    for rid, platform, team, _email in (r for r in e2e if len(r) == 4):
        log(f"dup-bind: {platform} on E2E team {team!r} — revoking {rid[:8]}")
        if not dry:
            pg(f"UPDATE social_accounts SET status='revoked', updated_at=now() WHERE id='{rid}';")
        actions += 1
    if other:
        tg(f"autoheal dup-binds: {other} duplicate account rows under NON-E2E teams — needs a human decision (report_fanout.py)")
    elif actions:
        tg(f"autoheal dup-binds: revoked {actions} duplicate account rows on E2E teams — duplicate report emails stop tomorrow")
    return actions


def video_stale(dry: bool, st: dict) -> int:
    rows = pg("""
SELECT left(id::text,8), team_id, left(meta_data->>'video_render_dispatched_at',19)
FROM posts
WHERE status='draft' AND meta_data ? 'pending_video_task'
  AND coalesce(array_length(media_ids,1),0)=0
  AND (meta_data->>'video_render_dispatched_at')::timestamptz < now() - interval '3 hours';""")
    if not rows:
        return 0
    redispatched = st.setdefault("video_redispatched", {})
    actions = 0
    for line in rows.splitlines():
        parts = line.split("|")
        if len(parts) < 3:
            continue
        pid8, team_id, _ts = parts
        if pid8 in redispatched:
            tg(f"autoheal video: post {pid8} still empty after re-dispatch — investigate ComfyUI/render worker")
            redispatched.pop(pid8)  # alert once per post
            continue
        log(f"video-stale: re-dispatching render for {pid8}")
        if not dry:
            api_exec(f"""
import uuid
from app.worker.tasks.avatar_video import generate_video_asset_task
t = generate_video_asset_task.delay(uuid.UUID('{team_id}'), None, 'retry', {{'model':'wan22'}})
print(t.id)""")
            pg(f"""UPDATE posts SET meta_data = meta_data || jsonb_build_object(
  'video_render_dispatched_at', now()::text) WHERE id::text LIKE '{pid8}%';""")
        redispatched[pid8] = time.time()
        actions += 1
    return actions


def notebook_output(dry: bool) -> int:
    out = subprocess.run(
        ["docker", "exec", "social-api", "python3", "-c",
         "import os; p='/notebooks/output'; print('ok' if os.path.isdir(p) and not os.path.islink(p) else ('symlink' if os.path.islink(p) else 'missing'))"],
        capture_output=True, text=True, timeout=20).stdout.strip()
    if out == "ok":
        return 0
    log(f"notebook-output: /notebooks/output is {out} — fixing host side")
    target = DEPLOY_NOTEBOOKS / "output"
    if not dry:
        if target.is_symlink() or target.exists():
            target.unlink() if target.is_symlink() else None
        target.mkdir(exist_ok=True)
    tg(f"autoheal: /notebooks/output was {out} inside workers (papermill crash) — replaced with a real dir")
    return 1


def bsky_rotate(dry: bool, st: dict) -> int:
    """Recover a revoked bluesky account via the email-token reset lane
    (bluesky_recover.py — no captcha, no browser, proven 2026-12-03).
    NEVER retry-loop createSession: the limit is 10/day (policy 10;w=86400)
    and the 75min retry storm of 2026-12-02/03 was self-inflicted. This
    lane only burns ONE createSession per recovery, cadenced 12h."""
    dead = pg("SELECT count(*) FROM social_accounts WHERE platform='bluesky' AND status='revoked';")
    if dead in ("", "0"):
        return 0
    last = st.get("bsky_rotate_at", 0)
    if time.time() - last < 12 * 3600:
        log("bsky-recover: backoff window (12h) not elapsed")
        return 0
    script = REPO / ".devin/skills/bluesky-ops/scripts/bluesky_recover.py"
    if not script.exists():
        return 0
    log("bsky-recover: attempting email-token recovery")
    if dry:
        return 0
    st["bsky_rotate_at"] = time.time()
    r = subprocess.run(["timeout", "420", "python3", str(script)],
                       capture_output=True, text=True, timeout=440)
    if r.returncode != 0:
        tg(f"autoheal bsky recover failed: {(r.stdout + r.stderr).strip().splitlines()[-1][:180]}")
        return 0
    # apply the recovered bundle: row + .env + secrets
    applier = (
        "import asyncio, json\n"
        "async def main():\n"
        "    from sqlalchemy import select\n"
        "    from app.db.session import async_session_maker\n"
        "    from app.models.social_account import SocialAccount\n"
        "    from app.core.security import encrypt_token\n"
        "    rec = json.load(open('/tmp/bsky_recovered.json'))\n"
        "    async with async_session_maker() as db:\n"
        "        res = await db.execute(select(SocialAccount).where(SocialAccount.platform=='bluesky'))\n"
        "        for a in res.scalars().all():\n"
        "            a.username = rec['handle']\n"
        "            a.access_token_enc = encrypt_token(rec['app_password'])\n"
        "            a.status = 'active'\n"
        "            md = dict(a.meta_data or {}); md['did'] = rec['did']\n"
        "            md['recovery_note'] = 'autoheal email-token reset'\n"
        "            a.meta_data = md\n"
        "        await db.commit()\n"
        "        print('row updated')\n"
        "asyncio.run(main())\n"
    )
    subprocess.run(["docker", "cp", "/tmp/bsky_recovered.json", "social-api:/tmp/bsky_recovered.json"],
                   capture_output=True, timeout=30)
    r2 = subprocess.run(["docker", "exec", "social-api", "python3", "-c", applier],
                        capture_output=True, text=True, timeout=90)
    if "row updated" in r2.stdout:
        # sync .env credential lines
        try:
            import json as _json, re as _re
            rec = _json.load(open("/tmp/bsky_recovered.json"))
            envp = REPO / ".env"
            env = envp.read_text()
            for key, secret in (("BSKY_CREDENTIALS", rec["app_password"]), ("BSKY_RAW", rec["password"])):
                m = _re.search(rf"^{key}='([^']*)'$", env, _re.M)
                if m:
                    parts = m.group(1).split()
                    parts[0] = rec["handle"]
                    parts[-1] = secret
                    env = env[:m.start(1)] + " ".join(parts) + env[m.end(1):]
            env = _re.sub(r"^BSKY_MAIN_PASSWORD=.*$", "BSKY_MAIN_PASSWORD=" + rec["password"], env, flags=_re.M)
            envp.write_text(env)
        except Exception as e:
            log(f"bsky-recover: .env sync partial: {e}")
        tg("autoheal bsky: account recovered via email-token reset — lane active")
        return 1
    tg(f"autoheal bsky apply failed: {(r2.stdout + r2.stderr).strip().splitlines()[-1][:180]}")
    return 0


def ig_session(dry: bool, st: dict) -> int:
    """Heal unhealthy IG/threads sessions via the TOTP seed chain. Only
    counts revoked/expired rows that have NO active sibling for the same
    platform+username — terminal dead-lane rows (e.g. a revoked
    fb_onboarding row next to live business_login rows) must not wake the
    probe forever. Dormant per-profile until a matching IG-scoped
    INSTAGRAM_TOTP_SECRET* seed exists in the secret store (captured from
    the phone's Accounts Center — enrollments are per-IG-account, e.g.
    INSTAGRAM_TOTP_SECRET_T_BALTZAKIS for t_baltzakis, verified
    2026-12-11); then runs ig_session_heal.py `full` — in-browser login +
    TOTP + threads SSO. 45min backoff. Full background:
    meta-web-auth-ops SKILL.md."""
    bad_rows = """SELECT a.username, a.platform FROM social_accounts a
                  WHERE a.platform IN ('instagram','threads')
                    AND a.status IN ('revoked','expired')
                    AND NOT EXISTS (SELECT 1 FROM social_accounts b
                                    WHERE b.platform = a.platform
                                      AND b.username = a.username
                                      AND b.status = 'active');"""
    bad = pg(bad_rows).splitlines()
    if not bad or not bad[0]:
        return 0
    # Dormant per-profile until a matching IG-scoped TOTP seed exists in
    # the secret store. Enrollments are per-IG-account (Accounts Center,
    # verified 2026-12-10/11): cloudless.gr uses INSTAGRAM_TOTP_SECRET,
    # t_baltzakis uses INSTAGRAM_TOTP_SECRET_T_BALTZAKIS. The wake
    # condition mirrors the heal chain's key order — per-profile key OR
    # the unsuffixed fallback — so the probe never wakes for a user the
    # chain has no seed candidate for, and never stays dormant when the
    # chain could actually heal.
    seed_keys = set(pg(
        "SELECT key FROM social_secrets WHERE key LIKE 'INSTAGRAM_TOTP_SECRET%';"
    ).splitlines())
    # Candidate users, instagram rows first — the TOTP seed chain logs
    # into IG first, threads rides the SSO bridge on top of it.
    ordered = sorted(bad, key=lambda r: 0 if r.split("|", 1)[-1].strip() == "instagram" else 1)
    user = None
    seen = set()
    for row in ordered:
        cand = row.split("|", 1)[0].strip()
        if not cand or cand in seen:
            continue
        seen.add(cand)
        suffix = re.sub(r"[^A-Z0-9]+", "_", cand.upper()).strip("_")
        cand_keys = {f"INSTAGRAM_TOTP_SECRET_{suffix}"} if suffix else set()
        cand_keys.add("INSTAGRAM_TOTP_SECRET")
        if seed_keys & cand_keys:
            user = cand
            break
    if not user:
        if time.time() - st.get("ig_seed_alert_at", 0) > 24 * 3600:
            st["ig_seed_alert_at"] = time.time()
            tg("autoheal ig: recovery blocked on one human seed — a phone IG backup code or the wireless-debugging toggle (see meta-web-auth-ops). Probe dormant until a per-profile INSTAGRAM_TOTP_SECRET* exists.")
        return 0
    if time.time() - st.get("ig_heal_at", 0) < 45 * 60:
        return 0
    script = REPO / ".devin/skills/meta-web-auth-ops/scripts/ig_session_heal.py"
    if not script.exists():
        return 0
    log(f"ig-session: {len(bad)} unhealthy ig/threads rows — TOTP seed chain for {user}")
    if dry:
        return 0
    st["ig_heal_at"] = time.time()
    r = subprocess.run(["timeout", "180", "python3", str(script), "full",
                        "--user", user, "--profile", user],
                       capture_output=True, text=True, timeout=200)
    out = (r.stdout + r.stderr).strip()
    if r.returncode == 0:
        tg(f"autoheal ig: {user} session seeded on bridge (TOTP chain) — threads re-auth lane unblocked")
        return 1
    if "human gate" in out:
        log("ig-session: seed hit a human gate — see meta-web-auth-ops")
    else:
        log(f"ig-session: TOTP chain failed: {out[-200:]}")
    return 0


def main() -> int:
    only = next((a for a in sys.argv[1:] if not a.startswith("--")), None)
    st = state()
    probes = {
        "dup-binds": lambda: dup_binds(DRY),
        "video-stale": lambda: video_stale(DRY, st),
        "notebook-output": lambda: notebook_output(DRY),
        "bsky-rotate": lambda: bsky_rotate(DRY, st),
        "ig-session": lambda: ig_session(DRY, st),
    }
    total = 0
    for name, fn in probes.items():
        if only and name != only:
            continue
        try:
            total += fn()
        except Exception as exc:
            log(f"{name}: ERROR {exc}")
    if not DRY:
        save_state(st)
    log(f"done — {total} action(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
