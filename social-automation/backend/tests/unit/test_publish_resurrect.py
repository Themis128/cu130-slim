"""Unit tests for app.worker.tasks.publish_resurrect — infra-failure revival sweep.

External seams are faked: the DB session, the video-task dispatcher, and the
Slack alert. Selection/classification logic runs for real.
"""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.worker.tasks.publish_resurrect as R
from app.models.content import PostStatus
from app.services.error_taxonomy import TERMINAL


def _drive(coro):
    return asyncio.run(coro)


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows, scalar=None):
        self._rows = rows
        self._scalar = scalar

    def scalars(self):
        return _Rows(self._rows)

    def all(self):
        return self._rows

    def scalar_one(self):
        return self._scalar if self._scalar is not None else 0


class _DB:
    """execute() returns canned results in call order; get() uses a post map."""

    def __init__(self, results=None, posts=None):
        self._q = list(results or [])
        self._posts = posts or {}
        self.commits = 0
        self.added = []

    async def execute(self, _stmt):
        return self._q.pop(0) if self._q else _Result([])

    async def get(self, _model, key):
        try:
            return self._posts.get(key)
        except TypeError:
            return None  # unhashable canned leftover → treat as not-found

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


class _Session:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


def _target(post_id, error="401 Unauthorized", error_class=TERMINAL, account_id=None):
    return SimpleNamespace(
        post_id=post_id,
        status="failed",
        error_message=error,
        error_class=error_class,
        social_account_id=account_id or uuid.uuid4(),
    )


def _post(pid=None, status=PostStatus.FAILED, meta=None, content="Video post copy.", reason="video render failed"):
    return SimpleNamespace(
        id=pid or uuid.uuid4(),
        status=status,
        meta_data=meta if meta is not None else {},
        content_text=content,
        failure_reason=reason,
        team_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
    )


def _wire(monkeypatch, db, *, delay=None, alert=None):
    monkeypatch.setattr(R, "run_async", _drive)
    monkeypatch.setattr(R, "task_session", lambda: _Session(db))
    import app.services.slack_notifications as sn

    monkeypatch.setattr(sn, "post_alert_to_slack", alert or AsyncMock())
    import app.worker.tasks.media as media

    task = Mock()
    task.delay = delay or Mock(return_value=SimpleNamespace(id="celery-task-1"))
    monkeypatch.setattr(media, "generate_video_asset_task", task)
    return task


# ── pure helpers ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error,expected",
    [
        ("Instagram API error 400: session has been invalidated", True),
        ("401 Unauthorized", True),
        ("invalid_grant: token expired", True),
        ("login failed for sidecar", True),
        ("reauth required for account", True),
        ("Duplicate content: matches published post", False),
        ("quality gate: seo_score 40/100", False),
        ("duplicate media already published", False),
        ("", False),
        (None, False),
    ],
)
def test_is_auth_failure(error, expected):
    assert R._is_auth_failure(error) is expected


# ── sweep: targets ──────────────────────────────────────────────────────


def test_sweep_revives_auth_failed_target(monkeypatch):
    pid = uuid.uuid4()
    acct = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _target(pid, account_id=acct)
    db = _DB(
        [
            _Result([tgt]),  # failed targets
            _Result([], scalar=0),  # active queue rows
            _Result([], scalar=1),  # lifetime queue rows (<4)
            _Result([]),  # failed posts (none)
        ],
        posts={pid: post},
    )
    alert = AsyncMock()
    _wire(monkeypatch, db, alert=alert)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_revived"] == 1
    assert out["posts_revived"] == 0
    assert tgt.status == "pending"
    assert tgt.error_message is None
    assert len(db.added) == 1
    assert db.added[0].post_id == pid
    assert db.added[0].social_account_id == acct
    assert db.commits == 1
    alert.assert_awaited_once()


def test_sweep_revives_auth_class_on_non_terminal(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _target(pid, error="sidecar session expired, please reauth", error_class="transient")
    db = _DB(
        [
            _Result([tgt]),
            _Result([], scalar=0),
            _Result([], scalar=0),
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 1


def test_sweep_skips_content_terminal_target(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _target(pid, error="duplicate content: identical media already published")
    db = _DB(
        [
            _Result([tgt]),
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 0
    assert db.added == []


def test_sweep_skips_non_auth_terminal_target(monkeypatch):
    pid = uuid.uuid4()
    tgt = _target(pid, error="media semantic QA failed — image does not match")
    db = _DB([_Result([tgt]), _Result([])])
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 0


def test_sweep_skips_target_with_active_queue_row(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _target(pid)
    db = _DB(
        [
            _Result([tgt]),
            _Result([], scalar=1),  # active pending/processing row exists
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 0
    assert db.added == []


def test_sweep_skips_target_over_queue_row_budget(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _target(pid)
    db = _DB(
        [
            _Result([tgt]),
            _Result([], scalar=0),
            _Result([], scalar=R._MAX_QUEUE_ROWS),
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 0
    assert db.added == []


def test_sweep_skips_target_when_post_missing_or_archived(monkeypatch):
    pid = uuid.uuid4()
    tgt = _target(pid)
    archived = _post(pid=pid, status=PostStatus.ARCHIVED)
    db = _DB(
        [
            _Result([tgt]),
            _Result([], scalar=0),
            _Result([], scalar=0),
            _Result([]),
        ],
        posts={pid: archived},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 0
    assert db.added == []


def test_sweep_skips_target_when_post_absent(monkeypatch):
    pid = uuid.uuid4()
    tgt = _target(pid)
    db = _DB(
        [
            _Result([tgt]),
            _Result([], scalar=0),
            _Result([], scalar=0),
            _Result([]),
        ],
        posts={},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["targets_revived"] == 0


# ── sweep: video-render posts ───────────────────────────────────────────


def test_sweep_revives_failed_video_post(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, meta={"instruction": "a sunrise timelapse over Athens"})
    db = _DB(
        [
            _Result([]),  # failed targets
            _Result([post]),  # failed posts
        ]
    )
    task = _wire(monkeypatch, db)
    alert = AsyncMock()
    import app.services.slack_notifications as sn

    monkeypatch.setattr(sn, "post_alert_to_slack", alert)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_revived"] == 1
    task.delay.assert_called_once()
    args = task.delay.call_args[0]
    assert args[2] == "a sunrise timelapse over Athens"
    assert post.status == PostStatus.DRAFT
    assert post.failure_reason is None
    assert post.meta_data["pending_video_task"] == "celery-task-1"
    assert post.meta_data["resurrect_count"] == 1
    assert post.meta_data["video_render_attempts"] == 0
    alert.assert_awaited_once()


def test_sweep_skips_post_with_pending_task_or_cap(monkeypatch):
    pid1, pid2 = uuid.uuid4(), uuid.uuid4()
    p1 = _post(pid=pid1, meta={"pending_video_task": "already-running"})
    p2 = _post(pid=pid2, meta={"resurrect_count": R._MAX_RESURRECTIONS})
    db = _DB([_Result([]), _Result([p1, p2])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["posts_revived"] == 0
    task.delay.assert_not_called()


def test_sweep_skips_post_without_prompt_or_render_reason(monkeypatch):
    pid1 = uuid.uuid4()
    noprompt = _post(pid=pid1, meta={}, content="", reason="video render failed")
    noprompt.meta_data = {}
    noprompt.content_text = ""
    pid2 = uuid.uuid4()
    notrender = _post(pid=pid2, reason="duplicate content rejected")
    db = _DB([_Result([]), _Result([noprompt, notrender])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["posts_revived"] == 0
    task.delay.assert_not_called()


def test_sweep_dispatch_failure_continues(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid)
    db = _DB([_Result([]), _Result([post])])
    _wire(monkeypatch, db, delay=Mock(side_effect=RuntimeError("broker down")))

    out = R.run_publish_resurrect_sweep()
    assert out["posts_revived"] == 0
    assert post.status == PostStatus.FAILED


def test_sweep_post_uses_instruction_fallback_to_content(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, meta={"instruction": ""}, content="fallback copy prompt")
    db = _DB([_Result([]), _Result([post])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()
    assert out["posts_revived"] == 1
    assert task.delay.call_args[0][2] == "fallback copy prompt"


def test_sweep_empty(monkeypatch):
    db = _DB([_Result([]), _Result([])])
    _wire(monkeypatch, db)
    out = R.run_publish_resurrect_sweep()
    assert out == {
        "targets_revived": 0,
        "posts_revived": 0,
        "targets_skipped": 0,
        "storage_revived": 0,
        "posts_finalized": 0,
    }
    assert db.commits == 1


def test_sweep_slack_alert_failure_swallowed(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid)
    db = _DB([_Result([]), _Result([post])])
    alert = AsyncMock(side_effect=RuntimeError("slack down"))
    _wire(monkeypatch, db, alert=alert)
    import app.services.slack_notifications as sn

    monkeypatch.setattr(sn, "post_alert_to_slack", alert)

    out = R.run_publish_resurrect_sweep()
    assert out["posts_revived"] == 1


# ── sweep: orphaned video posts (PUBLISHING/SUPPRESSED, no media, no task) ──


def test_sweep_revives_orphaned_suppressed_video_post(monkeypatch):
    pid = uuid.uuid4()
    post = _post(
        pid=pid,
        status=PostStatus.SUPPRESSED,
        meta={
            "instruction": "reel about the free audit",
            "last_render_error": "video render failed: Name or service not known",
        },
    )
    db = _DB([_Result([]), _Result([]), _Result([post])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_revived"] == 1
    task.delay.assert_called_once()
    assert task.delay.call_args[0][2] == "reel about the free audit"
    assert post.status == PostStatus.DRAFT
    assert post.meta_data["pending_video_task"] == "celery-task-1"
    assert post.meta_data["resurrect_count"] == 1


def test_sweep_revives_orphaned_publishing_post_with_content_prompt(monkeypatch):
    pid = uuid.uuid4()
    post = _post(
        pid=pid,
        status=PostStatus.PUBLISHING,
        meta={"last_render_error": "video render timed out (>6h)"},
        content="tiktok video prompt",
    )
    db = _DB([_Result([]), _Result([]), _Result([post])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_revived"] == 1
    assert task.delay.call_args[0][2] == "tiktok video prompt"


def test_sweep_skips_orphan_with_pending_task_or_cap(monkeypatch):
    pid1, pid2 = uuid.uuid4(), uuid.uuid4()
    p1 = _post(
        pid=pid1,
        status=PostStatus.PUBLISHING,
        meta={"pending_video_task": "live-task", "last_render_error": "x"},
    )
    p2 = _post(
        pid=pid2,
        status=PostStatus.SUPPRESSED,
        meta={
            "resurrect_count": R._MAX_RESURRECTIONS,
            "last_render_error": "x",
            "instruction": "i",
        },
    )
    db = _DB([_Result([]), _Result([]), _Result([p1, p2])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_revived"] == 0
    task.delay.assert_not_called()


def test_sweep_skips_orphan_without_prompt(monkeypatch):
    pid = uuid.uuid4()
    post = _post(
        pid=pid,
        status=PostStatus.PUBLISHING,
        meta={"last_render_error": "video render failed"},
        content="",
    )
    db = _DB([_Result([]), _Result([]), _Result([post])])
    task = _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_revived"] == 0
    task.delay.assert_not_called()


def test_sweep_orphan_dispatch_failure_continues(monkeypatch):
    pid = uuid.uuid4()
    post = _post(
        pid=pid,
        status=PostStatus.SUPPRESSED,
        meta={"instruction": "x", "last_render_error": "x"},
    )
    db = _DB([_Result([]), _Result([]), _Result([post])])
    _wire(monkeypatch, db, delay=Mock(side_effect=RuntimeError("broker down")))

    out = R.run_publish_resurrect_sweep()

    assert out["posts_revived"] == 0
    assert post.status == PostStatus.SUPPRESSED


# ── sweep: orphaned pending targets on dead posts ───────────────────────


def test_sweep_skips_pending_target_on_dead_post(monkeypatch):
    pid = uuid.uuid4()
    tgt = SimpleNamespace(
        post_id=pid,
        status="pending",
        error_message=None,
        error_class=None,
    )
    db = _DB(
        [
            _Result([]),  # failed_targets
            _Result([]),  # failed_posts
            _Result([]),  # orphaned video posts
            _Result([pid]),  # dead_post_ids
            _Result([tgt]),  # orphan_targets
        ]
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_skipped"] == 1
    assert tgt.status == "skipped"
    assert tgt.error_class == "orphaned_target"


def test_sweep_no_dead_posts_leaves_targets(monkeypatch):
    tgt = SimpleNamespace(
        post_id=uuid.uuid4(),
        status="pending",
        error_message=None,
        error_class=None,
    )
    db = _DB(
        [
            _Result([]),
            _Result([]),
            _Result([]),
            _Result([]),  # dead_post_ids empty → no target query
        ]
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_skipped"] == 0
    assert tgt.status == "pending"


# ── sweep: transient storage-skip targets ───────────────────────────────


def _skipped_target(post_id, error="Post media incomplete: only 0/1 media assets could be resolved from storage", account_id=None):
    return SimpleNamespace(
        post_id=post_id,
        status="skipped",
        error_message=error,
        error_class=None,
        social_account_id=account_id or uuid.uuid4(),
    )


def _storage_skip_results(tgt, *, active=0, rows=1):
    return [
        _Result([]),  # failed targets
        _Result([]),  # failed posts
        _Result([]),  # orphaned posts
        _Result([]),  # dead_post_ids
        _Result([tgt]),  # storage skips
        _Result([], scalar=active),  # active queue rows
        _Result([], scalar=rows),  # lifetime queue rows
        _Result([SimpleNamespace(storage_path="media/x.mp4", storage_backend="r2")]),  # MediaAsset
        _Result([]),  # stuck PUBLISHING post ids (part 6 — may be left unconsumed)
    ]


def test_sweep_revives_transient_storage_skip(monkeypatch):
    pid, acct, mid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [mid]
    tgt = _skipped_target(pid, account_id=acct)
    db = _DB(_storage_skip_results(tgt), posts={pid: post})
    from app.services import r2_storage

    monkeypatch.setattr(r2_storage, "object_exists", AsyncMock(return_value=True))
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 1
    assert tgt.status == "pending"
    assert tgt.error_message is None
    assert len(db.added) == 1


def test_sweep_keeps_storage_skip_when_bytes_missing(monkeypatch):
    pid, acct, mid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [mid]
    tgt = _skipped_target(pid, account_id=acct)
    db = _DB(_storage_skip_results(tgt), posts={pid: post})
    from app.services import r2_storage

    monkeypatch.setattr(r2_storage, "object_exists", AsyncMock(return_value=False))
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_ignores_non_storage_skips(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [uuid.uuid4()]
    tgt = _skipped_target(pid, error="duplicate media already published")
    db = _DB(
        [
            _Result([]),
            _Result([]),
            _Result([]),
            _Result([]),
            _Result([tgt]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_skips_transient_non_auth_failed_target(monkeypatch):
    # non-TERMINAL + non-auth → publish_retry's lane, not ours
    tgt = _target(uuid.uuid4(), error="connection reset by peer", error_class=None)
    db = _DB([_Result([tgt])])
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_revived"] == 0
    assert tgt.status != "pending"


def test_sweep_skips_storage_target_with_active_queue(monkeypatch):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    tgt = _skipped_target(pid, account_id=acct)
    db = _DB(_storage_skip_results(tgt, active=1))
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_skips_storage_target_over_queue_budget(monkeypatch):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    tgt = _skipped_target(pid, account_id=acct)
    db = _DB(_storage_skip_results(tgt, rows=4))
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_skips_storage_target_on_archived_post(monkeypatch):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.ARCHIVED)
    post.media_ids = [uuid.uuid4()]
    tgt = _skipped_target(pid, account_id=acct)
    db = _DB(_storage_skip_results(tgt), posts={pid: post})
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_skips_storage_target_without_media_ids(monkeypatch):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = []
    tgt = _skipped_target(pid, account_id=acct)
    db = _DB(_storage_skip_results(tgt), posts={pid: post})
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_skips_storage_target_when_asset_row_gone(monkeypatch):
    pid, acct, mid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [mid]
    tgt = _skipped_target(pid, account_id=acct)
    results = _storage_skip_results(tgt)
    results[7] = _Result([])  # MediaAsset row deleted since the skip
    db = _DB(results, posts={pid: post})
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


def test_sweep_revives_storage_skip_on_local_path(monkeypatch, tmp_path):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [uuid.uuid4()]
    local = tmp_path / "asset.mp4"
    local.write_bytes(b"x")
    tgt = _skipped_target(pid, account_id=acct)
    results = _storage_skip_results(tgt)
    results[7] = _Result([SimpleNamespace(storage_path=str(local), storage_backend="r2")])
    db = _DB(results, posts={pid: post})
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 1
    assert tgt.status == "pending"
    assert len(db.added) == 1


def test_sweep_revives_storage_skip_on_minio(monkeypatch):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [uuid.uuid4()]
    tgt = _skipped_target(pid, account_id=acct)
    results = _storage_skip_results(tgt)
    results[7] = _Result([SimpleNamespace(storage_path="media/x.mp4", storage_backend="minio")])
    db = _DB(results, posts={pid: post})
    from app.services import minio_storage

    monkeypatch.setattr(minio_storage, "object_exists", AsyncMock(return_value=True))
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 1
    assert tgt.status == "pending"


class _RaiseResult:
    def scalars(self):
        raise RuntimeError("db blew up")


def test_sweep_keeps_storage_skip_when_precheck_raises(monkeypatch):
    pid, acct = uuid.uuid4(), uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING)
    post.media_ids = [uuid.uuid4()]
    tgt = _skipped_target(pid, account_id=acct)
    results = _storage_skip_results(tgt)
    results[7] = _RaiseResult()
    db = _DB(results, posts={pid: post})
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["storage_revived"] == 0
    assert tgt.status == "skipped"
    assert not db.added


# ── sweep: posts stuck PUBLISHING after their queue drained ─────────────


def _pending_target(post_id, updated_at, account_id=None):
    return SimpleNamespace(
        post_id=post_id,
        status="pending",
        error_message=None,
        error_class=None,
        social_account_id=account_id or uuid.uuid4(),
        updated_at=updated_at,
    )


def _stuck_post_results(post, targets, *, active=0):
    return [
        _Result([]),  # failed targets
        _Result([]),  # failed posts
        _Result([]),  # orphaned posts
        _Result([]),  # dead_post_ids
        _Result([]),  # storage skips
        _Result([post.id]),  # stuck PUBLISHING post ids
        _Result([], scalar=active),  # active queue rows
        _Result(targets),  # post targets
    ]


def _patch_rollup(monkeypatch, final_status=PostStatus.FAILED):
    import app.worker.tasks.publishing as pub

    async def _fake(post, db):
        post.status = final_status

    rollup = AsyncMock(side_effect=_fake)
    monkeypatch.setattr(pub, "_rollup_post_status", rollup)
    return rollup


def test_sweep_finalizes_stuck_publishing_post(monkeypatch):
    """Queue drained + stale-pending target → orphan-swept, post rolled."""
    from datetime import UTC, datetime, timedelta

    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING, reason=None)
    stale = datetime.now(UTC) - timedelta(hours=1)
    tgt = _pending_target(pid, stale)
    db = _DB(_stuck_post_results(post, [tgt]), posts={pid: post})
    rollup = _patch_rollup(monkeypatch)
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_finalized"] == 1
    assert tgt.status == "skipped"
    assert tgt.error_class == "orphaned_target"
    assert "orphaned" in tgt.error_message
    rollup.assert_awaited_once()


def test_sweep_leaves_stuck_post_with_inflight_queue(monkeypatch):
    post = _post(status=PostStatus.PUBLISHING, reason=None)
    db = _DB(_stuck_post_results(post, [], active=1), posts={post.id: post})
    rollup = _patch_rollup(monkeypatch)
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_finalized"] == 0
    rollup.assert_not_awaited()


def test_sweep_keeps_fresh_and_null_pending_targets(monkeypatch):
    """Only stale pending targets are orphaned — fresh/NULL ones may still be
    mid-flow, and a post that stays PUBLISHING is not counted."""
    from datetime import UTC, datetime

    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHING, reason=None)
    fresh = _pending_target(pid, datetime.now(UTC))
    null_ts = _pending_target(pid, None)
    db = _DB(_stuck_post_results(post, [fresh, null_ts]), posts={pid: post})
    rollup = _patch_rollup(monkeypatch, final_status=PostStatus.PUBLISHING)
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["posts_finalized"] == 0
    assert fresh.status == "pending"
    assert null_ts.status == "pending"
    rollup.assert_awaited_once()


# ── TikTok spam_risk pending-share revival ─────────────────────────────

_SPAM_ERR = (
    'TikTok API error 400 for https://open.tiktokapis.com/v2/post/publish/'
    'inbox/video/init/: {"error":{"code":"spam_risk_too_many_pending_share"}}'
)


def _spam_target(pid, age_hours):
    from datetime import UTC, datetime, timedelta

    tgt = _target(
        pid,
        error=_SPAM_ERR,
        error_class=TERMINAL,
    )
    tgt.updated_at = datetime.now(UTC) - timedelta(hours=age_hours)
    return tgt


def test_sweep_revives_spam_risk_target_after_cap_window(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _spam_target(pid, age_hours=30)
    db = _DB(
        [
            _Result([tgt]),
            _Result([], scalar=0),
            _Result([], scalar=1),
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_revived"] == 1
    assert tgt.status == "pending"


def test_sweep_skips_spam_risk_target_inside_cap_window(monkeypatch):
    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _spam_target(pid, age_hours=10)
    db = _DB(
        [
            _Result([tgt]),
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_revived"] == 0
    assert tgt.status == "failed"


def test_sweep_spam_risk_403_text_still_waits_full_window(monkeypatch):
    # TikTok documents spam_risk as HTTP 403 — the "403" substring matches
    # _AUTH_MARKERS, but the pending-share cap must still gate revival.
    from datetime import UTC, datetime, timedelta

    pid = uuid.uuid4()
    post = _post(pid=pid, status=PostStatus.PUBLISHED)
    tgt = _target(
        pid,
        error="TikTok API error 403 spam_risk_too_many_pending_share",
        error_class=TERMINAL,
    )
    tgt.updated_at = datetime.now(UTC) - timedelta(hours=22)
    db = _DB(
        [
            _Result([tgt]),
            _Result([]),
        ],
        posts={pid: post},
    )
    _wire(monkeypatch, db)

    out = R.run_publish_resurrect_sweep()

    assert out["targets_revived"] == 0
    assert tgt.status == "failed"
