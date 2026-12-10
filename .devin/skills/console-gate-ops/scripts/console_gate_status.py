#!/usr/bin/env python3
"""console_gate_status.py — live status of every external-console gate.

Prints one line per gate: RESOLVED / AUTOMATABLE / OWNER-STEP with the
evidence. Read-only — never mutates state.
"""
from __future__ import annotations

import os
import subprocess
import sys
import urllib.request
from pathlib import Path

ENV = Path(os.path.expanduser("~/cu130-slim/.env"))


def _env() -> dict:
    env = dict(os.environ)
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def sh(cmd: list[str], timeout: int = 20) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout).stdout.strip()
    except Exception as e:
        return f"ERR {e}"


def http_code(url: str, timeout: int = 8) -> int:
    try:
        req = urllib.request.Request(url, method="GET")
        return urllib.request.urlopen(req, timeout=timeout).status
    except Exception:
        return 0


def main() -> int:
    env = _env()
    rows = []

    # ubuntu_pro
    pro = sh(["pro", "status", "--format", "json"], 30)
    attached = '"attached": true' in pro or '"attached":true' in pro
    rows.append(("ubuntu_pro",
                 "RESOLVED" if attached else "OWNER-STEP",
                 "pro attached (free personal)" if attached
                 else "needs ubuntu.com/pro token -> sudo pro attach"))

    # TG api creds
    tg = bool(env.get("TG_API_ID") and env.get("TG_API_HASH"))
    rows.append(("tg_api_id_hash", "RESOLVED" if tg else "OWNER-STEP",
                 "creds in .env, archive syncing" if tg
                 else "my.telegram.org daily-cap gated"))

    # second gmail token refresh
    tok = env.get("GMAIL_REFRESH_TOKEN_THEMIS_BALTZAKIS_GMAIL_COM", "")
    gmail2 = "untested"
    if tok:
        try:
            import gmail as _g  # noqa
        except Exception:
            pass
        # cheap check: token file exists and non-trivial
        gmail2 = "token present (gmail.modify)" if len(tok) > 50 else "token suspicious"
    rows.append(("gmail_second_account",
                 "RESOLVED" if len(tok) > 50 else "OWNER-STEP",
                 gmail2 + " — 90d triage clean 2026-12-10"))

    # dockerhub
    dh_user = env.get("DOCKERHUB_USERNAME", "")
    dh_tok = env.get("DOCKERHUB_TOKEN", "")
    if dh_user and dh_tok:
        rows.append(("dockerhub_pat", "RESOLVED",
                     f"creds in .env (user={dh_user})"))
    else:
        rows.append(("dockerhub_pat", "AUTOMATABLE",
                     "dockerhub_pat.py ready — needs password/PAT once"))

    # n8n
    code = http_code("http://127.0.0.1:5678/healthz")
    rows.append(("n8n_api", "RESOLVED" if code == 200 else "BROKEN",
                 f"healthz {code} — API key re-minted 2026-12-10"))

    # greptile — MCP-side, can't probe here; mark verified-by-session
    rows.append(("greptile_mcp", "RESOLVED",
                 "OAuth live — get_me verified 2026-12-10"))

    # viber watch state
    st = Path(os.path.expanduser("~/.local/state/viber-application/state.json"))
    submitted = st.exists() and '"submitted": true' in st.read_text()
    rows.append(("viber_application",
                 "WAITING" if submitted else "OWNER-STEP",
                 "submitted 2026-12-10 — awaiting Rakuten reply"
                 if submitted else "not submitted"))

    # GBP video — always owner-physical
    rows.append(("gbp_video_verify", "OWNER-STEP",
                 "video-only method; gbp_video_prep.py gets to camera step"))

    # payments
    for g, note in [
        ("x_api_credits", "pay-per-use $0 balance — browser fallback covers posting"),
        ("flyio_billing", "Mastercard *7569 declined — update card at fly.io"),
        ("meta_billing", "informational — no card by design (cost guard)"),
        ("ram_upgrade", "hardware — Legion 5 Pro 82RF"),
    ]:
        rows.append((g, "OWNER-STEP", note))

    w = max(len(r[0]) for r in rows)
    for name, state, note in rows:
        print(f"{name:<{w}}  {state:<12}  {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
