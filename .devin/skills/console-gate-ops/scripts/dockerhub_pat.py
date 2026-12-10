#!/usr/bin/env python3
"""dockerhub_pat.py — mint a Docker Hub personal access token (PAT) via the
Hub API v2-beta, given the account password or an existing PAT.

Flow (docs.docker.com/reference/api/hub/latest):
  1. POST https://hub.docker.com/v2/auth/token  {identifier, secret}
     -> short-lived JWT (works with password OR an existing PAT)
  2. POST https://hub.docker.com/v2/access-tokens  (Bearer JWT)
     {token_label, scopes, expires_at?} -> {token: "dckr_pat_..."}

The PAT is written to ~/cu130-slim/.env as DOCKERHUB_USERNAME /
DOCKERHUB_TOKEN (never printed). With those set, the dockerhub MCP
server and `docker login` private-repo pulls work.

Usage:
  dockerhub_pat.py --username themis128 --password-stdin   # password via stdin
  dockerhub_pat.py --username themis128 --existing-pat     # rotate from a PAT
  dockerhub_pat.py --check                                 # verify .env creds work

Creds are read from env or ~/cu130-slim/.env (DOCKERHUB_USERNAME /
DOCKERHUB_PASSWORD / DOCKERHUB_TOKEN). Never prints secrets.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

HUB = "https://hub.docker.com"
ENV_FILE = Path(os.path.expanduser("~/cu130-slim/.env"))


def _env() -> dict:
    env = dict(os.environ)
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def _post(path: str, body: dict, bearer: str | None = None) -> dict:
    req = urllib.request.Request(
        HUB + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 **({"Authorization": f"Bearer {bearer}"} if bearer else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        raise SystemExit(f"POST {path} -> HTTP {e.code}: {detail}")


def _get(path: str, bearer: str) -> dict:
    req = urllib.request.Request(HUB + path,
                                 headers={"Authorization": f"Bearer {bearer}",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"GET {path} -> HTTP {e.code}")


def mint_pat(username: str, secret: str, label: str = "devin-mcp",
             scopes: list[str] | None = None,
             expires_at: str | None = None) -> str:
    tok = _post("/v2/auth/token", {"identifier": username, "secret": secret})
    jwt = tok.get("access_token") or tok.get("token")
    if not jwt:
        raise SystemExit(f"auth/token returned no access_token: {list(tok)}")
    body = {"token_label": label,
            "scopes": scopes or ["repo:write"]}
    if expires_at:
        body["expires_at"] = expires_at
    resp = _post("/v2/access-tokens", body, bearer=jwt)
    pat = resp.get("token") or resp.get("access_token")
    if not pat:
        raise SystemExit(f"access-tokens returned no token: {list(resp)}")
    return pat


def _write_env(username: str, pat: str) -> None:
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    out, seen = [], set()
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line else ""
        if k in ("DOCKERHUB_USERNAME", "DOCKERHUB_TOKEN"):
            continue
        out.append(line)
        seen.add(k)
    out += [f"DOCKERHUB_USERNAME={username}", f"DOCKERHUB_TOKEN={pat}"]
    ENV_FILE.write_text("\n".join(out) + "\n")
    os.chmod(ENV_FILE, 0o600)


def _check(username: str, secret: str) -> int:
    tok = _post("/v2/auth/token", {"identifier": username, "secret": secret})
    jwt = tok.get("access_token") or tok.get("token")
    if not jwt:
        print("auth/token: no access_token in response")
        return 1
    me = _get("/v2/user", jwt)
    print(f"auth OK — user={me.get('username') or me.get('full_name') or '?'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--username", default=None)
    ap.add_argument("--password-stdin", action="store_true")
    ap.add_argument("--existing-pat", action="store_true",
                    help="use DOCKERHUB_TOKEN/.env token as the auth secret")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--label", default="devin-mcp")
    ap.add_argument("--scopes", default="repo:write")
    ap.add_argument("--expires-at", default=None)
    ap.add_argument("--no-write-env", action="store_true")
    a = ap.parse_args()

    env = _env()
    username = a.username or env.get("DOCKERHUB_USERNAME", "")
    if not username:
        raise SystemExit("no username — pass --username or set DOCKERHUB_USERNAME")

    if a.check:
        secret = env.get("DOCKERHUB_TOKEN") or env.get("DOCKERHUB_PASSWORD", "")
        if not secret:
            raise SystemExit("no DOCKERHUB_TOKEN/DOCKERHUB_PASSWORD in env")
        return _check(username, secret)

    if a.password_stdin:
        secret = sys.stdin.read().strip()
    elif a.existing_pat:
        secret = env.get("DOCKERHUB_TOKEN", "")
    else:
        secret = env.get("DOCKERHUB_PASSWORD") or env.get("DOCKERHUB_TOKEN", "")
    if not secret:
        raise SystemExit("no secret — pass --password-stdin or set "
                         "DOCKERHUB_PASSWORD/DOCKERHUB_TOKEN")

    pat = mint_pat(username, secret, label=a.label,
                   scopes=a.scopes.split(","), expires_at=a.expires_at)
    if not a.no_write_env:
        _write_env(username, pat)
        print(f"PAT minted (label={a.label}) and written to .env "
              f"as DOCKERHUB_TOKEN — value not printed")
    else:
        print("PAT minted — NOT written (--no-write-env); store it yourself")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
