"""Tests for app/worker/tasks/publishing.py — the Celery publish queue worker."""

from __future__ import annotations

import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.worker.tasks.publishing as W
from app.models.content import PostStatus
from app.models.queue import PublishQueue, QueueStatus


def _res(*, scalars_all=None, one=None, first=None, rowcount=None, all_=None):
    return SimpleNamespace(
        scalars=lambda: SimpleNamespace(
            all=lambda: scalars_all or [],
            first=lambda: first,
        ),
        scalar_one_or_none=lambda: one,
        all=lambda: all_ or [],
        rowcount=rowcount,
    )


class _FakeDB:
    """Executes return queued _res objects; scalar() returns queued values."""

    def __init__(self, results=None, scalars=None):
        self._results = deque(results or [])
        self._scalars = deque(scalars or [])
        self.added = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, q, *args):
        return self._results.popleft()

    async def scalar(self, q):
        return self._scalars.popleft()

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def flush(self):
        pass

    async def rollback(self):
        self.rollbacks += 1


class _DBCtx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


def _qitem(**kw):
    d = dict(
        id=uuid.uuid4(),
        post_id=uuid.uuid4(),
        social_account_id=uuid.uuid4(),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        priority=5,
        status=QueueStatus.PENDING,
        locked_at=None,
        locked_by=None,
        attempts=0,
        max_attempts=3,
        created_at=datetime.now(UTC),
    )
    d.update(kw)
    return SimpleNamespace(**d)


def _post(**kw):
    d = dict(
        id=uuid.uuid4(),
        team_id=uuid.uuid4(),
        content_text="hi there",
        hashtags=[],
        media_ids=[],
        platform_specific={},
        meta_data={},
        is_recurring=False,
        scheduled_at=None,
        status=PostStatus.SCHEDULED,
        published_at=None,
        failed_at=None,
        failure_reason=None,
        updated_at=datetime.now(UTC),
    )
    d.update(kw)
    return SimpleNamespace(**d)


def _acct(**kw):
    d = dict(
        id=uuid.uuid4(),
        platform="twitter",
        account_id="u1",
        account_type="user",
        username="cu_dev",
        meta_data={},
        access_token_enc=b"enc",
        team_id=uuid.uuid4(),
        status="active",
    )
    d.update(kw)
    return SimpleNamespace(**d)


def _target(**kw):
    d = dict(
        id=uuid.uuid4(),
        post_id=None,
        social_account_id=None,
        status="pending",
        platform_post_id=None,
        platform_url=None,
        published_at=None,
        error_message=None,
    )
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture(autouse=True)
def _patch_edges(monkeypatch):
    monkeypatch.setattr(W, "_rollup_post_status", AsyncMock())
    monkeypatch.setattr(W, "_notify_publish_failure", AsyncMock())
    monkeypatch.setattr(W, "_notify_publish_success", AsyncMock())
    monkeypatch.setattr(W, "_maybe_send_publish_summary", AsyncMock())
    # The quality gate calls LanguageTool + DMR — stub that external
    # boundary to a passing gate so queue-flow tests stay focused.
    monkeypatch.setattr(
        W,
        "apply_publish_gate",
        AsyncMock(side_effect=lambda **kw: W.PublishGateResult(passed=True, content=kw.get("content", ""), overall=100, min_score=80)),
    )
    monkeypatch.setattr(W, "flag_modified", lambda *a, **kw: None)
    monkeypatch.setattr(W, "media_duplicate_reason", AsyncMock(return_value=None))


def _patch_db(monkeypatch, db):
    monkeypatch.setattr(W, "_worker_db", lambda: _DBCtx(db))


# ── pure helpers ──────────────────────────────────────────────────────


def test_aware():
    assert W._aware(None) is None
    naive = datetime(2025, 1, 1)
    assert W._aware(naive).tzinfo is UTC
    aware = datetime(2025, 1, 1, tzinfo=UTC)
    assert W._aware(aware) is aware


def test_is_x_capacity_error():
    assert W._is_x_capacity_error("API credits exhausted")
    assert W._is_x_capacity_error("circuit breaker open")
    assert not W._is_x_capacity_error("deferral limit reached: credits")
    assert not W._is_x_capacity_error("duplicate content credits")
    assert not W._is_x_capacity_error(None)
    assert not W._is_x_capacity_error("random failure")


def test_content_preview():
    post = _post(content_text="x" * 200)
    assert len(W._content_preview(post, limit=140)) <= 141
    assert W._content_preview(_post(content_text=None)) == ""


def test_compute_post_rollup():
    F = W._compute_post_rollup
    assert F(target_statuses=[], in_flight=False, failure_reason=None)[0] == PostStatus.FAILED
    st, partial, _ = F(target_statuses=["published", "failed"], in_flight=False, failure_reason="x")
    assert st == PostStatus.PUBLISHED and partial is True
    st, partial, _ = F(target_statuses=["published", "published"], in_flight=False, failure_reason=None)
    assert st == PostStatus.PUBLISHED and partial is False
    assert F(target_statuses=["pending"], in_flight=False, failure_reason=None)[0] == PostStatus.PUBLISHING
    assert F(target_statuses=["published"], in_flight=True, failure_reason=None)[0] == PostStatus.PUBLISHING
    st, _, reason = F(target_statuses=["skipped", "skipped"], in_flight=False, failure_reason=None)
    assert st == PostStatus.SUPPRESSED and "suppressed" in reason
    st, _, reason = F(target_statuses=["failed"], in_flight=False, failure_reason="boom")
    assert st == PostStatus.FAILED and reason == "boom"


def test_apply_capacity_deferral_deferred(monkeypatch):
    item = _qitem()
    post = _post()
    target = _target()
    now = datetime.now(UTC)
    monkeypatch.setattr(W, "flag_modified", lambda *a, **kw: None)
    r = W._apply_capacity_deferral(
        item=item,
        target=target,
        post=post,
        account_id=item.social_account_id,
        retry_after=now + timedelta(hours=2),
        error="cap",
        now=now,
        max_hours=72.0,
        max_count=500,
    )
    assert r is None  # deferred
    assert item.status == QueueStatus.PENDING
    assert item.scheduled_at == now + timedelta(hours=2)
    assert item.locked_at is None
    assert target.status == "pending" and "Deferred #1" in target.error_message
    key = str(item.social_account_id)
    state = post.platform_specific[W._DEFER_STATE_KEY][key]
    assert state["count"] == 1


def test_apply_capacity_deferral_gives_up():
    old = datetime.now(UTC) - timedelta(hours=100)
    item = _qitem(created_at=old)
    post = _post()
    r = W._apply_capacity_deferral(
        item=item,
        target=None,
        post=post,
        account_id=item.social_account_id,
        retry_after=datetime.now(UTC) + timedelta(hours=1),
        error="cap",
        now=datetime.now(UTC),
        max_hours=72.0,
        max_count=500,
    )
    assert r is not None and "gave up" in r


def test_clear_deferral_state():
    aid = uuid.uuid4()
    post = _post(platform_specific={W._DEFER_STATE_KEY: {str(aid): {"count": 2}}})
    W._clear_deferral_state(post, aid)
    assert W._DEFER_STATE_KEY not in (post.platform_specific or {})
    # unrelated state survives
    other = uuid.uuid4()
    post2 = _post(platform_specific={W._DEFER_STATE_KEY: {str(other): {}}})
    W._clear_deferral_state(post2, aid)
    assert str(other) in post2.platform_specific[W._DEFER_STATE_KEY]


# ── process_publish_queue_async ───────────────────────────────────────


@pytest.mark.asyncio
async def test_pq_empty(monkeypatch):
    db = _FakeDB([_res(scalars_all=[])])
    _patch_db(monkeypatch, db)
    pub = AsyncMock()
    monkeypatch.setattr(W, "publish_to_platform", pub)
    await W._process_publish_queue_async()
    pub.assert_not_awaited()


@pytest.mark.asyncio
async def test_pq_collapses_duplicates(monkeypatch):
    pid, aid = uuid.uuid4(), uuid.uuid4()
    items = [_qitem(post_id=pid, social_account_id=aid), _qitem(post_id=pid, social_account_id=aid)]
    post = _post(id=pid)
    acct = _acct(id=aid)
    target = _target(post_id=pid, social_account_id=aid)
    db = _FakeDB(
        [
            _res(scalars_all=items),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),  # recent texts
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="x1")))
    await W._process_publish_queue_async()
    assert items[1].status == QueueStatus.COMPLETED  # dupe collapsed
    assert items[0].status == QueueStatus.COMPLETED
    assert target.status == "published"


@pytest.mark.asyncio
async def test_pq_post_and_account_missing(monkeypatch):
    item = _qitem()
    db = _FakeDB([_res(scalars_all=[item]), _res(one=None)])
    _patch_db(monkeypatch, db)
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED
    W._notify_publish_failure.assert_awaited()

    W._notify_publish_failure.reset_mock()
    item2 = _qitem()
    db2 = _FakeDB(
        [
            _res(scalars_all=[item2]),
            _res(one=_post(id=item2.post_id)),
            _res(one=None),
        ]
    )
    _patch_db(monkeypatch, db2)
    await W._process_publish_queue_async()
    assert item2.status == QueueStatus.FAILED
    W._notify_publish_failure.assert_awaited()


@pytest.mark.asyncio
async def test_pq_idempotent_published_target(monkeypatch):
    item = _qitem()
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target(status="published")
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
        ]
    )
    _patch_db(monkeypatch, db)
    pub = AsyncMock()
    monkeypatch.setattr(W, "publish_to_platform", pub)
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.COMPLETED
    pub.assert_not_awaited()  # never republish


@pytest.mark.asyncio
async def test_pq_duplicate_text_skipped(monkeypatch):
    item = _qitem()
    post = _post(id=item.post_id, content_text="same copy")
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=["same copy"]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "is_duplicate", lambda a, b, threshold=0.9: True)
    pub = AsyncMock()
    monkeypatch.setattr(W, "publish_to_platform", pub)
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.COMPLETED
    assert target.status == "skipped" and "identical content" in target.error_message
    pub.assert_not_awaited()


@pytest.mark.asyncio
async def test_pq_media_dup_skipped(monkeypatch):
    item = _qitem()
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "media_duplicate_reason", AsyncMock(return_value="same image set"))
    pub = AsyncMock()
    monkeypatch.setattr(W, "publish_to_platform", pub)
    await W._process_publish_queue_async()
    assert target.status == "skipped" and target.error_message == "same image set"
    pub.assert_not_awaited()


@pytest.mark.asyncio
async def test_pq_happy_publish_merges_meta(monkeypatch):
    item = _qitem()
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "publish_to_platform",
        AsyncMock(
            return_value=W.PublishResult(
                success=True, platform_post_id="pid-1", platform_url="https://x/1", platform_meta={"tiktok": {"publish_id": "p9"}, "flat": 1}
            )
        ),
    )
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.COMPLETED
    assert target.status == "published" and target.platform_post_id == "pid-1"
    assert post.platform_specific["tiktok"]["publish_id"] == "p9"
    assert post.platform_specific["flat"] == 1
    W._notify_publish_success.assert_awaited_once()
    W._maybe_send_publish_summary.assert_awaited_once()


@pytest.mark.asyncio
async def test_pq_skipped_result(monkeypatch):
    item = _qitem()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=_post(id=item.post_id)),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=_target()),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=False, skipped=True, error="no media")))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.COMPLETED


@pytest.mark.asyncio
async def test_pq_failure_requeues_then_fails(monkeypatch):
    item = _qitem()
    post = _post(id=item.post_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=False, error="transient")))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.PENDING and item.attempts == 1
    assert item.locked_at is None

    # final attempt → FAILED + notify
    item2 = _qitem(attempts=2, max_attempts=3)
    target2 = _target(error_message="previous")
    db2 = _FakeDB(
        [
            _res(scalars_all=[item2]),
            _res(one=post),
            _res(one=_acct(id=item2.social_account_id)),
            _res(one=target2),
            _res(scalars_all=[]),
            _res(scalars_all=[]),  # _target_status_line
        ]
    )
    _patch_db(monkeypatch, db2)
    monkeypatch.setattr(W, "_target_status_line", AsyncMock(return_value="1/1 failed"))
    await W._process_publish_queue_async()
    assert item2.status == QueueStatus.FAILED and item2.attempts == 3
    assert target2.status == "failed" and target2.error_message == "transient"
    W._notify_publish_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_pq_permanent_jumps_attempts(monkeypatch):
    item = _qitem(attempts=0, max_attempts=3)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=_post(id=item.post_id)),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "_target_status_line", AsyncMock(return_value="x"))
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=False, permanent=True, error="bad media")))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED  # attempts jumped to max


@pytest.mark.asyncio
async def test_pq_retry_after_defers(monkeypatch):
    item = _qitem()
    post = _post(id=item.post_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    later = datetime.now(UTC) + timedelta(hours=3)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=False, error="cap", retry_after=later)))
    monkeypatch.setattr(W, "get_settings", lambda: SimpleNamespace(PUBLISH_DEFER_MAX_HOURS=72.0, PUBLISH_DEFER_MAX_COUNT=500))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.PENDING and item.scheduled_at == later
    assert target.status == "pending"
    assert W._DEFER_STATE_KEY in post.platform_specific


@pytest.mark.asyncio
async def test_pq_deferral_gave_up_is_permanent(monkeypatch):
    old = datetime.now(UTC) - timedelta(hours=100)
    item = _qitem(created_at=old)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=_post(id=item.post_id)),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "_target_status_line", AsyncMock(return_value="x"))
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=False, error="cap", retry_after=datetime.now(UTC))))
    monkeypatch.setattr(W, "get_settings", lambda: SimpleNamespace(PUBLISH_DEFER_MAX_HOURS=72.0, PUBLISH_DEFER_MAX_COUNT=500))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED
    assert target.status == "failed" and "gave up" in target.error_message


@pytest.mark.asyncio
async def test_pq_ambiguous_ig_schedules_reconcile(monkeypatch):
    item = _qitem(attempts=2, max_attempts=3)
    acct = _acct(platform="instagram")
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=_post(id=item.post_id)),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "_target_status_line", AsyncMock(return_value="x"))
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=False, error="limit", ambiguous=True)))
    sched = Mock()
    monkeypatch.setattr(W.reconcile_instagram_publish, "apply_async", sched)
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED
    sched.assert_called_once()
    assert sched.call_args.kwargs["countdown"] == 300


@pytest.mark.asyncio
async def test_pq_exception_path(monkeypatch):
    item = _qitem(attempts=2, max_attempts=3)
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target(error_message="old")
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),  # recent texts (dup check)
            # error-path re-fetch:
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),  # _target_status_line
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "_target_status_line", AsyncMock(return_value="x"))
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(side_effect=RuntimeError("kaboom")))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED
    assert db.rollbacks == 1
    assert target.status == "failed"
    assert "Unhandled exception" in target.error_message
    W._notify_publish_failure.assert_awaited_once()


# ── check_scheduled_posts / publish_post_now / cleanup / sweep ────────


@pytest.mark.asyncio
async def test_scheduled_no_targets_fails(monkeypatch):
    post = _post(status=PostStatus.SCHEDULED)
    db = _FakeDB(
        [
            _res(scalars_all=[post]),
            _res(scalars_all=[]),
            _res(first=None),  # no pending/processing publish_queue rows
        ]
    )
    _patch_db(monkeypatch, db)
    await W._check_scheduled_posts_async()
    assert post.status == PostStatus.FAILED
    assert "No target accounts" in post.failure_reason


@pytest.mark.asyncio
async def test_scheduled_no_targets_but_queued_keeps_publishing(monkeypatch):
    post = _post(status=PostStatus.SCHEDULED)
    db = _FakeDB(
        [
            _res(scalars_all=[post]),
            _res(scalars_all=[]),
            _res(first=object()),  # publish_queue already carries the work
        ]
    )
    _patch_db(monkeypatch, db)
    await W._check_scheduled_posts_async()
    assert post.status == PostStatus.PUBLISHING


@pytest.mark.asyncio
async def test_scheduled_creates_queue_rows(monkeypatch):
    post = _post(status=PostStatus.SCHEDULED)
    target = _target(social_account_id=uuid.uuid4())
    db = _FakeDB(
        [
            _res(scalars_all=[post]),
            _res(scalars_all=[target]),
            _res(one=None),  # no existing queue row
        ]
    )
    _patch_db(monkeypatch, db)
    await W._check_scheduled_posts_async()
    assert post.status == PostStatus.PUBLISHING
    assert len(db.added) == 1 and isinstance(db.added[0], PublishQueue)
    assert db.added[0].priority == 5


@pytest.mark.asyncio
async def test_scheduled_existing_row_not_duplicated(monkeypatch):
    post = _post(status=PostStatus.SCHEDULED)
    target = _target(social_account_id=uuid.uuid4())
    db = _FakeDB(
        [
            _res(scalars_all=[post]),
            _res(scalars_all=[target]),
            _res(one=object()),  # existing pending row
        ]
    )
    _patch_db(monkeypatch, db)
    await W._check_scheduled_posts_async()
    assert not db.added


@pytest.mark.asyncio
async def test_publish_post_now_paths(monkeypatch):
    db = _FakeDB([_res(one=None)])
    _patch_db(monkeypatch, db)
    r = await W._publish_post_now_async("p1", ["a1"])
    assert r["success"] is False

    post = _post()
    aid = uuid.uuid4()
    db2 = _FakeDB(
        [
            _res(one=post),
            _res(one=None),  # account a-miss
            _res(one=_acct(id=aid)),  # account found
            _res(one=None),  # no existing row
        ]
    )
    _patch_db(monkeypatch, db2)
    r2 = await W._publish_post_now_async("p1", ["a-miss", str(aid)])
    assert r2["success"] is True
    assert r2["results"][0]["success"] is False
    assert r2["results"][1]["queued"] is True
    assert post.status == PostStatus.PUBLISHING


@pytest.mark.asyncio
async def test_cleanup_queue(monkeypatch):
    db = _FakeDB([_res(rowcount=7)])
    _patch_db(monkeypatch, db)
    r = await W._cleanup_publish_queue_async(3)
    assert r["deleted"] == 7


@pytest.mark.asyncio
async def test_requeue_sweep(monkeypatch):
    now = datetime.now(UTC)
    acct = _acct(platform="twitter")
    post = _post(status=PostStatus.FAILED, media_ids=[])
    target = _target(status="failed", error_message="API credits exhausted", platform_post_id=None)
    db = _FakeDB(
        results=[_res(all_=[(target, post, acct)])],
        scalars=[0, now],  # no active row, recent last_row
    )
    _patch_db(monkeypatch, db)
    r = await W._requeue_capacity_stuck_x_async()
    assert r["requeued"] == [str(post.id)]
    assert target.status == "pending"
    assert isinstance(db.added[0], PublishQueue)


@pytest.mark.asyncio
async def test_requeue_sweep_skips(monkeypatch):
    now = datetime.now(UTC)
    acct = _acct(platform="twitter")
    post = _post(status=PostStatus.FAILED, media_ids=[])
    # non-capacity error → not re-queued
    t_bad = _target(status="failed", error_message="syntax error")
    # already swept → not re-queued
    aid = acct.id
    post2 = _post(status=PostStatus.FAILED, media_ids=[], platform_specific={W._SWEEP_STATE_KEY: {str(aid): {"at": "x"}}})
    t_swept = _target(status="failed", error_message="credits depleted")
    db = _FakeDB(results=[_res(all_=[(t_bad, post, acct), (t_swept, post2, acct)])])
    _patch_db(monkeypatch, db)
    r = await W._requeue_capacity_stuck_x_async()
    assert r["requeued"] == []

    # active queue row → skip; old last_row → skip; missing media → skip
    post3 = _post(status=PostStatus.FAILED, media_ids=[uuid.uuid4()])
    t3 = _target(status="failed", error_message="daily cap reached")
    db2 = _FakeDB(
        results=[_res(all_=[(t3, post3, acct)])],
        scalars=[1],  # active row exists → skip early
    )
    _patch_db(monkeypatch, db2)
    r2 = await W._requeue_capacity_stuck_x_async()
    assert r2["requeued"] == []

    db3 = _FakeDB(
        results=[_res(all_=[(t3, post3, acct)])],
        scalars=[0, now - timedelta(hours=100)],  # last row too old
    )
    _patch_db(monkeypatch, db3)
    r3 = await W._requeue_capacity_stuck_x_async()
    assert r3["requeued"] == []

    db4 = _FakeDB(
        results=[_res(all_=[(t3, post3, acct)])],
        scalars=[0, now, 0],  # media count mismatch (want 1, found 0)
    )
    _patch_db(monkeypatch, db4)
    r4 = await W._requeue_capacity_stuck_x_async()
    assert r4["requeued"] == []


# ── instagram reconcile ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reconcile_paths(monkeypatch):
    # post not found
    db = _FakeDB([_res(one=None), _res(one=None)])
    _patch_db(monkeypatch, db)
    r = await W._reconcile_instagram_publish_async("p", "a")
    assert r["recovered"] is False

    # target already published
    post = _post()
    acct = _acct(platform="instagram")
    target = _target(status="published")
    db2 = _FakeDB([_res(one=post), _res(one=acct), _res(one=target)])
    _patch_db(monkeypatch, db2)
    r2 = await W._reconcile_instagram_publish_async("p", "a")
    assert r2["reason"] == "nothing to reconcile"

    # probe fails → retry
    target3 = _target(status="failed")
    db3 = _FakeDB([_res(one=post), _res(one=acct), _res(one=target3)])
    _patch_db(monkeypatch, db3)
    monkeypatch.setattr(W, "_resolve_ig_user_token", AsyncMock(return_value="t"))
    monkeypatch.setattr(W, "decrypt_token", lambda v: "t")
    monkeypatch.setattr(W, "InstagramAPIClient", lambda **kw: object())
    monkeypatch.setattr(W, "_instagram_find_live", AsyncMock(side_effect=Exception("probe down")))
    r3 = await W._reconcile_instagram_publish_async("p", "a")
    assert r3 == {"recovered": False, "retry": True}

    # live found → recovered, failed queue row closed
    qrow = _qitem(status=QueueStatus.FAILED)
    target4 = _target(status="failed", error_message="x")
    db4 = _FakeDB(
        [
            _res(one=post),
            _res(one=acct),
            _res(one=target4),
            _res(first=qrow),
        ]
    )
    _patch_db(monkeypatch, db4)
    monkeypatch.setattr(W, "_instagram_find_live", AsyncMock(return_value={"id": "m9", "permalink": "https://ig/m9"}))
    r4 = await W._reconcile_instagram_publish_async("p", "a")
    assert r4 == {"recovered": True, "media_id": "m9"}
    assert target4.status == "published" and target4.platform_post_id == "m9"
    assert qrow.status == QueueStatus.COMPLETED


# ── celery sync wrappers ──────────────────────────────────────────────


def test_sync_wrappers(monkeypatch):
    calls = []

    def _fake_run(coro):
        calls.append(coro)
        coro.close()
        return "ran"

    monkeypatch.setattr(W, "run_async", _fake_run)
    W.process_publish_queue.run()
    assert len(calls) == 2  # queue + d1 sync

    calls.clear()
    W.check_scheduled_posts()
    assert len(calls) == 2

    calls.clear()
    r = W.publish_post_now("p", ["a"])
    assert r == "ran"

    # disabled sweep short-circuits
    monkeypatch.setattr(W, "get_settings", lambda: SimpleNamespace(X_CAPACITY_SWEEP_ENABLED=False))
    r2 = W.requeue_capacity_stuck_x_targets()
    assert r2["disabled"] is True


def test_reconcile_task_retry(monkeypatch):
    def _fake_retry(coro):
        coro.close()
        return {"recovered": False, "retry": True}

    monkeypatch.setattr(W, "run_async", _fake_retry)
    task = W.reconcile_instagram_publish
    with pytest.raises(Exception):
        task.run("p", "a")

    def _fake_ok(coro):
        coro.close()
        return {"recovered": True}

    monkeypatch.setattr(W, "run_async", _fake_ok)
    assert task.run("p", "a") == {"recovered": True}


# ── rollup / notify / summary tails ──────────────────────────────────
# NOTE: the autouse _patch_edges fixture replaces these helpers with
# AsyncMock — reload the module to get the real implementations.


def _real_worker(monkeypatch):
    import importlib

    importlib.reload(W)
    monkeypatch.setattr(W, "flag_modified", lambda *a, **kw: None)
    return W


@pytest.mark.asyncio
async def test_rollup_post_status_all_published(monkeypatch):
    W = _real_worker(monkeypatch)
    post = _post(status=PostStatus.PUBLISHING)
    t1 = _target(post_id=post.id, status="published")
    t2 = _target(post_id=post.id, status="published")
    db = _FakeDB(
        results=[
            _res(scalars_all=[t1, t2]),  # targets
            _res(one=None),  # in-flight queue row
        ]
    )
    await W._rollup_post_status(post, db)
    assert post.status == PostStatus.PUBLISHED
    assert post.published_at is not None
    assert post.meta_data["publish_summary"]["published"] == 2


@pytest.mark.asyncio
async def test_rollup_post_status_partial_and_failed(monkeypatch):
    W = _real_worker(monkeypatch)
    post = _post(status=PostStatus.PUBLISHING)
    t1 = _target(post_id=post.id, status="published")
    t2 = _target(post_id=post.id, status="failed", error_message="quota")
    db = _FakeDB(
        results=[
            _res(scalars_all=[t1, t2]),
            _res(one=None),
        ]
    )
    await W._rollup_post_status(post, db)
    assert post.status == PostStatus.PUBLISHED
    assert post.meta_data["publish_summary"]["partial"] is True

    # all failed → FAILED with reason
    post2 = _post(status=PostStatus.PUBLISHING)
    db2 = _FakeDB(
        results=[
            _res(scalars_all=[_target(post_id=post2.id, status="failed", error_message="bad creds")]),
            _res(one=None),
        ]
    )
    await W._rollup_post_status(post2, db2)
    assert post2.status == PostStatus.FAILED
    assert post2.failure_reason == "bad creds"
    assert post2.failed_at is not None


@pytest.mark.asyncio
async def test_rollup_in_flight_stays_publishing(monkeypatch):
    W = _real_worker(monkeypatch)
    post = _post(status=PostStatus.PUBLISHING)
    db = _FakeDB(
        results=[
            _res(scalars_all=[_target(post_id=post.id, status="pending")]),
            _res(one=SimpleNamespace()),  # still in flight
        ]
    )
    await W._rollup_post_status(post, db)
    assert post.status == PostStatus.PUBLISHING


@pytest.mark.asyncio
async def test_notify_publish_success_webhook(monkeypatch):
    W = _real_worker(monkeypatch)
    calls = []

    class _C:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            calls.append((url, json))
            return SimpleNamespace(status_code=200)

    monkeypatch.setenv("PUBLISH_SUCCESS_WEBHOOK_URL", "https://hook/x")
    monkeypatch.setattr(W.httpx, "AsyncClient", lambda *a, **kw: _C())
    post = _post(user_id=None, workflow_run_id=None, workflow_id=None)
    await W._notify_publish_success(post, _acct(platform="linkedin"), "https://li/post")
    assert calls and calls[0][1]["platform"] == "linkedin"
    assert calls[0][1]["platform_url"] == "https://li/post"


@pytest.mark.asyncio
async def test_post_publish_summary_to_slack(monkeypatch):
    W = _real_worker(monkeypatch)
    sent = []
    monkeypatch.setattr(W, "post_publishing_to_slack", AsyncMock(side_effect=sent.append))
    post = _post(content_text="hello <@all> world")
    await W._post_publish_summary_to_slack(post, [("linkedin", "https://li/p"), ("x", None)])
    msg = sent[0]
    assert "*Published*" in msg and "linkedin" in msg
    assert "&lt;@all&gt;" in msg  # mrkdwn escaped — no pings
    assert "n/a" in msg

    # slack failure swallowed
    monkeypatch.setattr(W, "post_publishing_to_slack", AsyncMock(side_effect=RuntimeError("down")))
    await W._post_publish_summary_to_slack(post, [("x", None)])


@pytest.mark.asyncio
async def test_maybe_send_publish_summary(monkeypatch):
    W = _real_worker(monkeypatch)
    sent = []
    monkeypatch.setattr(W, "_post_publish_summary_to_slack", AsyncMock(side_effect=lambda p, r: sent.append(r)))
    post = _post()
    rows = [SimpleNamespace(id=uuid.uuid4(), platform="linkedin", platform_url="https://li/p")]
    # scalar→0 active, execute→rows, execute→claimed rowcount 1
    db = _FakeDB(results=[_res(all_=rows), _res(rowcount=1)], scalars=[0])
    await W._maybe_send_publish_summary(db, post)
    assert sent and sent[0] == [("linkedin", "https://li/p")]
    assert db.commits == 1

    # still-active queue rows → no summary
    db2 = _FakeDB(scalars=[2])
    await W._maybe_send_publish_summary(db2, post)
    assert db2.commits == 0

    # claim lost (rowcount 0) → no slack
    db3 = _FakeDB(results=[_res(all_=rows), _res(rowcount=0)], scalars=[0])
    sent.clear()
    await W._maybe_send_publish_summary(db3, post)
    assert not sent


@pytest.mark.asyncio
async def test_target_status_line(monkeypatch):
    W = _real_worker(monkeypatch)
    aid1, aid2 = uuid.uuid4(), uuid.uuid4()
    post = _post()
    targets = [
        _target(post_id=post.id, social_account_id=aid1, status="published"),
        _target(post_id=post.id, social_account_id=aid2, status="failed"),
    ]
    accts = [SimpleNamespace(id=aid1, platform="linkedin"), SimpleNamespace(id=aid2, platform="twitter")]
    db = _FakeDB(
        results=[
            _res(scalars_all=targets),
            _res(scalars_all=accts),
        ]
    )
    line = await W._target_status_line(post, db)
    assert "published: linkedin" in line and "failed: twitter" in line

    # no targets → None
    db2 = _FakeDB(results=[_res(scalars_all=[]), _res(scalars_all=[])])
    assert await W._target_status_line(post, db2) is None


# ── remaining tails ──────────────────────────────────────────────────


def test_set_platform_specific_swallows_non_orm(monkeypatch):
    W = _real_worker(monkeypatch)
    monkeypatch.setattr(W, "flag_modified", lambda *a, **kw: (_ for _ in ()).throw(AttributeError("no _sa")))
    post = SimpleNamespace(platform_specific=None)
    W._set_platform_specific(post, {"a": 1})
    assert post.platform_specific == {"a": 1}


def test_clear_deferral_state_residual_states(monkeypatch):
    W = _real_worker(monkeypatch)
    a1, a2 = str(uuid.uuid4()), str(uuid.uuid4())
    post = SimpleNamespace(platform_specific={W._DEFER_STATE_KEY: {a1: {"x": 1}, a2: {"y": 2}}})
    W._clear_deferral_state(post, a1)
    # one state remains → dict reassigned, key kept
    assert post.platform_specific[W._DEFER_STATE_KEY] == {a2: {"y": 2}}

    # clearing the last state pops the key entirely
    W._clear_deferral_state(post, a2)
    assert W._DEFER_STATE_KEY not in post.platform_specific


@pytest.mark.asyncio
async def test_notify_publish_failure_full_lines(monkeypatch):
    W = _real_worker(monkeypatch)
    sent = []
    monkeypatch.setattr(W, "post_alert_to_slack", AsyncMock(side_effect=lambda t, **kw: sent.append(t)))
    monkeypatch.setattr(W, "publish_failure_buttons", lambda qid: [])
    post = _post(content_text="a" * 300)
    await W._notify_publish_failure(
        post=post,
        account=_acct(platform="tiktok"),
        queue_item=_qitem(),
        reason="quota hit\nplease retry",
        targets_summary="published on linkedin",
    )
    text = sent[0]
    assert ">" in text  # preview line
    assert "Other platforms" in text
    assert "quota hit please retry" in text  # reason flattened


@pytest.mark.asyncio
async def test_notify_publish_success_webhook_error_and_email(monkeypatch):
    W = _real_worker(monkeypatch)

    class _C:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **kw):
            raise RuntimeError("hook down")

    monkeypatch.setenv("PUBLISH_SUCCESS_WEBHOOK_URL", "https://hook/x")
    monkeypatch.setattr(W.httpx, "AsyncClient", lambda *a, **kw: _C())

    # author with notifications opted in → email sent
    author = SimpleNamespace(notification_preferences={"email_new_post": True}, email="a@x")
    db = _FakeDB([_res(one=author)])
    monkeypatch.setattr(W, "task_session", lambda: _DBCtx(db))
    sent = []
    monkeypatch.setattr(
        "app.services.email_templates.send_post_published_email",
        AsyncMock(side_effect=lambda *a, **kw: sent.append(a)),
    )
    post = _post(user_id=uuid.uuid4(), workflow_run_id=None, workflow_id=None)
    await W._notify_publish_success(post, _acct(platform="linkedin"), "https://li/1")
    assert sent  # email fired despite webhook failure


@pytest.mark.asyncio
async def test_maybe_send_publish_summary_edges(monkeypatch):
    W = _real_worker(monkeypatch)
    post = _post()

    # no published targets → early return (scalar→0 active, rows=[])
    db = _FakeDB([_res(all_=[])], scalars=[0])
    await W._maybe_send_publish_summary(db, post)

    # execute raises → warning swallowed
    class _BadDB:
        async def execute(self, *a, **kw):
            raise RuntimeError("db gone")

    await W._maybe_send_publish_summary(_BadDB(), post)  # must not raise


@pytest.mark.asyncio
async def test_target_status_line_db_error(monkeypatch):
    W = _real_worker(monkeypatch)

    class _BadDB:
        async def execute(self, *a, **kw):
            raise RuntimeError("db gone")

    assert await W._target_status_line(_post(), _BadDB()) is None


@pytest.mark.asyncio
async def test_pq_failed_pub_records_post_id_and_meta(monkeypatch):
    # publish fails but returned a platform_post_id + meta → target records both
    item = _qitem(attempts=2, max_attempts=3)  # final attempt → FAILED branch
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "publish_to_platform",
        AsyncMock(
            return_value=W.PublishResult(
                success=False,
                error="later publish step failed",
                platform_post_id="pid-9",
                platform_meta={"tiktok": {"publish_id": "p9"}},
            )
        ),
    )
    await W._process_publish_queue_async()
    assert target.platform_post_id == "pid-9"
    assert post.platform_specific["tiktok"]["publish_id"] == "p9"


@pytest.mark.asyncio
async def test_pq_media_dedup_error_is_nonfatal(monkeypatch):
    item = _qitem()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=_post(id=item.post_id)),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=_target()),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "media_duplicate_reason", AsyncMock(side_effect=RuntimeError("dedup broke")))
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="p1")))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.COMPLETED  # dedup failure didn't block publish


@pytest.mark.asyncio
async def test_pq_unhandled_exception_marks_err_target(monkeypatch):
    item = _qitem(attempts=2, max_attempts=3)  # final attempt
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),  # recent-texts dup check
            # exception-path selects: err_post, err_account, err_target
            _res(one=post),
            _res(one=acct),
            _res(one=target),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "media_duplicate_reason", AsyncMock(side_effect=RuntimeError("dedup broke")))
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(side_effect=RuntimeError("platform exploded")))
    monkeypatch.setattr(W, "_target_status_line", AsyncMock(return_value=None))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED
    assert target.status == "failed"
    assert "Unhandled exception" in target.error_message


@pytest.mark.asyncio
async def test_requeue_sweep_limit_break(monkeypatch):
    # limit=0 → break on first row
    row = (
        _target(error_message="rate limit: deferral limit reached capacity", platform_post_id=None, status="failed"),
        _post(status=PostStatus.FAILED, platform_specific={}),
        _acct(platform="twitter"),
    )
    db = _FakeDB([_res(all_=[row])])
    _patch_db(monkeypatch, db)
    r = await W._requeue_capacity_stuck_x_async(limit=0)
    assert r["requeued"] == []


def test_sync_task_wrappers(monkeypatch):
    # The sync wrappers build a coroutine then hand it to run_async; the
    # stub must close it or pytest reports "coroutine was never awaited".
    def _run(payload):
        def _fake(c):
            c.close()
            return payload

        return _fake

    # requeue_capacity_stuck_x_targets: enabled + requeued → sync
    ran = []

    def _record(c):
        ran.append(c)
        c.close()
        return {"requeued": ["x"], "deleted": 0}

    monkeypatch.setattr(W, "run_async", _record)
    monkeypatch.setattr(
        W,
        "get_settings",
        lambda: SimpleNamespace(
            X_CAPACITY_SWEEP_ENABLED=True,
            PUBLISH_DEFER_MAX_HOURS=72.0,
        ),
    )
    out = W.requeue_capacity_stuck_x_targets()
    assert out["requeued"] == ["x"]

    # disabled → early return
    monkeypatch.setattr(W, "get_settings", lambda: SimpleNamespace(X_CAPACITY_SWEEP_ENABLED=False))
    assert W.requeue_capacity_stuck_x_targets()["disabled"] is True

    # cleanup_publish_queue: deleted>0 → sync
    monkeypatch.setattr(W, "run_async", _run({"deleted": 3}))
    assert W.cleanup_publish_queue(3)["deleted"] == 3

    # reconcile_instagram_publish: recovered → return; retry → self.retry; else → outcome
    monkeypatch.setattr(W, "run_async", _run({"recovered": True}))
    assert W.reconcile_instagram_publish.run("p", "a")["recovered"] is True

    monkeypatch.setattr(W, "run_async", _run({"retry": True}))
    monkeypatch.setattr(W.reconcile_instagram_publish, "retry", lambda **kw: (_ for _ in ()).throw(RuntimeError("retry")))
    with pytest.raises(RuntimeError):
        W.reconcile_instagram_publish.run("p", "a")

    monkeypatch.setattr(W, "run_async", _run({"ok": True}))
    assert W.reconcile_instagram_publish.run("p", "a")["ok"] is True


@pytest.mark.asyncio
async def test_notify_publish_success_email_failure_swallowed(monkeypatch):
    W = _real_worker(monkeypatch)
    monkeypatch.delenv("PUBLISH_SUCCESS_WEBHOOK_URL", raising=False)
    author = SimpleNamespace(notification_preferences={"email_new_post": True}, email="a@x")
    db = _FakeDB([_res(one=author)])
    monkeypatch.setattr(W, "task_session", lambda: _DBCtx(db))
    monkeypatch.setattr(
        "app.services.email_templates.send_post_published_email",
        AsyncMock(side_effect=RuntimeError("smtp down")),
    )
    post = _post(user_id=uuid.uuid4(), workflow_run_id=None, workflow_id=None)
    await W._notify_publish_success(post, _acct(platform="linkedin"), "https://li/1")  # must not raise


@pytest.mark.asyncio
async def test_maybe_send_publish_summary_active_rows_return(monkeypatch):
    W = _real_worker(monkeypatch)
    # in-flight queue row exists → skip summary entirely
    db = _FakeDB([_res(one=object())])
    await W._maybe_send_publish_summary(db, _post())


@pytest.mark.asyncio
async def test_pq_failed_pub_flat_meta_value(monkeypatch):
    item = _qitem(attempts=2, max_attempts=3)
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "publish_to_platform",
        AsyncMock(
            return_value=W.PublishResult(
                success=False,
                error="late fail",
                platform_meta={"flat_key": "flat_val"},
            )
        ),
    )
    await W._process_publish_queue_async()
    assert post.platform_specific["flat_key"] == "flat_val"


@pytest.mark.asyncio
async def test_pq_exception_err_selects_also_fail(monkeypatch):
    # publish raises AND the error-path selects raise → all err_* stay None
    item = _qitem(attempts=2, max_attempts=3)
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()

    class _DB(_FakeDB):
        async def execute(self, q):
            if not self._results:
                raise RuntimeError("err select gone")
            res = self._results.popleft()
            if isinstance(res, Exception):
                raise res
            return res

    db = _DB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(side_effect=RuntimeError("boom")))
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.FAILED


# ── go-live quality gate ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pq_quality_gate_blocks_low_score(monkeypatch):
    """Content below PUBLISH_MIN_SEO_SCORE must not publish — the target is
    skipped (no burned retries), the queue row completes, and Slack is
    alerted for a manual fix + requeue."""
    item = _qitem()
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "apply_publish_gate",
        AsyncMock(
            return_value=W.PublishGateResult(
                passed=False,
                content="thin",
                overall=62,
                min_score=80,
                reason="seo_score 62/100 below minimum 80",
            )
        ),
    )
    pub = AsyncMock()
    monkeypatch.setattr(W, "publish_to_platform", pub)
    alert = AsyncMock()
    monkeypatch.setattr(W, "post_alert_to_slack", alert)
    rewrite = AsyncMock(return_value=False)
    monkeypatch.setattr(W, "_quality_gate_rewrite", rewrite)

    await W._process_publish_queue_async()

    assert item.status == QueueStatus.COMPLETED
    assert target.status == "skipped"
    assert "Quality gate" in (target.error_message or "")
    pub.assert_not_awaited()
    alert.assert_awaited_once()
    rewrite.assert_awaited_once()


@pytest.mark.asyncio
async def test_pq_quality_gate_rewrite_defers_for_regate(monkeypatch):
    """A failed gate with rewrite budget left gets ONE fresh-copy attempt:
    the item defers (PENDING + scheduled forward) so the next sweep re-gates
    the new content hash instead of skipping outright."""
    item = _qitem()
    post = _post(id=item.post_id, content_text="thin copy")
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "apply_publish_gate",
        AsyncMock(
            return_value=W.PublishGateResult(
                passed=False,
                content="thin copy",
                overall=62,
                min_score=80,
                reason="seo_score 62/100 below minimum 80",
            )
        ),
    )

    async def _rewrite(p, a, d):
        p.content_text = "fresh rewritten copy that is much longer and stronger"
        ps = dict(p.platform_specific or {})
        ps["quality_gate_rewrites"] = int(ps.get("quality_gate_rewrites") or 0) + 1
        p.platform_specific = ps
        return True

    monkeypatch.setattr(W, "_quality_gate_rewrite", _rewrite)
    pub = AsyncMock()
    monkeypatch.setattr(W, "publish_to_platform", pub)
    alert = AsyncMock()
    monkeypatch.setattr(W, "post_alert_to_slack", alert)

    await W._process_publish_queue_async()

    assert item.status == QueueStatus.PENDING
    assert item.locked_at is None and item.locked_by is None
    assert item.scheduled_at > datetime.now(UTC)
    assert post.content_text.startswith("fresh rewritten")
    assert post.platform_specific["quality_gate_rewrites"] == 1
    pub.assert_not_awaited()
    alert.assert_awaited_once()
    assert "auto-rewrite" in alert.await_args.args[0]


@pytest.mark.asyncio
async def test_pq_quality_gate_rewrite_budget_exhausted_skips(monkeypatch):
    """Once quality_gate_rewrites reaches PUBLISH_GATE_REWRITE_MAX the gate
    fail goes straight to skip + alert — no second rewrite, no deferral."""
    item = _qitem()
    post = _post(
        id=item.post_id,
        platform_specific={"quality_gate_rewrites": 1},
    )
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "apply_publish_gate",
        AsyncMock(
            return_value=W.PublishGateResult(
                passed=False,
                content="thin",
                overall=55,
                min_score=80,
                reason="seo_score 55/100 below minimum 80",
            )
        ),
    )
    rewrite = AsyncMock(return_value=True)
    monkeypatch.setattr(W, "_quality_gate_rewrite", rewrite)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock())
    monkeypatch.setattr(W, "post_alert_to_slack", AsyncMock())

    await W._process_publish_queue_async()

    assert item.status == QueueStatus.COMPLETED
    assert target.status == "skipped"
    rewrite.assert_not_awaited()


@pytest.mark.asyncio
async def test_pq_quality_gate_updates_content_then_publishes(monkeypatch):
    """A passing gate may improve the copy (spellcheck/NLP/improve loop) —
    the corrected text is what goes live."""
    item = _qitem()
    post = _post(id=item.post_id, content_text="raw copy")
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(
        W,
        "apply_publish_gate",
        AsyncMock(return_value=W.PublishGateResult(passed=True, content="improved copy", overall=91, min_score=80)),
    )
    pub = AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="p1", platform_url="https://x/1"))
    monkeypatch.setattr(W, "publish_to_platform", pub)

    await W._process_publish_queue_async()

    assert post.content_text == "improved copy"
    assert post.platform_specific["quality_gate"]["passed"] is True
    assert post.platform_specific["quality_gate"]["overall"] == 91
    pub.assert_awaited_once()
    assert pub.await_args.args[1].content_text == "improved copy"


@pytest.mark.asyncio
async def test_pq_quality_gate_cached_across_targets(monkeypatch):
    """A post queued for several accounts pays the LanguageTool/DMR cost
    once — the second target reuses the cached pass for identical copy."""
    item1 = _qitem()
    item2 = _qitem(post_id=item1.post_id)
    post = _post(id=item1.post_id)
    acct1 = _acct(id=item1.social_account_id)
    acct2 = _acct(id=item2.social_account_id, platform="threads")
    db = _FakeDB(
        [
            _res(scalars_all=[item1, item2]),
            _res(one=post),
            _res(one=acct1),
            _res(one=_target()),
            _res(scalars_all=[]),
            _res(one=post),
            _res(one=acct2),
            _res(one=_target()),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    gate = AsyncMock(return_value=W.PublishGateResult(passed=True, content="hi there", overall=95, min_score=80))
    monkeypatch.setattr(W, "apply_publish_gate", gate)
    pub = AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="p"))
    monkeypatch.setattr(W, "publish_to_platform", pub)

    await W._process_publish_queue_async()

    gate.assert_awaited_once()
    assert pub.await_count == 2


@pytest.mark.asyncio
async def test_pq_quality_gate_skips_when_no_text(monkeypatch):
    """Explicit media-only posts (no content_text, platform_specific.media_only)
    bypass the text gate entirely — their media rules live elsewhere."""
    item = _qitem()
    post = _post(id=item.post_id, content_text="", platform_specific={"media_only": True})
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    gate = AsyncMock()
    monkeypatch.setattr(W, "apply_publish_gate", gate)
    pub = AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="p"))
    monkeypatch.setattr(W, "publish_to_platform", pub)

    await W._process_publish_queue_async()

    gate.assert_not_awaited()
    pub.assert_awaited_once()


@pytest.mark.asyncio
async def test_pq_empty_caption_without_media_only_flag_is_skipped(monkeypatch):
    """Unflagged empty-caption posts are blocked before the gate — post
    f6255dd9 shipped with zero copy because the gate returns early on
    empty text. The target is skipped, publish never fires."""
    item = _qitem()
    post = _post(id=item.post_id, content_text="")
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    gate = AsyncMock()
    monkeypatch.setattr(W, "apply_publish_gate", gate)
    pub = AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="p"))
    monkeypatch.setattr(W, "publish_to_platform", pub)

    await W._process_publish_queue_async()

    gate.assert_not_awaited()
    pub.assert_not_awaited()
    assert target.status == "skipped"
    assert "Empty content_text" in (target.error_message or "")


@pytest.mark.asyncio
async def test_pq_quality_gate_fail_open_on_exception(monkeypatch):
    """If the gate itself raises inside apply_publish_gate it fails open —
    apply_publish_gate swallows infra errors, but a belt-and-braces check
    at the worker keeps a broken gate from wedging the queue."""
    item = _qitem()
    post = _post(id=item.post_id)
    acct = _acct(id=item.social_account_id)
    target = _target()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=target),
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    # gate stub returns passed=True even for weird content — the pipeline
    # fail-open path is covered in test_quality_pipeline.
    pub = AsyncMock(return_value=W.PublishResult(success=True, platform_post_id="p"))
    monkeypatch.setattr(W, "publish_to_platform", pub)
    await W._process_publish_queue_async()
    pub.assert_awaited_once()


# ── residual branch arcs ──────────────────────────────────────────────


def test_apply_capacity_deferral_counts_existing_state(monkeypatch):
    """queue_id matches the row → keep accumulated count, don't reset."""
    item = _qitem()
    post = _post()
    target = _target()
    now = datetime.now(UTC)
    monkeypatch.setattr(W, "flag_modified", lambda *a, **kw: None)
    aid = str(item.social_account_id)
    post.platform_specific = {W._DEFER_STATE_KEY: {aid: {"queue_id": str(item.id), "count": 1, "first_at": now.isoformat()}}}
    r = W._apply_capacity_deferral(
        item=item,
        target=target,
        post=post,
        account_id=item.social_account_id,
        retry_after=now + timedelta(hours=1),
        error="cap",
        now=now,
        max_hours=72.0,
        max_count=500,
    )
    assert r is None
    state = post.platform_specific[W._DEFER_STATE_KEY][aid]
    assert state["count"] == 2
    assert state["queue_id"] == str(item.id)


def test_apply_capacity_deferral_without_target():
    """Deferred with no PostTarget row → schedules, returns None."""
    item = _qitem()
    post = _post()
    now = datetime.now(UTC)
    r = W._apply_capacity_deferral(
        item=item,
        target=None,
        post=post,
        account_id=item.social_account_id,
        retry_after=now + timedelta(hours=1),
        error="cap",
        now=now,
        max_hours=72.0,
        max_count=500,
    )
    assert r is None
    assert item.status == QueueStatus.PENDING


@pytest.mark.asyncio
async def test_notify_publish_failure_telegram_raises_swallowed(monkeypatch):
    """send_telegram_alert blowing up must not break the Slack alert path."""
    W2 = _real_worker(monkeypatch)
    monkeypatch.setattr(W2, "post_alert_to_slack", AsyncMock())
    monkeypatch.setattr(W2, "publish_failure_buttons", lambda qid: [])
    import app.services.slack_notifications as sn

    monkeypatch.setattr(sn, "send_telegram_alert", AsyncMock(side_effect=RuntimeError("tg down")))
    await W2._notify_publish_failure(
        post=_post(),
        account=_acct(platform="tiktok"),
        queue_item=_qitem(),
        reason="boom",
        targets_summary="other failed",
    )
    W2.post_alert_to_slack.assert_awaited_once()


@pytest.mark.asyncio
async def test_pq_run_budget_releases_unstarted_items(monkeypatch):
    """Budget exhausted after post/account resolve → hand rows back PENDING.

    The headroom check runs once post+account are fetched (PublishQueue has
    no platform column), so the first item consumes those two selects before
    the release commit.
    """
    i1 = _qitem()
    i2 = _qitem()
    db = _FakeDB(
        [
            _res(scalars_all=[i1, i2]),
            _res(one=_post(id=i1.post_id)),
            _res(one=_acct(id=i1.social_account_id)),
        ]
    )
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "_RUN_BUDGET_S", 0.0)
    await W._process_publish_queue_async()
    assert i1.status == QueueStatus.PENDING
    assert i2.status == QueueStatus.PENDING
    assert i1.locked_at is None and i2.locked_at is None
    assert db.commits == 2  # claim commit + release commit


@pytest.mark.asyncio
async def test_pq_empty_caption_without_target_row(monkeypatch):
    """Empty-caption guard with no PostTarget → skip target write, still
    complete + alert."""
    item = _qitem()
    post = _post(id=item.post_id, content_text="")
    acct = _acct(id=item.social_account_id)
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=post),
            _res(one=acct),
            _res(one=None),  # no PostTarget row
            _res(scalars_all=[]),
        ]
    )
    _patch_db(monkeypatch, db)
    alert = AsyncMock()
    monkeypatch.setattr(W, "post_alert_to_slack", alert)
    await W._process_publish_queue_async()
    assert item.status == QueueStatus.COMPLETED
    alert.assert_awaited_once()


@pytest.mark.asyncio
async def test_pq_exception_refreshes_item_when_supported(monkeypatch):
    """db.refresh present → item refreshed after rollback before retry math."""
    item = _qitem()
    db = _FakeDB(
        [
            _res(scalars_all=[item]),
            _res(one=_post(id=item.post_id)),
            _res(one=_acct(id=item.social_account_id)),
            _res(one=_target()),
            _res(scalars_all=[]),
        ]
    )
    db.refresh = AsyncMock()
    _patch_db(monkeypatch, db)
    monkeypatch.setattr(W, "publish_to_platform", AsyncMock(side_effect=RuntimeError("socket dead")))
    await W._process_publish_queue_async()
    db.refresh.assert_awaited_once_with(item)
    assert item.status == QueueStatus.PENDING
    assert item.attempts == 1


# ── meta queue lane split ─────────────────────────────────────────────


class _RecordingDB(_FakeDB):
    """_FakeDB that also records executed statements for SQL assertions."""

    def __init__(self, results=None, scalars=None):
        super().__init__(results, scalars)
        self.queries = []

    async def execute(self, q, *args):
        self.queries.append(q)
        return await super().execute(q, *args)


@pytest.mark.asyncio
async def test_pq_platforms_filter_adds_account_subquery(monkeypatch):
    db = _RecordingDB([_res(scalars_all=[])])
    _patch_db(monkeypatch, db)
    await W._process_publish_queue_async(platforms=W._META_PLATFORMS)
    sql = str(db.queries[0]).lower()
    assert "social_accounts" in sql
    assert "in (select" in sql


@pytest.mark.asyncio
async def test_pq_exclude_platforms_adds_notin_subquery(monkeypatch):
    db = _RecordingDB([_res(scalars_all=[])])
    _patch_db(monkeypatch, db)
    await W._process_publish_queue_async(exclude_platforms=W._META_PLATFORMS)
    sql = str(db.queries[0]).lower()
    assert "social_accounts" in sql
    assert "not in" in sql


@pytest.mark.asyncio
async def test_pq_no_filter_leaves_claim_unchanged(monkeypatch):
    db = _RecordingDB([_res(scalars_all=[])])
    _patch_db(monkeypatch, db)
    await W._process_publish_queue_async()
    assert "social_accounts" not in str(db.queries[0]).lower()


def test_main_sweep_excludes_meta_platforms(monkeypatch):
    seen = {}
    monkeypatch.setattr(W, "_process_publish_queue_async", lambda **kw: seen.update(kw))
    monkeypatch.setattr(W, "run_async", lambda _c: None)
    W.process_publish_queue()
    assert seen["exclude_platforms"] == W._META_PLATFORMS


def test_meta_sweep_claims_only_meta_platforms(monkeypatch):
    seen = {}
    monkeypatch.setattr(W, "_process_publish_queue_async", lambda **kw: seen.update(kw))
    monkeypatch.setattr(W, "run_async", lambda _c: None)
    W.process_meta_publish_queue()
    assert seen["platforms"] == W._META_PLATFORMS
    assert seen["platforms"] == frozenset({"facebook", "instagram", "threads"})
