"""IntraVox "Proposal Approvals" index — DB-driven renderer + sync.

Re-renders the Nextcloud IntraVox approvals page from ``agency_proposals``:

- **Open** — status ``draft`` rows (newest ``OPEN_LIMIT``). Decisions happen
  through the Slack approve/reject buttons or the ``/api/v1/agency`` admin
  endpoints — the page is the live status surface, not the decide lane.
- **Recent decisions** — last ``DECIDED_LIMIT`` sent/approved/rejected rows
  with their decided-at timestamps (sent_at → approved_at → updated_at).

Runs on the hourly ``approvals-index-sync`` beat and fires again
(``.delay()``) inside ``send_proposal`` / the reject endpoint so a decision
refreshes the page within seconds. Idempotent — a full re-render each run.
"""

import logging
from typing import Any

import httpx
from sqlalchemy import desc, select

from app.core.config import get_settings
from app.models import AgencyProposal, AgencyProposalStatus

logger = logging.getLogger(__name__)

APPROVALS_PAGE_UID = "page-9e9d5c12-2756-4d76-b72b-97012fca971d"
OPEN_LIMIT = 25
DECIDED_LIMIT = 15

_HEADER = """![Cloudless](https://social.cloudless.gr/api/v1/media/view?path=2026/09/22/4233b19d19c54852.png)

**cloudless.gr** · Clear skies. Zero friction.

---

## Proposal approvals
"""

_FOOTER = """
_Decisions happen via the Slack approve/reject buttons or the agency
admin endpoints — this page is the live record. Decided proposals keep
their own page (`Proposal: `). Approve sends the email; Reject archives
the draft._"""


def _money(p: AgencyProposal) -> str:
    if p.price_low_eur and p.price_high_eur:
        return f"€{p.price_low_eur}–€{p.price_high_eur}"
    return "custom scope"


def _who(p: AgencyProposal) -> str:
    return p.recipient_name or p.recipient_email or "lead"


def _decided_at(p: AgencyProposal) -> str:
    ts = p.sent_at or p.approved_at or p.updated_at
    return ts.strftime("%Y-%m-%d %H:%M:%S UTC") if ts else "—"


def render_index(proposals: list[AgencyProposal]) -> str:
    open_rows = [p for p in proposals if p.status == AgencyProposalStatus.draft][:OPEN_LIMIT]
    decided = [p for p in proposals if p.status != AgencyProposalStatus.draft][:DECIDED_LIMIT]

    lines = [_HEADER, ""]
    for p in open_rows:
        lines.append(f"- **{_who(p)}** — {_money(p)} · draft · {p.subject or ''}")
    if not open_rows:
        lines.append("- _No open drafts — everything decided._")

    lines += ["", "## Recent decisions", ""]
    badge = {
        AgencyProposalStatus.sent: "SENT",
        AgencyProposalStatus.approved: "APPROVED",
        AgencyProposalStatus.rejected: "REJECTED",
    }
    for p in decided:
        lines.append(f"- **{_who(p)}** — {_money(p)} · **{badge.get(p.status, p.status.value.upper())}** {_decided_at(p)}")
    if not decided:
        lines.append("- _No decisions yet._")

    lines.append(_FOOTER)
    return "\n".join(lines)


class IntraVoxClient:
    """Minimal IntraVox page API client (basic auth, JSON bodies)."""

    def __init__(self) -> None:
        s = get_settings()
        self.base = (s.NEXTCLOUD_BASE_URL or "https://cloud.cloudless.gr").rstrip("/")
        self._auth = (s.NEXTCLOUD_USERNAME, s.NEXTCLOUD_APP_PASSWORD)

    def _api(self, path: str) -> str:
        return f"{self.base}/apps/intravox/api{path}"

    async def get_page(self, uid: str) -> dict[str, Any] | None:
        async with httpx.AsyncClient(auth=self._auth, timeout=30) as c:
            r = await c.get(self._api(f"/pages/{uid}"), headers={"OCS-APIRequest": "true"})
        if r.status_code != 200:
            logger.warning("intravox GET %s → %s", uid, r.status_code)
            return None
        return r.json()

    async def put_page(self, uid: str, page: dict[str, Any]) -> bool:
        async with httpx.AsyncClient(auth=self._auth, timeout=30) as c:
            r = await c.put(
                self._api(f"/pages/{uid}"),
                json=page,
                headers={"OCS-APIRequest": "true"},
            )
        if r.status_code != 200:
            logger.warning("intravox PUT %s → %s", uid, r.status_code)
            return False
        return True


def _factory(session_factory):
    if session_factory is not None:
        return session_factory
    from app.worker._async import get_session_factory

    return get_session_factory()


async def sync_approvals_index(*, session_factory=None) -> dict[str, Any]:
    """Re-render the approvals index from live proposal state."""
    s = get_settings()
    if not (s.NEXTCLOUD_USERNAME and s.NEXTCLOUD_APP_PASSWORD):
        return {"ok": False, "error": "nextcloud creds not configured"}

    factory = _factory(session_factory)
    async with factory() as db:
        rows = (
            (await db.execute(select(AgencyProposal).order_by(desc(AgencyProposal.updated_at)).limit(OPEN_LIMIT + DECIDED_LIMIT)))
            .scalars()
            .all()
        )
    client = IntraVoxClient()
    page = await client.get_page(APPROVALS_PAGE_UID)
    if page is None:
        return {"ok": False, "error": "approvals page fetch failed"}

    widget = page["layout"]["rows"][0]["widgets"][0]
    content = render_index(list(rows))
    if widget.get("content") == content:
        return {"ok": True, "changed": False}
    widget["content"] = content
    ok = await client.put_page(APPROVALS_PAGE_UID, page)
    return {
        "ok": ok,
        "changed": ok,
        "open": sum(1 for p in rows if p.status == AgencyProposalStatus.draft),
        "decided": sum(1 for p in rows if p.status != AgencyProposalStatus.draft),
    }


def queue_index_sync() -> None:
    """Fire-and-forget re-render after a proposal decision."""
    try:
        from app.worker.tasks.agency import run_approvals_index_sync

        run_approvals_index_sync.delay()
    except Exception as exc:  # noqa: BLE001
        logger.warning("approvals-index queue failed: %s", exc)
