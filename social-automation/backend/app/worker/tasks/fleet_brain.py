"""Fleet-brain — LLM policy layer over the stack-ops control plane.

Runs every 15 minutes via celery-beat on the default queue. Reads the
stack-ops fleet status (GET /status), asks the local DMR model for a
bounded policy decision (strict JSON schema), then sanitizes every
proposed action through a deterministic whitelist before anything runs.

Modes (settings.FLEET_BRAIN_MODE):
    advise (default) — decide + journal + report, never touch stack-ops
    act              — additionally apply whitelisted actions via the API
    off              — no-op

Guardrails are enforced after the LLM answers — the model proposes, the
sanitizer disposes:

    * service must appear in the live /status map (managed set only —
      infra like postgres/redis/social-api/workers is not managed by
      stack-ops and therefore can never be targeted)
    * action in {"wake", "sleep", "keepawake"} — never docker stop/rm
    * never sleep a service with active connections or a keepawake hold
    * never wake/sleep a service already in the wanted state
    * keepawake ttl clamped to [60, FLEET_BRAIN_KEEPAWAKE_MAX_TTL]
    * per-service cooldown (FLEET_BRAIN_COOLDOWN_S) between applied actions
    * at most FLEET_BRAIN_MAX_ACTIONS actions per cycle

Fallback (ABPM safe reversion): any failure — DMR down, stack-ops
unreachable, malformed policy — leaves the deterministic mesh
(stack-ops sleeper + autoheal + compose-healer) running unchanged. The
fleet-brain is advisory, never load-bearing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from app.worker._async import run_async
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

_ALLOWED_ACTIONS = ("wake", "sleep", "keepawake")

_JOURNAL_KEY = "fleet_brain:journal"
_JOURNAL_CAP = 50
_STATUS_KEY = "fleet_brain:last"
_STATUS_TTL = 3600
_LAST_ACTION_KEY = "fleet_brain:last_actions"

_SYSTEM = (
    "You are the fleet-brain policy layer for a Docker Compose estate. "
    "A deterministic mesh already sleeps idle containers on timers and "
    "wakes them on connections; you provide higher-level policy: which "
    "services should be awake, asleep, or held awake given the observed "
    "fleet state. Reply with JSON only. Propose few, high-confidence "
    "actions — an empty actions list is a perfectly good answer."
)

_POLICY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "service": {"type": "string"},
                    "action": {"type": "string", "enum": list(_ALLOWED_ACTIONS)},
                    "ttl": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["service", "action"],
            },
        },
        "note": {"type": "string"},
    },
    "required": ["actions"],
}


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return run_async(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(run_async, coro).result()


async def _fetch_status(client: httpx.AsyncClient, base_url: str) -> dict[str, dict]:
    """GET stack-ops /status → {name: {state, last_active_ago_s, ...}}."""
    resp = await client.get(f"{base_url}/status", timeout=15.0)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


async def _load_journal(redis_url: str, n: int = 10) -> tuple[list[dict], dict[str, float]]:
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(redis_url, decode_responses=True)
        try:
            raw = await r.lrange(_JOURNAL_KEY, 0, n - 1)
            actions = await r.hgetall(_LAST_ACTION_KEY)
        finally:
            await r.aclose()
        journal = [json.loads(x) for x in raw if isinstance(x, str)]
        last_actions = {k: float(v) for k, v in actions.items()}
        return journal, last_actions
    except Exception as exc:  # noqa: BLE001
        logger.debug("fleet-brain: journal load failed: %s", exc)
        return [], {}


async def _publish(redis_url: str, entry: dict, applied: dict[str, float]) -> None:
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(redis_url, decode_responses=True)
        try:
            await r.lpush(_JOURNAL_KEY, json.dumps(entry))
            await r.ltrim(_JOURNAL_KEY, 0, _JOURNAL_CAP - 1)
            await r.setex(_STATUS_KEY, _STATUS_TTL, json.dumps(entry))
            if applied:
                await r.hset(_LAST_ACTION_KEY, mapping={k: str(v) for k, v in applied.items()})
        finally:
            await r.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.debug("fleet-brain: journal publish failed: %s", exc)


def _build_prompt(status: dict[str, dict], journal: list[dict]) -> str:
    lines = ["service | state | last_active_ago_s | active_conns | keepawake_s"]
    for name in sorted(status):
        s = status[name]
        lines.append(f"{name} | {s.get('state')} | {s.get('last_active_ago_s')} | {s.get('active_conns')} | {s.get('keepawake_s')}")
    recent = json.dumps(journal[:10], default=str)[:2000] if journal else "none"
    return (
        "Fleet status from the stack-ops control plane:\n"
        + "\n".join(lines)
        + "\n\nRecent fleet-brain decisions:\n"
        + recent
        + "\n\nDecide the optimal policy now. Allowed actions per service: "
        "'wake', 'sleep', 'keepawake' (ttl seconds). Do not propose "
        "actions on services already in the wanted state, and never "
        "sleep a service that has active connections or a keepawake "
        "hold. Prefer no action over a speculative one."
    )


def _sanitize(
    raw: dict,
    status: dict[str, dict],
    last_actions: dict[str, float],
    *,
    now: float,
    max_actions: int,
    cooldown_s: int,
    max_ttl: int,
) -> tuple[list[dict], list[str]]:
    """Whitelist-filter LLM proposals. Returns (actions, rejected-reasons)."""
    items = raw.get("actions")
    if not isinstance(items, list):
        return [], ["policy payload has no actions list"]

    out: list[dict] = []
    rejected: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            rejected.append("non-object action dropped")
            continue
        svc = str(item.get("service") or "")
        act = str(item.get("action") or "").lower()
        reason = str(item.get("reason") or "")[:200]

        if svc not in status:
            rejected.append(f"{svc or '?'}: not a managed service")
            continue
        if act not in _ALLOWED_ACTIONS:
            rejected.append(f"{svc}: action '{act}' not allowed")
            continue

        st = status[svc]
        state = str(st.get("state") or "")
        running = state in ("running", "up", "healthy")
        if act == "wake" and running:
            rejected.append(f"{svc}: already running")
            continue
        if act == "sleep":
            if not running:
                rejected.append(f"{svc}: already down")
                continue
            if int(st.get("active_conns") or 0) > 0:
                rejected.append(f"{svc}: has active connections")
                continue
            if int(st.get("keepawake_s") or 0) > 0:
                rejected.append(f"{svc}: keepawake hold active")
                continue

        ttl = None
        if act == "keepawake":
            try:
                ttl = max(60, min(int(item.get("ttl") or 1800), max_ttl))
            except (TypeError, ValueError):
                ttl = 1800

        last = last_actions.get(svc, 0.0)
        if last and now - last < cooldown_s:
            rejected.append(f"{svc}: cooldown ({int(cooldown_s - (now - last))}s left)")
            continue

        out.append({"service": svc, "action": act, "ttl": ttl, "reason": reason})
        if len(out) >= max_actions:
            rejected.append("action budget reached — remainder dropped")
            break
    return out, rejected


async def _apply_action(client: httpx.AsyncClient, base_url: str, action: dict) -> dict:
    """Execute ONE whitelisted action via the stack-ops control API."""
    svc, act, ttl = action["service"], action["action"], action["ttl"]
    if act == "wake":
        resp = await client.post(f"{base_url}/wake/{svc}", timeout=60.0)
    elif act == "sleep":
        resp = await client.post(f"{base_url}/sleep/{svc}", timeout=30.0)
    else:
        resp = await client.post(f"{base_url}/keepawake/{svc}", params={"ttl": ttl}, timeout=15.0)
    return {"ok": resp.status_code == 200, "status": resp.status_code, "body": resp.text[:200]}


async def _orchestrate() -> dict:
    from app.core.config import get_settings
    from app.services.dmr import call_dmr_chat

    settings = get_settings()
    mode = (settings.FLEET_BRAIN_MODE or "off").lower()
    if mode == "off":
        return {"mode": "off", "actions": []}
    base_url = (settings.STACK_OPS_URL or "http://stack-ops:8787").rstrip("/")
    now = time.time()

    journal, last_actions = await _load_journal(settings.REDIS_URL)
    status: dict[str, dict] = {}
    async with httpx.AsyncClient() as client:
        try:
            status = await _fetch_status(client, base_url)
        except Exception as exc:
            entry = {
                "ts": now,
                "mode": mode,
                "error": f"stack-ops status unreachable: {exc}",
                "actions": [],
                "applied": [],
                "rejected": [],
            }
            await _publish(settings.REDIS_URL, entry, {})
            logger.warning("fleet-brain: stack-ops unreachable: %s", exc)
            return entry

        prompt = _build_prompt(status, journal)
        try:
            kwargs: dict[str, Any] = {
                "schema": _POLICY_SCHEMA,
                "system": _SYSTEM,
                "max_tokens": 800,
                "temperature": 0.2,
                "timeout": 90.0,
            }
            if settings.FLEET_BRAIN_MODEL:
                kwargs["model_override"] = settings.FLEET_BRAIN_MODEL
            result = await call_dmr_chat(prompt, **kwargs)
        except Exception as exc:
            entry = {
                "ts": now,
                "mode": mode,
                "error": f"DMR policy call failed: {exc}",
                "actions": [],
                "applied": [],
                "rejected": [],
            }
            await _publish(settings.REDIS_URL, entry, {})
            await _alert("intel", f"[fleet-brain] DMR policy call failed: {exc}")
            logger.warning("fleet-brain: DMR call failed: %s", exc)
            return entry

        raw = result.get("json") if isinstance(result, dict) else None
        if not isinstance(raw, dict):
            entry = {
                "ts": now,
                "mode": mode,
                "error": "policy response not valid JSON object",
                "raw_head": str(result)[:300],
                "actions": [],
                "applied": [],
                "rejected": [],
            }
            await _publish(settings.REDIS_URL, entry, {})
            await _alert("intel", "[fleet-brain] malformed policy response — no actions taken")
            return entry

        actions, rejected = _sanitize(
            raw,
            status,
            last_actions,
            now=now,
            max_actions=settings.FLEET_BRAIN_MAX_ACTIONS,
            cooldown_s=settings.FLEET_BRAIN_COOLDOWN_S,
            max_ttl=settings.FLEET_BRAIN_KEEPAWAKE_MAX_TTL,
        )

        applied: list[dict] = []
        applied_ts: dict[str, float] = {}
        if mode == "act" and actions:
            for a in actions:
                try:
                    res = await _apply_action(client, base_url, a)
                except Exception as exc:
                    res = {"ok": False, "status": 0, "body": str(exc)[:200]}
                applied.append({**a, **res})
                if res["ok"]:
                    applied_ts[a["service"]] = now

        entry = {
            "ts": now,
            "mode": mode,
            "note": str(raw.get("note") or "")[:300],
            "actions": actions,
            "applied": applied,
            "rejected": rejected,
        }
        await _publish(settings.REDIS_URL, entry, applied_ts)

    if applied:
        lines = [
            (f"{a['service']}: {a['action']}" + (f" ttl={a['ttl']}" if a.get("ttl") else "") + f" → {'ok' if a['ok'] else 'FAIL ' + str(a.get('status'))}")
            for a in applied
        ]
        await _alert("ops", "[fleet-brain] applied fleet actions:\n" + "\n".join(lines))
    elif actions and mode == "advise":
        lines = [f"{a['service']}: {a['action']} — {a['reason'] or 'no reason'}" for a in actions]
        await _alert("intel", "[fleet-brain] advised (not applied):\n" + "\n".join(lines))
    return entry


async def _alert(severity: str, text: str) -> None:
    try:
        from app.services.slack_notifications import send_telegram_alert

        await send_telegram_alert(severity, text[:3500])
    except Exception as exc:  # noqa: BLE001
        logger.debug("fleet-brain: alert failed: %s", exc)


@celery_app.task(name="app.worker.tasks.fleet_brain.run_fleet_brain_orchestrate")
def run_fleet_brain_orchestrate() -> dict:
    """One fleet-brain policy cycle over the stack-ops control plane.

    Beat cadence 15 min. Default mode is ``advise`` — decisions are
    journaled and reported but nothing is applied. ``act`` applies the
    whitelisted subset via the stack-ops API. The deterministic mesh
    remains authoritative; this layer only proposes fleet policy.
    """
    return _run_async(_orchestrate())
