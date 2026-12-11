#!/usr/bin/env python3
"""x_session_sync.py — propagate X session truth end-to-end.

The browser-novnc bridge writes /app/cookies/twitter_*.txt every time its
session extractor fires (any twitter login — programmatic or human via
noVNC). Session truth lives in SecretStore (X_WEB_*), but running
containers keep a SNAPSHOT of those values baked into their env at
`compose up` time — a store/.env write alone leaves the publish fleet
dead. This tool closes the WHOLE gap:

  x_session_sync.py status    # bridge session + store + container-env drift
  x_session_sync.py sync      # bridge jar -> probe -> store -> .env -> fleet
  x_session_sync.py converge  # SecretStore jar -> .env -> fleet (sibling-race
                              # convergence when another agent minted the
                              # newest session and store is already truth)

Flags: --no-propagate skips the fleet recreate (store/.env only).

Env mirrors updated (compose bakes env at create time — ALL must agree):
  ~/cu130-slim/.env                                    (WSL repo mirror)
  ~/cu130-slim/deploy/socialauto-standalone/.env       (WSL standalone)
  /mnt/c/.../deploy/socialauto-standalone/.env         (Windows checkout —
    docker.exe compose resolves env_file relative to the COMPOSE FILE's
    directory; driven from WSL that is the Windows checkout, NOT the WSL
    one. Skipping this file resurrects stale tokens — root cause of the
    2026-12-10 1d9f88ac regression.)

Fleet recreate uses pinned docker.exe (docker-engine-ops) + explicit
--env-file so compose never falls back to a stale project .env, sweeps
hash-prefixed orphan containers first (crashed-recreate name conflicts),
and honors .deploy.lock (a fresh lock means another deploy is in flight).

Liveness probe: tweety inside social-api with the CANDIDATE jar injected
via `docker exec -e` (the production consumer itself — v1.1/badge_count
are retired upstream).
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_lib"))
from docker_container import resolve_container  # noqa: E402

DOCKER = shutil.which("docker.exe") or "docker"
REPO = os.path.expanduser("~/cu130-slim")
DEPLOY_LOCK = os.path.join(REPO, ".deploy.lock")
DEPLOY_LOCK_MAX_AGE = 3600  # matches compose-watchdog

# All .env files compose consumers can draw X_WEB_* from. Order = write order.
ENV_MIRRORS = [
    os.path.join(REPO, ".env"),
    os.path.join(REPO, "deploy/socialauto-standalone/.env"),
    "/mnt/c/Users/tbaltzakis/cu130-slim/.env",
    "/mnt/c/Users/tbaltzakis/cu130-slim/deploy/socialauto-standalone/.env",
]

# docker.exe runs Windows-side: compose/env paths must be Windows paths.
WIN_COMPOSE = (r"C:\Users\tbaltzakis\cu130-slim\deploy"
               r"\socialauto-standalone\docker-compose.yml")
WIN_ENV = (r"C:\Users\tbaltzakis\cu130-slim\deploy"
           r"\socialauto-standalone\.env")
WIN_ENV_HOST = "/mnt/c/Users/tbaltzakis/cu130-slim/deploy/socialauto-standalone/.env"

# Every service whose env bakes X_WEB_* (x-worker-env anchor + api + beat).
X_CONSUMERS = [
    "social-api", "celery-beat",
    "social-worker-default", "social-worker-media",
    "social-worker-media-fast", "social-worker-messenger",
    "social-worker-meta", "social-worker-publishing",
    "social-worker-reports",
]


def _d(*args, timeout=30):
    return subprocess.run([DOCKER, *args], capture_output=True,
                          text=True, timeout=timeout)


def _bridge_file(name):
    r = _d("exec", "browser-novnc", "cat", f"/app/cookies/{name}",
           timeout=15)
    return r.stdout if r.returncode == 0 else None


def _load_jar():
    """Jar from the extractor's per-cookie txt files — the storage_state.json
    captures whatever origin was focused (observed holding GOOGLE cookies);
    the twitter_*.txt files are the authoritative extracted session."""
    jar = {}
    for name in ("auth_token", "ct0", "twid", "guest_id"):
        v = _bridge_file(f"twitter_{name}.txt")
        if v:
            jar[name] = v.strip()
    return jar


_TWEETY = (
    "import asyncio\n"
    "async def m():\n"
    "    from app.services.x_web import _default_tweety_client\n"
    "    app = await _default_tweety_client()\n"
    "    u = await app.get_user_info('TBaltzakis')\n"
    "    print('PROBE::' + str(getattr(u, 'username', 'FAIL')))\n"
    "try:\n    asyncio.run(m())\n"
    "except Exception as e:\n    print('PROBE::ERR ' + str(e)[:120])\n")


def _probe_jar(jar):
    """Liveness of a CANDIDATE jar — injects it over the container's baked
    env so we test the jar, not whatever env the container was created
    with. Returns True/False/None(inconclusive)."""
    if not jar.get("auth_token") or not jar.get("ct0"):
        return None
    r = _d("exec",
           "-e", f"X_WEB_AUTH_TOKEN={jar['auth_token']}",
           "-e", f"X_WEB_CT0={jar['ct0']}",
           "-e", f"X_WEB_COOKIES_JSON={json.dumps(jar)}",
           "social-api", "python3", "-c", _TWEETY, timeout=120)
    for line in (r.stdout or "").splitlines():
        if line.startswith("PROBE::"):
            return None if line.startswith("PROBE::ERR") else True
    return None


def _probe_container():
    """Real-path check — tweety against the container's BAKED env."""
    r = _d("exec", "social-api", "python3", "-c", _TWEETY, timeout=120)
    for line in (r.stdout or "").splitlines():
        if line.startswith("PROBE::"):
            return None if line.startswith("PROBE::ERR") else True
    return None


def _store(key, value):
    code = ("import asyncio, base64, os\n"
            "from app.services.secret_store import SecretStore\n"
            "async def m():\n"
            f"    v = base64.b64decode(os.environ['V']).decode()\n"
            f"    await SecretStore().set('{key}', v)\n"
            "asyncio.run(m())")
    v = base64.b64encode(value.encode()).decode()
    _d("exec", "-e", "V=" + v, "social-api", "python3", "-c", code,
       timeout=60)


def _read_secret(key):
    code = ("import asyncio\n"
            "from app.services.secret_store import SecretStore\n"
            "async def m():\n"
            f"    v = await SecretStore().get('{key}')\n"
            "    print('S::' + (v or ''))\n"
            "asyncio.run(m())")
    r = _d("exec", "social-api", "python3", "-c", code, timeout=60)
    for line in (r.stdout or "").splitlines():
        if line.startswith("S::"):
            return line[3:] or None
    return None


def _env_mirror(path, key, value):
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return False
    out, done = [], False
    for l in lines:
        if l.startswith(key + "="):
            out.append(f"{key}={value}"); done = True
        else:
            out.append(l)
    if not done:
        out.append(f"{key}={value}")
    try:
        open(path, "w").write("\n".join(out) + "\n")
        return True
    except OSError:
        return False


def _write_envs(pairs):
    written = []
    for path in ENV_MIRRORS:
        ok = all(_env_mirror(path, k, v) for k, v in pairs)
        written.append({"path": path, "ok": ok})
    return written


def _sweep_orphans():
    """Hash-prefixed orphans from crashed recreates cause 'name already in
    use' on the next up -d (wsl-docker-doctor failure class)."""
    r = _d("ps", "-a", "--format", "{{.Names}}", timeout=15)
    orphans = [n for n in (r.stdout or "").splitlines()
               if re.match(r"^[0-9a-f]{12}_", n)]
    for n in orphans:
        _d("rm", "-f", n, timeout=15)
    return orphans


def _lock_free():
    try:
        age = time.time() - os.path.getmtime(DEPLOY_LOCK)
        return age > DEPLOY_LOCK_MAX_AGE
    except OSError:
        return True


def _container_env(name, key):
    live = resolve_container(name) or name
    r = _d("exec", live, "printenv", key, timeout=15)
    return r.stdout.strip() if r.returncode == 0 else None


def _propagate(auth_token):
    """Recreate every X_WEB consumer so baked env picks up the new values."""
    if not os.path.exists(WIN_ENV_HOST):
        return {"status": "skipped", "why": "windows checkout env missing"}
    orphans = _sweep_orphans()
    if not _lock_free():
        return {"status": "skipped", "why": "fresh .deploy.lock held by "
                "another deployer — rerun `converge` after it clears",
                "orphans_swept": orphans}
    try:
        open(DEPLOY_LOCK, "w").write(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
            "x_session_sync propagate\n")
        r = subprocess.run(
            [DOCKER, "compose", "-f", WIN_COMPOSE, "--env-file", WIN_ENV,
             "up", "-d", "--force-recreate", "--no-deps", *X_CONSUMERS],
            capture_output=True, text=True, timeout=300)
    finally:
        try:
            os.remove(DEPLOY_LOCK)
        except OSError:
            pass
    if r.returncode != 0:
        return {"status": "recreate_failed", "orphans_swept": orphans,
                "err": (r.stderr or r.stdout or "")[-300:]}
    time.sleep(5)
    drift = {}
    for c in X_CONSUMERS:
        v = _container_env(c, "X_WEB_AUTH_TOKEN")
        if v is None or v != auth_token:
            drift[c] = (v or "")[:8]
    return {"status": "propagated" if not drift else "drift",
            "orphans_swept": orphans, "drift": drift or None,
            "verified": len(X_CONSUMERS) - len(drift)}


def _publish(jar, propagate):
    """Store + env mirrors + fleet recreate — the full write path shared
    by sync and converge."""
    auth, ct0 = jar["auth_token"], jar["ct0"]
    _store("X_WEB_AUTH_TOKEN", auth)
    _store("X_WEB_CT0", ct0)
    _store("X_WEB_COOKIES_JSON", json.dumps(jar))
    pairs = (("X_WEB_AUTH_TOKEN", auth), ("X_WEB_CT0", ct0),
             ("X_WEB_COOKIES_JSON", json.dumps(jar)))
    envs = _write_envs(pairs)
    out = {"status": "synced", "cookies": len(jar),
           "auth_token": auth[:8] + "…", "envs": envs}
    out["fleet"] = _propagate(auth) if propagate else {"status": "skipped"}
    return out


def status():
    jar = _load_jar()
    store_auth = _read_secret("X_WEB_AUTH_TOKEN")
    api_env = _container_env("social-api", "X_WEB_AUTH_TOKEN")
    return {
        "bridge": {"cookies": len(jar),
                   "auth": (jar.get("auth_token") or "")[:8] + "…" or None},
        "store": (store_auth or "")[:8] + "…" or None,
        "container_env": {c: (_container_env(c, "X_WEB_AUTH_TOKEN") or "")[:8]
                          for c in X_CONSUMERS},
        "converged": bool(store_auth and api_env == store_auth),
    }


def sync(propagate=True):
    jar = _load_jar()
    if not jar:
        return {"status": "no_bridge_state"}
    live = _probe_jar(jar)
    if live is False:
        return {"status": "bridge_session_dead", "live": live,
                "how": "log in once via noVNC (/novnc/vnc.html on :9223) or "
                       "x_session_login.py — extractor refreshes the files, "
                       "then re-run sync"}
    return _publish(jar, propagate)


def converge(propagate=True):
    """Sibling-race convergence: another agent already minted + stored the
    newest session — push SecretStore truth to .env + fleet."""
    auth = _read_secret("X_WEB_AUTH_TOKEN")
    ct0 = _read_secret("X_WEB_CT0")
    raw = _read_secret("X_WEB_COOKIES_JSON")
    jar = {}
    if raw:
        try:
            jar = json.loads(raw)
        except Exception:
            pass
    jar.setdefault("auth_token", auth)
    jar.setdefault("ct0", ct0)
    if not auth or not ct0:
        return {"status": "store_empty",
                "how": "run sync (from bridge) or x_session_login.py first"}
    live = _probe_jar(jar)
    if live is False:
        return {"status": "store_session_dead",
                "how": "fresh login needed — x_session_login.py, then sync"}
    return _publish(jar, propagate)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    no_prop = "--no-propagate" in sys.argv
    cmd = args[0] if args else "status"
    fn = {"status": lambda: status(),
          "sync": lambda: sync(not no_prop),
          "converge": lambda: converge(not no_prop)}[cmd]
    print(json.dumps(fn(), indent=1, default=str))
