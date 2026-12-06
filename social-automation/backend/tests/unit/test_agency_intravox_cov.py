"""Coverage for the IntraVox proposal-approval lane.

Exercises ``sync_proposal_intravox`` / ``refresh_approvals_index`` against a
scripted ``httpx.AsyncClient`` stand-in (no network), the token-gated
approve/reject API handlers with a scripted fake ``AsyncSession``, and the
small helpers around them (action token/url, ``_esc``/``_action_shell``,
``render_proposal`` partial paths, ``_autosend_block_reasons`` opt-outs).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import app.api.agency as API
import app.services.agency_pipeline as P
from app.models.agency import AgencyProposalStatus

TEAM = uuid.uuid4()
USER = SimpleNamespace(id=uuid.uuid4(), email="ops@example.com")


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeHTTP:
    """Stand-in for ``httpx.AsyncClient`` returning queued responses."""

    last: _FakeHTTP | None = None

    def __init__(self, *, posts=None, gets=None):
        self._posts = list(posts or [])
        self._gets = list(gets or [])
        self.posts: list[dict] = []
        self.puts: list[tuple[str, dict]] = []

    async def __aenter__(self):
        _FakeHTTP.last = self
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None):
        self.posts.append({"url": url, "json": json})
        return self._posts.pop(0) if self._posts else _Resp(404)

    async def get(self, url):
        return self._gets.pop(0) if self._gets else _Resp(404)

    async def put(self, url, json=None):
        self.puts.append((url, json))
        return _Resp(200)


def _http(monkeypatch, **kw):
    fake = _FakeHTTP(**kw)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_ignored: fake)
    return fake


def _nextcloud_settings(monkeypatch, *, enabled=True):
    ns = SimpleNamespace(
        NEXTCLOUD_BASE_URL="https://cloud.example.com" if enabled else "",
        NEXTCLOUD_USERNAME="svc" if enabled else "",
        NEXTCLOUD_APP_PASSWORD="pw" if enabled else "",
    )
    monkeypatch.setattr(P, "get_settings", lambda: ns)
    return ns


class _Scalars:
    def __init__(self, value):
        self._value = value

    def first(self):
        return self._value

    def all(self):
        return self._value


class _Result:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return _Scalars(self._value)

    def scalar_one_or_none(self):
        return self._value

    def first(self):
        return self._value


class _DB:
    """Queued ``execute`` values + a ``get`` map keyed by row id."""

    def __init__(self, *values, get_map=None):
        self._values = list(values)
        self._get_map = dict(get_map or {})
        self.added = []
        self.commits = 0

    async def execute(self, _q):
        return _Result(self._values.pop(0) if self._values else [])

    async def get(self, _model, key):
        return self._get_map.get(key)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1

    async def refresh(self, _obj):
        return None


def _proposal(**kw):
    base = dict(
        id=uuid.uuid4(),
        team_id=TEAM,
        status=AgencyProposalStatus.draft,
        meta_data={},
        lead_id=None,
        espo_lead_id="E1",
        recipient_email="client@example.com",
        recipient_name="Client Co",
        price_low_eur=800,
        price_high_eur=1200,
        subject="Your site audit + a fixed-scope plan",
        body_md="# scope\n- audit\n- fix",
        services=["cloud"],
        audit_id=None,
        sent_at=None,
        approved_at=None,
        updated_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------------------
# action token / url
# ---------------------------------------------------------------------------


def test_proposal_action_token_stable_and_hex():
    pid = uuid.uuid4()
    t1 = P.proposal_action_token(pid)
    t2 = P.proposal_action_token(pid)
    assert t1 == t2 and len(t1) == 32
    int(t1, 16)


def test_proposal_action_url_carries_id_and_token():
    pid = uuid.uuid4()
    url = P.proposal_action_url(pid)
    assert str(pid) in url and P.proposal_action_token(pid) in url
    assert url.startswith("https://social.cloudless.gr/api/v1/agency/proposals/")


# ---------------------------------------------------------------------------
# sync_proposal_intravox
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_intravox_sync_skips_without_nextcloud_creds(monkeypatch):
    _nextcloud_settings(monkeypatch, enabled=False)
    for var in ("NEXTCLOUD_DAV_URL", "NEXTCLOUD_USERNAME", "NEXTCLOUD_APP_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    _FakeHTTP.last = None
    _http(monkeypatch)  # stand-in installed — must never be reached
    await P.sync_proposal_intravox(_proposal())
    assert _FakeHTTP.last is None


@pytest.mark.asyncio
async def test_intravox_sync_creates_page_and_stamps_uid(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "uid-1", "layout": {"rows": []}}
    fake = _http(
        monkeypatch,
        posts=[_Resp(201, {"uniqueId": "uid-1"})],
        gets=[_Resp(200, page)],
    )
    proposal = _proposal()
    await P.sync_proposal_intravox(proposal, note="hello")
    assert fake.posts and fake.posts[0]["json"]["parentPath"] == "en/approvals"
    assert len(fake.puts) == 1
    widgets = fake.puts[0][1]["layout"]["rows"][0]["widgets"]
    content = widgets[0]["content"]
    assert "Proposal — Client Co" in content and "€800–€1200" in content
    assert "**Latest:** hello" in content
    assert "Review & decide" in content and P.proposal_action_token(proposal.id) in content
    assert proposal.meta_data["intravox_page_uid"] == "uid-1"


@pytest.mark.asyncio
async def test_intravox_sync_falls_back_to_en_parent(monkeypatch):
    _nextcloud_settings(monkeypatch)
    fake = _http(
        monkeypatch,
        posts=[_Resp(500), _Resp(200, {"uniqueId": "uid-2"})],
        gets=[_Resp(200, {"uniqueId": "uid-2", "layout": {"rows": [{"widgets": [{"type": "text", "content": "old"}]}]}})],
    )
    proposal = _proposal(status="approved")
    await P.sync_proposal_intravox(proposal)
    assert [p["json"]["parentPath"] for p in fake.posts] == ["en/approvals", "en"]
    content = fake.puts[0][1]["layout"]["rows"][0]["widgets"][0]["content"]
    assert content.startswith(P.BRAND_MD_HEADER)
    assert "## Proposal" in content


@pytest.mark.asyncio
async def test_intravox_sync_returns_when_no_uid(monkeypatch):
    _nextcloud_settings(monkeypatch)
    fake = _http(monkeypatch, posts=[_Resp(409), _Resp(409)])
    await P.sync_proposal_intravox(_proposal())
    assert not fake.puts


@pytest.mark.asyncio
async def test_intravox_sync_recovers_uid_by_title(monkeypatch):
    _nextcloud_settings(monkeypatch)
    proposal = _proposal()
    page = {"uniqueId": "old-1", "layout": {"rows": [{"widgets": [{"type": "text", "content": "x"}]}]}}
    fake = _http(
        monkeypatch,
        posts=[_Resp(409), _Resp(409)],  # both parents reject — page exists already
        gets=[
            _Resp(200, [{"uniqueId": "old-1", "title": f"Proposal: Client Co — €800–€1200 · {str(proposal.id)[:8]}"}]),
            _Resp(200, page),
        ],
    )
    await P.sync_proposal_intravox(proposal)
    assert fake.puts and fake.puts[0][0].endswith("/pages/old-1")
    assert proposal.meta_data["intravox_page_uid"] == "old-1"


@pytest.mark.asyncio
async def test_intravox_sync_uses_stored_uid_and_decided_state(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "uid-9", "layout": {"rows": [{"widgets": [{"type": "other"}]}]}}
    fake = _http(monkeypatch, gets=[_Resp(200, page)])
    proposal = _proposal(status=AgencyProposalStatus.sent, meta_data={"intravox_page_uid": "uid-9"})
    await P.sync_proposal_intravox(proposal)
    assert not fake.posts  # uid stored — no create call
    widgets = fake.puts[0][1]["layout"]["rows"][0]["widgets"]
    assert widgets[-1]["type"] == "text"
    assert "Decision recorded" in widgets[-1]["content"]
    assert "custom scope" not in widgets[-1]["content"]


@pytest.mark.asyncio
async def test_intravox_sync_updates_nonfirst_text_widget(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "u", "layout": {"rows": [{"widgets": [{"type": "other"}, {"type": "text", "content": "old"}]}]}}
    fake = _http(monkeypatch, gets=[_Resp(200, page)])
    proposal = _proposal(meta_data={"intravox_page_uid": "u"})
    await P.sync_proposal_intravox(proposal)
    widgets = fake.puts[0][1]["layout"]["rows"][0]["widgets"]
    assert len(widgets) == 2 and widgets[1]["content"].startswith(P.BRAND_MD_HEADER)


@pytest.mark.asyncio
async def test_intravox_sync_no_prices_shows_custom_scope(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "u", "layout": {"rows": [{"widgets": [{"type": "text", "content": "x"}]}]}}
    fake = _http(monkeypatch, gets=[_Resp(200, page)])
    proposal = _proposal(price_low_eur=None, price_high_eur=None, recipient_name=None, meta_data={"intravox_page_uid": "u"})
    await P.sync_proposal_intravox(proposal)
    assert "custom scope" in fake.puts[0][1]["layout"]["rows"][0]["widgets"][0]["content"]


@pytest.mark.asyncio
async def test_intravox_sync_swallows_http_errors(monkeypatch):
    _nextcloud_settings(monkeypatch)

    class _Boom:
        async def __aenter__(self):
            raise ConnectionError("nc down")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Boom())
    await P.sync_proposal_intravox(_proposal())  # must not raise


# ---------------------------------------------------------------------------
# refresh_approvals_index
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approvals_index_skips_without_creds(monkeypatch):
    _nextcloud_settings(monkeypatch, enabled=False)
    for var in ("NEXTCLOUD_DAV_URL", "NEXTCLOUD_USERNAME", "NEXTCLOUD_APP_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    _FakeHTTP.last = None
    _http(monkeypatch)
    await P.refresh_approvals_index(_DB())
    assert _FakeHTTP.last is None


@pytest.mark.asyncio
async def test_approvals_index_updates_existing_page(monkeypatch):
    _nextcloud_settings(monkeypatch)
    index_page = {"uniqueId": "idx-1", "layout": {"rows": [{"widgets": [{"type": "text", "content": "old"}]}]}}
    fake = _http(
        monkeypatch,
        gets=[_Resp(200, {"uniqueId": "idx-1"}), _Resp(200, index_page)],
    )
    open_prop = _proposal(status="approved")
    await P.refresh_approvals_index(_DB([open_prop]))
    content = fake.puts[0][1]["layout"]["rows"][0]["widgets"][0]["content"]
    assert "Proposal approvals" in content
    assert "Client Co" in content and "€800–€1200" in content
    assert "review & decide" in content


@pytest.mark.asyncio
async def test_approvals_index_creates_page_when_missing(monkeypatch):
    _nextcloud_settings(monkeypatch)
    fake = _http(
        monkeypatch,
        gets=[_Resp(404), _Resp(200, []), _Resp(200, {"uniqueId": "idx-2", "layout": {"rows": []}})],
        posts=[_Resp(201, {"uniqueId": "idx-2"})],
    )
    await P.refresh_approvals_index(_DB([]))
    assert fake.posts[0]["json"]["id"] == "approvals-index"
    content = fake.puts[0][1]["layout"]["rows"][0]["widgets"][0]["content"]
    assert "No proposals waiting" in content
    assert "more open" not in content  # empty queue must not print negative overflow


@pytest.mark.asyncio
async def test_approvals_index_returns_when_no_uid(monkeypatch):
    _nextcloud_settings(monkeypatch)
    fake = _http(monkeypatch, gets=[_Resp(404), _Resp(404)], posts=[_Resp(500)])
    await P.refresh_approvals_index(_DB([]))
    assert not fake.puts


@pytest.mark.asyncio
async def test_approvals_index_recovers_uid_by_title(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "idx-9", "layout": {"rows": [{"widgets": [{"type": "text", "content": "old"}]}]}}
    fake = _http(
        monkeypatch,
        gets=[
            _Resp(404),  # slug lookup misses — reads resolve uniqueId only
            _Resp(200, [{"uniqueId": "idx-9", "title": "Proposal Approvals"}]),
            _Resp(200, page),
        ],
    )
    await P.refresh_approvals_index(_DB([]))
    assert not fake.posts  # no duplicate create — uid recovered from the list
    assert fake.puts and fake.puts[0][0].endswith("/pages/idx-9")


@pytest.mark.asyncio
async def test_approvals_index_flags_overflow(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "i", "layout": {"rows": [{"widgets": [{"type": "text", "content": "x"}]}]}}
    fake = _http(monkeypatch, gets=[_Resp(200, {"uniqueId": "i"}), _Resp(200, page)])
    props = [_proposal() for _ in range(26)]
    await P.refresh_approvals_index(_DB(props))
    content = fake.puts[0][1]["layout"]["rows"][0]["widgets"][0]["content"]
    assert "more open" in content and "newest 25" in content


@pytest.mark.asyncio
async def test_approvals_index_renders_recent_decisions(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "i", "layout": {"rows": [{"widgets": [{"type": "text", "content": "x"}]}]}}
    fake = _http(monkeypatch, gets=[_Resp(200, {"uniqueId": "i"}), _Resp(200, page)])
    from datetime import datetime

    open_prop = _proposal()
    sent = _proposal(status=AgencyProposalStatus.sent, sent_at=datetime(2026, 12, 6, 14, 47))
    rejected = _proposal(status=AgencyProposalStatus.rejected, recipient_name="Spam Co", updated_at=datetime(2026, 12, 6, 16, 22))
    stale = _proposal(status=AgencyProposalStatus.rejected, recipient_name=None, recipient_email=None, price_low_eur=None, price_high_eur=None)
    await P.refresh_approvals_index(_DB([open_prop, sent], [sent, rejected, stale]))
    content = fake.puts[0][1]["layout"]["rows"][0]["widgets"][0]["content"]
    assert "## Recent decisions" in content
    assert "**Client Co** — €800–€1200 · **SENT** 2026-12-06 14:47 UTC" in content
    assert "**Spam Co** — €800–€1200 · **REJECTED** 2026-12-06 16:22 UTC" in content
    assert "**lead** — custom scope · **REJECTED** —" in content


@pytest.mark.asyncio
async def test_approvals_index_lists_non_open_without_link(monkeypatch):
    _nextcloud_settings(monkeypatch)
    page = {"uniqueId": "i", "layout": {"rows": [{"widgets": []}]}}
    fake = _http(monkeypatch, gets=[_Resp(200, {"uniqueId": "i"}), _Resp(200, page)])
    row = _proposal(status=AgencyProposalStatus.draft, price_low_eur=None, price_high_eur=None, recipient_name=None)
    await P.refresh_approvals_index(_DB([row]))
    widgets = fake.puts[0][1]["layout"]["rows"][0]["widgets"]
    assert widgets and "custom scope" in widgets[0]["content"]


@pytest.mark.asyncio
async def test_approvals_index_swallows_errors(monkeypatch):
    _nextcloud_settings(monkeypatch)

    async def _boom(_q):
        raise RuntimeError("db gone")

    db = SimpleNamespace(execute=_boom)
    await P.refresh_approvals_index(db)  # advisory — must not raise


# ---------------------------------------------------------------------------
# token-gated API handlers
# ---------------------------------------------------------------------------


def test_esc_escapes_html():
    assert API._esc('<b>"x"</b>') == "&lt;b&gt;&quot;x&quot;&lt;/b&gt;"
    assert API._esc("") == ""


def test_action_shell_escapes_title():
    out = API._action_shell("<script>", "<p>ok</p>")
    assert "&lt;script&gt;" in out and "<p>ok</p>" in out and "<!doctype html>" in out
    assert "cloudless.gr" in out and "Clear skies" in out and "media/view?path=" in out


def test_verify_action_token_rejects_bad():
    with pytest.raises(HTTPException) as ei:
        API._verify_action_token(uuid.uuid4(), "wrong")
    assert ei.value.status_code == 403


def test_verify_action_token_accepts_valid():
    pid = uuid.uuid4()
    API._verify_action_token(pid, P.proposal_action_token(pid))


@pytest.mark.asyncio
async def test_action_page_404_for_unknown():
    pid = uuid.uuid4()
    with pytest.raises(HTTPException) as ei:
        await API.proposal_action_page(pid, token=P.proposal_action_token(pid), db=_DB())
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_action_page_shows_decided_for_closed():
    prop = _proposal(status=AgencyProposalStatus.sent)
    res = await API.proposal_action_page(prop.id, token=P.proposal_action_token(prop.id), db=_DB(get_map={prop.id: prop}))
    assert res.status_code == 200 and "already" in res.body.decode()


@pytest.mark.asyncio
async def test_action_page_renders_confirm_for_draft():
    prop = _proposal(body_md="x" * 3000)
    res = await API.proposal_action_page(prop.id, token=P.proposal_action_token(prop.id), db=_DB(get_map={prop.id: prop}))
    html = res.body.decode()
    assert "Approve &amp; send" in html and "Reject" in html
    assert "€800–€1200" in html and "…" in html


def test_action_link_alive_expiry():
    fresh = _proposal(created_at=datetime.now(UTC))
    assert P.proposal_action_link_alive(fresh)
    stale = _proposal(created_at=datetime.now(UTC) - timedelta(days=P.ACTION_LINK_TTL_DAYS + 1))
    assert not P.proposal_action_link_alive(stale)
    naive_stale = _proposal(created_at=datetime.now() - timedelta(days=P.ACTION_LINK_TTL_DAYS + 1))
    assert not P.proposal_action_link_alive(naive_stale)
    assert P.proposal_action_link_alive(_proposal())  # no created_at → alive


@pytest.mark.asyncio
async def test_action_page_shows_expired_for_stale_link():
    prop = _proposal(created_at=datetime.now(UTC) - timedelta(days=P.ACTION_LINK_TTL_DAYS + 1))
    res = await API.proposal_action_page(prop.id, token=P.proposal_action_token(prop.id), db=_DB(get_map={prop.id: prop}))
    assert "Link expired" in res.body.decode()


@pytest.mark.asyncio
async def test_action_decide_expired_link_410():
    prop = _proposal(created_at=datetime.now(UTC) - timedelta(days=P.ACTION_LINK_TTL_DAYS + 1))
    with pytest.raises(HTTPException) as ei:
        await API.proposal_action_decide(prop.id, decision="approve", token=P.proposal_action_token(prop.id), db=_DB(prop))
    assert ei.value.status_code == 410


@pytest.mark.asyncio
async def test_action_decide_rejects_bad_decision():
    prop = _proposal()
    with pytest.raises(HTTPException) as ei:
        await API.proposal_action_decide(prop.id, decision="maybe", token=P.proposal_action_token(prop.id), db=_DB(prop))
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_action_decide_404_for_unknown():
    pid = uuid.uuid4()
    with pytest.raises(HTTPException) as ei:
        await API.proposal_action_decide(pid, decision="approve", token=P.proposal_action_token(pid), db=_DB(None))
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_action_decide_approve_sends(monkeypatch):
    seen = {}

    async def _send(db, proposal, approver):
        seen["approver"] = approver
        return {"ok": True}

    monkeypatch.setattr(API, "send_proposal", _send)
    prop = _proposal()
    res = await API.proposal_action_decide(prop.id, decision="approve", token=P.proposal_action_token(prop.id), db=_DB(prop))
    assert "Sent" in res.body.decode() and seen["approver"] == "intravox-link"


@pytest.mark.asyncio
async def test_action_decide_approve_send_failure(monkeypatch):
    async def _send(db, proposal, approver):
        return {"ok": False, "error": "smtp down"}

    monkeypatch.setattr(API, "send_proposal", _send)
    prop = _proposal()
    res = await API.proposal_action_decide(prop.id, decision="approve", token=P.proposal_action_token(prop.id), db=_DB(prop))
    assert "Could not send" in res.body.decode() and "smtp down" in res.body.decode()


@pytest.mark.asyncio
async def test_action_decide_reject_marks_and_syncs(monkeypatch):
    calls = []

    async def _sync(proposal, audit=None, note=None):
        calls.append(("sync", note))

    async def _refresh(db):
        calls.append(("refresh", None))

    monkeypatch.setattr(API, "sync_proposal_intravox", _sync)
    monkeypatch.setattr(API, "refresh_approvals_index", _refresh)
    prop = _proposal()
    db = _DB(prop)
    res = await API.proposal_action_decide(prop.id, decision="reject", token=P.proposal_action_token(prop.id), db=db)
    assert prop.status == AgencyProposalStatus.rejected
    assert prop.meta_data["rejected_by"] == "intravox-link"
    assert db.commits == 1 and calls == [("sync", "Rejected via approval link"), ("refresh", None)]
    assert "Rejected" in res.body.decode()


@pytest.mark.asyncio
async def test_action_decide_reject_non_draft_conflict():
    prop = _proposal(status=AgencyProposalStatus.sent)
    res = await API.proposal_action_decide(prop.id, decision="reject", token=P.proposal_action_token(prop.id), db=_DB(prop))
    assert "Cannot reject" in res.body.decode()


@pytest.mark.asyncio
async def test_action_decide_reject_survives_advisory_failures(monkeypatch):
    async def _boom(*a, **kw):
        raise RuntimeError("nc down")

    monkeypatch.setattr(API, "sync_proposal_intravox", _boom)
    monkeypatch.setattr(API, "refresh_approvals_index", _boom)
    prop = _proposal()
    db = _DB(prop)
    res = await API.proposal_action_decide(prop.id, decision="reject", token=P.proposal_action_token(prop.id), db=db)
    assert prop.status == AgencyProposalStatus.rejected and "Rejected" in res.body.decode()


@pytest.mark.asyncio
async def test_reject_proposal_survives_advisory_failures(monkeypatch):
    async def _boom(*a, **kw):
        raise RuntimeError("nc down")

    monkeypatch.setattr(API, "sync_proposal_intravox", _boom)
    monkeypatch.setattr(API, "refresh_approvals_index", _boom)
    prop = _proposal()
    out = await API.reject_proposal(prop.id, current_user=USER, db=_DB(TEAM, prop))
    assert out.status == AgencyProposalStatus.rejected


# ---------------------------------------------------------------------------
# small pipeline helpers
# ---------------------------------------------------------------------------


def test_render_proposal_unknown_service_slug_and_partial():
    audit = SimpleNamespace(url="https://example.com", score=70, action_plan="- fix", recommended_services=[])
    subject, body = P.render_proposal(audit=audit, recipient_name=None, services=["not-a-service", "cloud"])
    assert "not-a-service" not in body
    assert "Estimated total" in body  # partial scope -> elif price_low branch
    assert subject


def test_autosend_block_reasons_lead_opted_out():
    import app.models.agency as M

    prop = _proposal(recipient_email="real@client.com", services=["cloud"])
    audit = SimpleNamespace(status=M.AgencyAuditStatus.completed)
    lead = SimpleNamespace(meta_data={"nurture_opted_out": True})
    reasons = P._autosend_block_reasons(prop, audit, lead)
    assert "lead-opted-out" in reasons


# ---------------------------------------------------------------------------
# advisory-failure tails inside the sweeps/send path (service layer)
# ---------------------------------------------------------------------------


class _CM:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


def _factory(db):
    return lambda: _CM(db)


async def _boom(*_a, **_k):
    raise RuntimeError("advisory boom")


@pytest.mark.asyncio
async def test_proposal_sweep_survives_approvals_refresh_failure(monkeypatch):
    import app.models.agency as M

    monkeypatch.setattr(
        P,
        "get_settings",
        lambda: SimpleNamespace(AGENCY_ENABLED=True, AGENCY_PROPOSAL_AUTOSEND=False),
    )
    monkeypatch.setattr(P, "refresh_approvals_index", _boom)
    audit = SimpleNamespace(
        id=uuid.uuid4(),
        team_id=TEAM,
        url="https://acme.example",
        status=M.AgencyAuditStatus.completed,
        score=70,
        findings=[],
        tech=[],
        recommended_services=["cloud"],
        action_plan="p",
        error=None,
        lead_id=None,
        espo_lead_id=None,
        meta_data={"lead_email": "c@acme.example", "lead_name": "Acme"},
        created_at=None,
        completed_at=None,
    )
    db = _DB([audit], None)
    r = await P.proposal_sweep(session_factory=_factory(db))
    assert r["drafted"] == 1


@pytest.mark.asyncio
async def test_send_proposal_survives_approvals_refresh_failure(monkeypatch):
    async def _mail(**_kw):
        return None

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr("app.services.email_digest.send_email", _mail)
    monkeypatch.setattr(P, "sync_proposal_intravox", _noop)
    monkeypatch.setattr(P, "refresh_approvals_index", _boom)
    monkeypatch.setattr(
        P,
        "get_settings",
        lambda: SimpleNamespace(AGENCY_CHECKOUT_URL="", CLOUDLESS_LEADS_WEBHOOK_SECRET=""),
    )
    proposal = _proposal(
        status=AgencyProposalStatus.draft,
        audit_id=None,
        espo_lead_id=None,
        approved_at=None,
        sent_at=None,
    )
    out = await P.send_proposal(_DB(), proposal, approver="admin")
    assert out["ok"] is True
    assert proposal.status == AgencyProposalStatus.sent
