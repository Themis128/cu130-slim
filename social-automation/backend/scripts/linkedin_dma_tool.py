#!/usr/bin/env python3
"""LinkedIn Member Data Portability (DMA) ops — member snapshot + changelog
via the DMA REST endpoints on the r_dma_portability_self_serve token.

Token lives in the secret store as LINKEDIN_MEMBER_DP_TOKEN (store-only key,
no .env mirror). App: cloudless-gr-dma-member (265100977).

CRITICAL: DMA endpoints accept ONLY `Linkedin-Version: 202312` — every
monthly YYYYMM version returns 426 NONEXISTENT_VERSION.

    python scripts/linkedin_dma_tool.py status
    python scripts/linkedin_dma_tool.py enable
    python scripts/linkedin_dma_tool.py snapshot INBOX [start]
    python scripts/linkedin_dma_tool.py changelog [start_ms] [count]
    python scripts/linkedin_dma_tool.py probe
"""

import asyncio
import json
import sys
import time

import httpx

API = "https://api.linkedin.com/rest"
# DMA endpoints reject monthly versions — 202312 is the only accepted value.
VER = "202312"
TOKEN_KEY = "LINKEDIN_MEMBER_DP_TOKEN"


async def _token() -> str:
    from app.services.secret_store import SecretStore

    tok = await SecretStore().get(TOKEN_KEY)
    if not tok:
        raise SystemExit(f"{TOKEN_KEY} not found in secret store")
    return str(tok)


def _headers(tok: str) -> dict:
    return {
        "Authorization": f"Bearer {tok}",
        "Linkedin-Version": VER,
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    }


async def _get(path: str, params: dict | None = None) -> dict:
    tok = await _token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(f"{API}{path}", params=params or {}, headers=_headers(tok))
        return {"status": resp.status_code, "body": _safe_json(resp)}


async def _post(path: str, payload: dict | None = None) -> dict:
    tok = await _token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{API}{path}", json=payload or {}, headers=_headers(tok))
        return {"status": resp.status_code, "body": _safe_json(resp)}


def _safe_json(resp: httpx.Response):
    try:
        return resp.json()
    except Exception:
        return resp.text[:500]


def _print(obj) -> None:
    # full JSON to stdout — callers pipe to jq/files; no truncation
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


async def cmd_status() -> None:
    _print(await _get("/memberAuthorizations", {"q": "memberAndApplication"}))


async def cmd_enable() -> None:
    # 409 = already authorized (consent auto-started archiving) — harmless.
    _print(await _post("/memberAuthorizations", {}))


async def cmd_snapshot(domain: str, start: int = 0) -> None:
    _print(await _get("/memberSnapshotData", {"q": "criteria", "domain": domain.upper(), "start": start}))


async def cmd_changelog(start_ms: int = 0, count: int = 50) -> None:
    params: dict = {"q": "memberAndApplication", "count": min(count, 50)}
    if start_ms:
        params["startTime"] = start_ms
    elif start_ms == 0:
        # default: last 28 days (API lookback limit)
        params["startTime"] = int((time.time() - 28 * 86400) * 1000)
    _print(await _get("/memberChangeLogs", params))


async def cmd_probe() -> None:
    """Cheap liveness check — changelog for the last hour."""
    params = {
        "q": "memberAndApplication",
        "count": 1,
        "startTime": int((time.time() - 3600) * 1000),
    }
    res = await _get("/memberChangeLogs", params)
    ok = res["status"] == 200
    print(f"LINKEDIN_MEMBER_DP_TOKEN probe: {'LIVE' if ok else 'FAIL'} (HTTP {res['status']})")
    if not ok:
        _print(res["body"])


async def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        await cmd_status()
    elif cmd == "enable":
        await cmd_enable()
    elif cmd == "snapshot":
        domain = sys.argv[2] if len(sys.argv) > 2 else "INBOX"
        start = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        await cmd_snapshot(domain, start)
    elif cmd == "changelog":
        start_ms = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        count = int(sys.argv[3]) if len(sys.argv) > 3 else 50
        await cmd_changelog(start_ms, count)
    elif cmd == "probe":
        await cmd_probe()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    asyncio.run(main())
