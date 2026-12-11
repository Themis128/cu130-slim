"""Engineering brain — the meta-orchestrator that delegates code work.

Sits one layer above the ops-agent: the ops-agent triages incidents with
task-level reruns; when those are exhausted (or an incident is critical),
the failure is no longer an ops problem — it is an *engineering* problem.
This sweep detects that handoff, packages the incident into an agent-ready
delegation packet, and dispatches it to the engineering rails:

1. GitHub issue rail (primary) — opens an issue in the repo labelled
   ``eng-brain`` + ``agent-ready`` with a self-contained prompt a coding
   agent (Devin, Cursor, human) can execute without rediscovering context.
   Both humans and agent sweeps consume the issue queue, so the issue IS
   the delegation.
2. Telegram rail — severity-routed alert with the issue link so the owner
   sees every delegation the moment it happens.

Lifecycle is tracked in the incident's own ``detail['eng_delegation']``
jsonb — no migration, survives restarts, queryable. A reconcile pass
closes issues whose incidents resolved. Dedupe is authoritative in the DB;
the fingerprint marker is also embedded in the issue body for humans.

Safety contract (mirrors ops-agent):
- Read-only against the stack: never restarts containers, never reruns
  tasks — delegation, not execution.
- Caps: ENG_BRAIN_MAX_DELEGATIONS new issues per sweep; incidents younger
  than ENG_BRAIN_MIN_AGE_MINUTES are left to the ops-agent first.
- LLM polish is advisory-only: packet structure, labels, caps and the
  close/reopen lifecycle are deterministic and never LLM-touched.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ops_incident import IncidentSeverity, IncidentStatus, OpsIncident

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
ISSUE_LABELS = ["eng-brain", "agent-ready"]
OPS_AGENT_MAX_ATTEMPTS = 3  # mirror of ops_agent.MAX_AGENT_ATTEMPTS

LIVE_STATUSES = (
    IncidentStatus.OPEN,
    IncidentStatus.TRIAGED,
    IncidentStatus.ACTIONED,
    IncidentStatus.ESCALATED,
)


def _settings():
    from app.core.config import get_settings

    return get_settings()


# ---------------------------------------------------------------------------
# Candidate selection — the handoff point from ops automation to engineering
# ---------------------------------------------------------------------------


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def is_exhausted(inc: OpsIncident, now: datetime, min_age: timedelta) -> bool:
    """True when automation has definitively failed this incident.

    Two lanes: the ops-agent burned its whitelisted reruns, or the incident
    is critical and aged past the grace window. Young incidents are always
    left to the ops-agent first — the brain must not preempt automation.
    """
    first_seen = _aware(inc.first_seen) or _aware(inc.created_at)
    if first_seen is None:
        return False
    age = now - first_seen
    if age < min_age:
        return False
    if (inc.agent_attempts or 0) >= OPS_AGENT_MAX_ATTEMPTS:
        return True
    return inc.severity == IncidentSeverity.CRITICAL


def already_delegated(inc: OpsIncident) -> dict | None:
    detail = inc.detail if isinstance(inc.detail, dict) else {}
    deleg = detail.get("eng_delegation")
    return deleg if isinstance(deleg, dict) and deleg.get("issue_number") else None


async def select_candidates(db: AsyncSession, now: datetime) -> list[OpsIncident]:
    s = _settings()
    min_age = timedelta(minutes=s.ENG_BRAIN_MIN_AGE_MINUTES)
    rows = (
        (await db.execute(select(OpsIncident).where(OpsIncident.status.in_(LIVE_STATUSES)).order_by(OpsIncident.first_seen)))
        .scalars()
        .all()
    )
    out = []
    for inc in rows:
        if already_delegated(inc):
            continue
        if is_exhausted(inc, now, min_age):
            out.append(inc)
    return out[: s.ENG_BRAIN_MAX_DELEGATIONS]


# ---------------------------------------------------------------------------
# Delegation packet — deterministic agent-ready markdown
# ---------------------------------------------------------------------------


def build_packet(inc: OpsIncident) -> tuple[str, str]:
    """(issue_title, issue_body) — self-contained engineering brief."""
    detail = inc.detail if isinstance(inc.detail, dict) else {}
    rca = detail.get("agent_verdict") or {}
    hypothesis = rca.get("hypothesis") or detail.get("hypothesis") or "unknown — investigate"
    summary = rca.get("summary") or ""
    severity = inc.severity.value if inc.severity else "?"
    detail_text = json.dumps(detail, indent=2, default=str)[:2500]
    title = f"[eng-brain] {inc.kind}: {inc.title[:110]}"[:150]
    body = f"""<!-- eng-brain-fp:{inc.fingerprint} -->
## Engineering delegation — automated

The fleet's ops automation (ops-agent) exhausted its whitelisted remediation
for this incident, which means the fix is in code/config, not operations.
This issue is the delegation packet — a coding agent can execute it as-is.

### Incident

| field | value |
|---|---|
| source | `{inc.source}` |
| kind | `{inc.kind}` |
| target | `{inc.target}` |
| severity | `{severity}` |
| first seen | {inc.first_seen.isoformat() if inc.first_seen else '?'} |
| recurrences | {inc.recurrence_count} |
| ops-agent attempts | {inc.agent_attempts} |

**Hypothesis (ops-agent RCA):** {hypothesis}

{summary}

### Evidence detail

```json
{detail_text}
```

### What done looks like

1. Root cause identified from the evidence above (cite file/line or config key).
2. Fix landed on `master` via PR — read `AGENTS.md` first: test gate, commit
   cadence, compose topology notes all apply.
3. Regression coverage: a unit test or detector rule that would have caught
   this class of failure.
4. Incident auto-resolves in production (no recurrence within 2h of deploy).

### Pointers

- Incident model + lifecycle: `social-automation/backend/app/models/ops_incident.py`
- Ops-agent safety contract: `social-automation/backend/app/services/ops_agent.py`
- Runbooks: `social-automation/backend/app/services/ops_runbooks.py`
- Workforce roster/cadence truth: `scripts/workforce_audit.py`

*Filed by engineering-brain sweep — dedupe fingerprint `{inc.fingerprint}`.
When the incident resolves in production this issue is closed automatically.*
"""
    return title, body


# ---------------------------------------------------------------------------
# GitHub rail
# ---------------------------------------------------------------------------


async def _gh_request(method: str, path: str, **kwargs) -> httpx.Response | None:
    s = _settings()
    token = s.GITHUB_TOKEN
    if not token:
        logger.info("engineering-brain: GITHUB_TOKEN empty — github rail disabled")
        return None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with httpx.AsyncClient(timeout=15, headers=headers) as client:
            resp = await client.request(method, f"{GITHUB_API}{path}", **kwargs)
            if resp.status_code >= 400:
                logger.warning("github %s %s -> %s: %s", method, path, resp.status_code, resp.text[:200])
                return None
            return resp
    except Exception as exc:
        logger.warning("github rail error: %s", str(exc)[:160])
        return None


async def create_issue(title: str, body: str) -> dict | None:
    s = _settings()
    resp = await _gh_request(
        "POST",
        f"/repos/{s.ENG_BRAIN_GITHUB_REPO}/issues",
        json={"title": title, "body": body, "labels": ISSUE_LABELS},
    )
    if resp is None:
        return None
    data = resp.json()
    return {"number": data.get("number"), "url": data.get("html_url", "")}


async def close_issue(issue_number: int, comment: str) -> bool:
    s = _settings()
    ok = await _gh_request(
        "POST",
        f"/repos/{s.ENG_BRAIN_GITHUB_REPO}/issues/{issue_number}/comments",
        json={"body": comment},
    )
    if ok is None:
        return False
    resp = await _gh_request(
        "PATCH",
        f"/repos/{s.ENG_BRAIN_GITHUB_REPO}/issues/{issue_number}",
        json={"state": "closed"},
    )
    return resp is not None


async def ensure_labels() -> None:
    """Best-effort label creation — missing labels make issue creation 422."""
    s = _settings()
    for label, color, desc in (
        ("eng-brain", "1d76db", "Filed by the engineering-brain sweep — automation-exhausted incident"),
        ("agent-ready", "0e8a16", "Self-contained packet a coding agent can execute as-is"),
    ):
        # 422 = already exists — fine either way; errors are logged inside
        await _gh_request(
            "POST",
            f"/repos/{s.ENG_BRAIN_GITHUB_REPO}/labels",
            json={"name": label, "color": color, "description": desc},
        )


# ---------------------------------------------------------------------------
# Optional LLM polish — advisory-only, deterministic fallback
# ---------------------------------------------------------------------------


async def llm_polish(inc: OpsIncident, packet_body: str, db: AsyncSession) -> str:
    s = _settings()
    if not s.ENG_BRAIN_LLM_ENABLED:
        return packet_body
    try:
        from app.services.inference import call_inference

        prompt = (
            "You are the engineering-brain of a Docker Compose social-automation stack. "
            "Below is a delegation packet for a coding agent. Rewrite ONLY the section "
            "between '### Incident' and '### Evidence detail' into a sharper 3-6 sentence "
            "engineering brief: what is broken, the most likely subsystem, and the first "
            "file to inspect. Output the COMPLETE packet markdown with everything else "
            "byte-identical. No prose outside the packet.\n\n" + packet_body
        )
        result = await call_inference(
            prompt=prompt,
            provider_name="dmr",
            db=db,
            model_override=s.DMR_MID_MODEL,
            max_tokens=1500,
        )
        text = result.get("response") or result.get("text") or ""
        if isinstance(text, list):
            text = "\n".join(str(p) for p in text)
        text = str(text).strip()
        # accept only if it preserved the fingerprint marker and structure
        if f"eng-brain-fp:{inc.fingerprint}" in text and "### Evidence detail" in text and len(text) > 400:
            return text
    except Exception as exc:
        logger.info("engineering-brain llm polish skipped: %s", str(exc)[:120])
    return packet_body


# ---------------------------------------------------------------------------
# Sweep — reconcile resolved delegations, then delegate exhausted incidents
# ---------------------------------------------------------------------------


def mark_delegated(inc: OpsIncident, issue: dict) -> None:
    """Write the delegation lifecycle into the incident detail jsonb.

    SQLAlchemy tracks jsonb mutations only on reassignment, so copy-then-set.
    """
    detail = dict(inc.detail) if isinstance(inc.detail, dict) else {}
    detail["eng_delegation"] = {
        "at": datetime.now(UTC).isoformat(),
        "issue_number": issue.get("number"),
        "issue_url": issue.get("url", ""),
        "fingerprint": inc.fingerprint,
    }
    inc.detail = detail


async def reconcile_delegations(db: AsyncSession) -> dict:
    """Close the loop on incidents that resolved after delegation.

    The ops-agent auto-resolves quiet incidents; when one carries an
    eng_delegation, the GitHub issue must not rot open — close it with a
    resolution comment so the work queue stays truthful.
    """
    stats = {"reconciled": 0, "errors": 0}
    rows = (
        (await db.execute(select(OpsIncident).where(OpsIncident.status == IncidentStatus.RESOLVED)))
        .scalars()
        .all()
    )
    for inc in rows:
        deleg = already_delegated(inc)
        if not deleg or deleg.get("closed"):
            continue
        when = inc.resolved_at.isoformat() if inc.resolved_at else "recently"
        ok = await close_issue(
            int(deleg["issue_number"]),
            f"Incident auto-resolved in production at {when} "
            f"(no recurrence within the resolve window). Closing — if this "
            f"recurs, the engineering-brain re-delegates on a fresh issue.\n\n"
            f"<!-- eng-brain-fp:{inc.fingerprint} -->",
        )
        if ok:
            detail = dict(inc.detail)
            deleg["closed"] = True
            deleg["closed_at"] = datetime.now(UTC).isoformat()
            detail["eng_delegation"] = deleg
            inc.detail = detail
            stats["reconciled"] += 1
        else:
            stats["errors"] += 1
    return stats


async def sweep(db: AsyncSession) -> dict:
    """One brain pass: reconcile closed loops, then delegate what automation could not fix."""
    s = _settings()
    now = datetime.now(UTC)
    stats = {"delegated": 0, "reconciled": 0, "alerts": 0, "errors": 0, "skipped_no_token": 0}

    if not s.ENG_BRAIN_ENABLED:
        return {"status": "disabled", **stats}

    if not s.GITHUB_TOKEN:
        stats["skipped_no_token"] = 1
        logger.info("engineering-brain: no GITHUB_TOKEN — sweep is a no-op")
        return {"status": "no-token", **stats}

    # 1) reconcile first — a resolved incident frees its issue before we file more
    try:
        rec = await reconcile_delegations(db)
        stats["reconciled"] = rec["reconciled"]
        stats["errors"] += rec["errors"]
        if rec["reconciled"]:
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — reconcile failure must not block delegation
        logger.warning("engineering-brain reconcile failed: %s", str(exc)[:160])
        stats["errors"] += 1

    # 2) candidates — incidents the ops-agent could not fix
    candidates = await select_candidates(db, now)
    if not candidates:
        return {"status": "idle", **stats}

    await ensure_labels()

    delegated_lines = []
    for inc in candidates:
        try:
            title, body = build_packet(inc)
            body = await llm_polish(inc, body, db)
            issue = await create_issue(title, body)
            if not issue or not issue.get("number"):
                stats["errors"] += 1
                continue
            mark_delegated(inc, issue)
            stats["delegated"] += 1
            delegated_lines.append(
                f"- #{issue['number']} {inc.kind}/{inc.target or '-'}: {inc.title[:80]} — {issue.get('url', '')}"
            )

            # telegram rail — severity-routed, same lane ops-agent alerts use
            try:
                from app.services.slack_notifications import send_telegram_alert_tracked

                sev = "critical" if inc.severity == IncidentSeverity.CRITICAL else "ops"
                text = (
                    f"🧠 eng-brain delegated #{issue['number']}: {inc.title[:180]}\n"
                    f"kind={inc.kind} target={inc.target or '-'} attempts={inc.agent_attempts}\n"
                    f"{issue.get('url', '')}"
                )
                sent, _, _ = await send_telegram_alert_tracked(sev, text)
                if sent:
                    stats["alerts"] += 1
            except Exception as exc:  # noqa: BLE001 — alert failure must not undo the delegation
                logger.info("engineering-brain telegram alert failed: %s", str(exc)[:120])
        except Exception as exc:  # noqa: BLE001 — one incident must not kill the sweep
            logger.warning("engineering-brain delegation failed for %s: %s", inc.fingerprint, str(exc)[:160])
            stats["errors"] += 1

    await db.commit()

    # 3) journal — company_brain memory so future brains can cite delegations
    if delegated_lines:
        try:
            from app.models.user import Team
            from app.services.company_brain import remember

            team = (await db.execute(select(Team).limit(1))).scalars().first()
            if team is not None:
                day = now.date().isoformat()
                await remember(
                    team.id,
                    f"eng-brain-{day}",
                    f"Engineering brain delegations {day} — {len(delegated_lines)} new issues.\n" + "\n".join(delegated_lines),
                    {"kind": "engineering_brain", "day": day},
                )
                await db.commit()
        except Exception as exc:  # noqa: BLE001 — journaling must not break the sweep
            logger.info("engineering-brain journal failed: %s", str(exc)[:120])

    return {"status": "ok", **stats}
