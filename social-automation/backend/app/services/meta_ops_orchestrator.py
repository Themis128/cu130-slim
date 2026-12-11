"""meta_ops_orchestrator — the Meta brain.

A bounded task router for Meta-platform work. Agents, skills and operators
drop JSON tasks on a Redis inbox (``meta_ops:inbox``); the
``drain_meta_ops_inbox`` Celery task (queue ``meta``, every 15 min) pops
them, dispatches to a WHITELISTED handler registry — thin wrappers over the
existing ``/app/scripts/*`` ops tools — journals every outcome to the team
company brain, dead-letters unknown kinds, and Telegram-alerts failures.

Safety contract (mirrors ops_agent):
- Handlers are a fixed registry — no arbitrary command execution. Payloads
  may only fill the ``{account}`` argv placeholder.
- Every subprocess carries a hard timeout below the task soft limit
  (external-call-budget rule).
- Journal/alert paths are best-effort and can never break the drain.
- Unknown kinds dead-letter instead of looping forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.social_account import SocialAccount
from app.models.user import Team

logger = logging.getLogger(__name__)

INBOX_KEY = "meta_ops:inbox"
DEAD_KEY = "meta_ops:dead"
LAST_DRAIN_KEY = "meta_ops:last_drain"
SCRIPT_DIR = "/app/scripts"
APP_DIR = "/app"
SCRIPT_TIMEOUT = 110.0  # hard cap per handler — well under any task soft limit
MAX_TASKS_PER_DRAIN = 10
TAIL_CHARS = 1800

# kind -> (script basename, argv template). "{account}" is the only payload
# substitution and is passed as a single argv element (no shell).
HANDLERS: dict[str, tuple[str, list[str]]] = {
    # Read-only inventory / health probes
    "meta_accounts": ("meta_tool.py", ["accounts"]),
    "ig_accounts": ("instagram_tool.py", ["accounts"]),
    "infra_probe": ("meta_infra.py", ["probe"]),
    "account_truth_meta": ("account_truth.py", ["--platform", "meta", "--json"]),
    # Mutating lanes — idempotent by design; still bounded to the registry
    "infra_chain": ("meta_infra.py", ["chain"]),
    "token_debug": ("meta_tool.py", ["debug-token", "--account", "{account}"]),
}


async def _redis():
    import redis.asyncio as aioredis

    from app.core.config import get_settings

    return aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)


# ── Inbox ─────────────────────────────────────────────────────────────


async def enqueue(
    kind: str,
    payload: dict | None = None,
    note: str = "",
    *,
    client=None,
) -> str:
    """Push a task onto the Meta-brain inbox. Returns the task id."""
    task = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "payload": payload or {},
        "note": note,
        "ts": datetime.now(UTC).isoformat(),
    }
    raw = json.dumps(task)
    own = client is None
    r = client or await _redis()
    try:
        await r.rpush(INBOX_KEY, raw)
    finally:
        if own:
            await r.aclose()
    return str(task["id"])


async def pending(limit: int = MAX_TASKS_PER_DRAIN, *, client=None) -> list[str]:
    """Raw inbox entries, oldest first — for CLI/status surfaces."""
    own = client is None
    r = client or await _redis()
    try:
        return list(await r.lrange(INBOX_KEY, 0, limit - 1))
    finally:
        if own:
            await r.aclose()


# ── Dispatch ──────────────────────────────────────────────────────────


async def _run_script(script: str, args: list[str]) -> dict[str, Any]:
    """Run an /app/scripts ops tool; return {ok, rc, tail}. Never raises."""
    argv = [sys.executable, os.path.join(SCRIPT_DIR, script), *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=APP_DIR,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=SCRIPT_TIMEOUT)
        return {
            "ok": proc.returncode == 0,
            "rc": proc.returncode,
            "tail": out.decode("utf-8", "replace")[-TAIL_CHARS:],
        }
    except TimeoutError:
        return {"ok": False, "rc": None, "tail": f"timeout after {SCRIPT_TIMEOUT}s"}
    except Exception as exc:  # noqa: BLE001 — a spawn failure is a task result, not a crash
        return {"ok": False, "rc": None, "tail": f"spawn failed: {exc}"}


def _build_args(template: list[str], payload: dict) -> list[str]:
    account = str(payload.get("account") or "")
    return [a.replace("{account}", account) for a in template]


async def _dispatch(kind: str, payload: dict) -> dict[str, Any]:
    script, template = HANDLERS[kind]
    needs_account = any("{account}" in a for a in template)
    if needs_account and not payload.get("account"):
        return {"ok": False, "rc": None, "tail": "missing required payload.account"}
    args = _build_args(template, payload)
    result = await _run_script(script, args)
    result["script"] = script
    result["argv"] = " ".join(args)
    return result


# ── Drain ─────────────────────────────────────────────────────────────


async def _teams_with_accounts(db: AsyncSession) -> list[Team]:
    return list(
        (
            await db.execute(
                select(Team)
                .where(exists().where(SocialAccount.team_id == Team.id))
                .order_by(Team.name)
            )
        ).scalars().all()
    )


async def _journal(teams: list[Team], task: dict, result: dict) -> None:
    """Best-effort company-brain memory write — never breaks the drain."""
    try:
        from app.services import company_brain

        tid = task.get("id", "?")
        kind = task.get("kind", "?")
        head = "ok" if result.get("ok") else f"FAIL rc={result.get('rc')}"
        tail = (result.get("tail") or "").strip().splitlines()
        last = tail[-1][:200] if tail else "(no output)"
        text = f"meta-ops task {tid} kind={kind} {head} — {last}"
        for team in teams:
            await company_brain.remember(
                team.id,
                f"metaops-{tid}",
                text,
                metadata={
                    "kind": "meta-ops-task",
                    "task": tid,
                    "task_kind": kind,
                    "ok": bool(result.get("ok")),
                },
            )
    except Exception:  # noqa: BLE001
        logger.warning("meta-ops journal failed", exc_info=True)


async def _dead_letter(r, raw: str, reason: str) -> None:
    try:
        await r.rpush(
            DEAD_KEY,
            json.dumps({"raw": raw, "reason": reason, "ts": datetime.now(UTC).isoformat()}),
        )
    except Exception:  # noqa: BLE001
        logger.warning("meta-ops dead-letter write failed", exc_info=True)


async def _alert_failure(task: dict, result: dict) -> None:
    """P2 ops alert on handler failure — deduped by send_telegram_alert."""
    try:
        from app.services.slack_notifications import send_telegram_alert

        tail = (result.get("tail") or "").strip().splitlines()
        last = tail[-1][:200] if tail else "(no output)"
        await send_telegram_alert(
            "ops",
            f"meta-ops task {task.get('id','?')} kind={task.get('kind','?')} failed "
            f"(rc={result.get('rc')}): {last}",
        )
    except Exception:  # noqa: BLE001
        logger.warning("meta-ops failure alert failed", exc_info=True)


async def _touch_heartbeat(r) -> None:
    try:
        await r.set(LAST_DRAIN_KEY, str(int(datetime.now(UTC).timestamp())))
    except Exception:  # noqa: BLE001
        logger.warning("meta-ops heartbeat write failed", exc_info=True)


async def drain(db: AsyncSession, limit: int = MAX_TASKS_PER_DRAIN) -> dict:
    """Pop up to `limit` inbox tasks, dispatch, journal, alert. Returns stats."""
    r = await _redis()
    try:
        items = list(await r.lrange(INBOX_KEY, 0, max(0, limit) - 1))
    finally:
        await r.aclose()

    stats = {"seen": len(items), "done": 0, "failed": 0, "dead": 0}
    if not items:
        return stats

    teams = await _teams_with_accounts(db)
    r = await _redis()
    try:
        await _touch_heartbeat(r)
        for raw in items:
            try:
                task = json.loads(raw)
            except Exception:  # noqa: BLE001
                await r.lrem(INBOX_KEY, 1, raw)
                await _dead_letter(r, raw, "unparseable JSON")
                stats["dead"] += 1
                continue

            kind = str(task.get("kind") or "")
            if kind not in HANDLERS:
                await r.lrem(INBOX_KEY, 1, raw)
                await _dead_letter(r, raw, f"unknown kind {kind!r}")
                stats["dead"] += 1
                continue

            result = await _dispatch(kind, task.get("payload") or {})
            await _journal(teams, task, result)
            await r.lrem(INBOX_KEY, 1, raw)
            if result.get("ok"):
                stats["done"] += 1
            else:
                stats["failed"] += 1
                await _alert_failure(task, result)
    finally:
        await r.aclose()
    return stats
