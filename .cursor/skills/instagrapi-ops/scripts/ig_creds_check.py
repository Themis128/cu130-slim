#!/usr/bin/env python3
"""Instagrapi credential + session health check for SocialAuto.

Verifies the full credential chain for an IG account WITHOUT logging
secrets:

  1. .env values (INSTAGRAM_USERNAME / INSTAGRAM_PASSWORD)
  2. Container env inside social-api (frozen at create time — drift
     detector for post-rotation containers)
  3. social_secrets store values (INSTAGRAM_PASSWORD* keys)
  4. Cached session blob presence + age (/app/uploads/.instagrapi/)
  5. instagrapi library version
  6. Optional live login probe (--login) — reports the typed exception
     class so needs_upgrade masking is visible (see SKILL.md: the real
     error is often a recovery screen, not a version problem)

Usage:
  docker exec social-api python /app/app/scripts/ig_creds_check.py
  docker exec social-api python /app/app/scripts/ig_creds_check.py --login cloudless.gr

Run inside social-api (has instagrapi + secret store + env). Never
prints passwords, sessionids, or settings blobs.
"""
import os
import sys

sys.path.insert(0, "/app")


def _mask(v):
    return f"len={len(v or '')}"


def check_env():
    u = os.environ.get("INSTAGRAM_USERNAME", "")
    p = os.environ.get("INSTAGRAM_PASSWORD", "")
    print(f"container env: USERNAME={u!r} PASSWORD={_mask(p)}")
    return u, p


def check_secret_store():
    try:
        import asyncio
        import logging
        logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
        from app.services.secret_store import SecretStore

        async def go():
            st = SecretStore()
            for k in ("INSTAGRAM_PASSWORD", "INSTAGRAM_PASSWORD_T_BALTZAKIS"):
                v = await st.get(k)
                print(f"secret {k}: {_mask(v)}")

        asyncio.run(go())
    except Exception as e:  # noqa: BLE001
        print("secret store: ERR", str(e)[:100])


def check_session_blob(username):
    d = "/app/uploads/.instagrapi"
    if not os.path.isdir(d):
        print("session dir: missing")
        return
    import glob, time
    for f in glob.glob(d + "/*.json"):
        age_h = (time.time() - os.path.getmtime(f)) / 3600
        print(f"session blob: {os.path.basename(f)} age={age_h:.0f}h")


def check_version():
    import instagrapi
    print("instagrapi:", instagrapi.__version__)


def login_probe(username, password):
    import logging
    logging.disable(logging.WARNING)
    from instagrapi import Client
    cl = Client()
    cl.delay_range = [1, 2]
    try:
        cl.login(username, password)
        print("LOGIN OK user_id:", cl.user_id)
        return True
    except Exception as e:  # noqa: BLE001
        print("LOGIN FAIL:", type(e).__name__, "-", str(e)[:160])
        # upstream: needs_upgrade often masks a recovery screen — surface last_json
        j = getattr(cl, "last_json", {}) or {}
        keys = [k for k in ("error_type", "message", "status") if k in j]
        if keys:
            print("last_json:", {k: str(j[k])[:120] for k in keys})
        return False


def main():
    do_login = "--login" in sys.argv
    target = sys.argv[sys.argv.index("--login") + 1] if do_login and len(sys.argv) > sys.argv.index("--login") + 1 else None

    check_version()
    u, p = check_env()
    check_secret_store()
    check_session_blob(u)
    if do_login:
        username = target or u
        password = p
        if target and target != u:
            # per-profile key from secret store
            import asyncio
            import logging
            logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
            from app.services.secret_store import SecretStore

            async def go():
                return await SecretStore().get(f"INSTAGRAM_PASSWORD_{target.upper().replace('.', '_')}")
            password = asyncio.run(go()) or p
        login_probe(username, password)


if __name__ == "__main__":
    main()
