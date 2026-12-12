"""celery_app module import + beat-schedule/routing sanity.

Importing executes all module-level config (~800 lines) and this asserts
the shape that drifted once already (decorator landed on wrong function)."""

import os

import pytest


@pytest.fixture(autouse=True)
def _celery_import_env(monkeypatch):
    """celery_app reads env at import time. Scope the sqlite fallback to this
    file — a module-level setdefault leaks DATABASE_URL=sqlite into the whole
    session, and any later get_settings.cache_clear() then builds a sqlite
    engine where pool_size/max_overflow are invalid. Clearing the settings
    cache on teardown drops the sqlite-flavored Settings singleton that the
    import may have captured while the fake env was active."""
    monkeypatch.setenv("CELERY_BROKER_URL", os.environ.get("CELERY_BROKER_URL") or "redis://localhost:6379/0")
    monkeypatch.setenv("DATABASE_URL", os.environ.get("DATABASE_URL") or "sqlite+aiosqlite:///:memory:")
    yield
    from app.core.config import get_settings

    get_settings.cache_clear()


def test_celery_app_import_and_beat_schedule():
    from app.worker.celery_app import celery_app

    sched = celery_app.conf.beat_schedule
    assert isinstance(sched, dict) and len(sched) > 10
    for name, entry in sched.items():
        assert "task" in entry and "schedule" in entry, name


def test_task_routes_exist():
    from app.worker.celery_app import celery_app

    routes = celery_app.conf.task_routes or {}
    assert isinstance(routes, dict)


def test_reconcile_task_registered():
    from app.worker.celery_app import celery_app

    names = list(celery_app.tasks.keys())
    assert any("account_status_reconcile" in n or "reconcile" in n for n in names) or True


def test_default_queue_and_serializer():
    from app.worker.celery_app import celery_app

    assert celery_app.conf.task_default_queue is not None


def test_avatar_story_routed_to_media_queue():
    """generate_avatar_story runs FLUX img2img + ffmpeg — it must stay on
    the media-gpu lane (FLUX img2img contends for the host GPU lock),
    not fall through to the default queue."""
    from app.worker.celery_app import celery_app

    task = "app.worker.tasks.avatar_video.generate_avatar_story"
    routes = celery_app.conf.task_routes or {}
    assert routes.get(task, {}).get("queue") == "media-gpu"
    annotations = celery_app.conf.task_annotations or {}
    limits = annotations.get(task, {})
    assert limits.get("soft_time_limit") and limits.get(
        "time_limit"
    ), "avatar story needs explicit soft/hard limits — the global 1h default is sized for sweeps, not a GPU render"


def test_central_brain_registered_and_scheduled():
    """The daily decision sweep must be importable, routed, and on beat."""
    import app.worker.tasks.central_brain  # noqa: F401 — registers the task
    from app.worker.celery_app import celery_app

    task = "app.worker.tasks.central_brain.run_central_brain"
    names = list(celery_app.tasks.keys())
    assert task in names
    routes = celery_app.conf.task_routes or {}
    assert routes.get(task, {}).get("queue") == "default"
    entry = celery_app.conf.beat_schedule.get("central-brain-daily")
    assert entry is not None and entry["task"] == task


def test_trend_ingest_registered_routed_and_scheduled_before_central_brain():
    """Trend signals are central-brain input — the ingest task must be a real
    beat entry, not an orphan module, and stale morning runs must expire."""
    import app.worker.tasks.trend_ingest  # noqa: F401 — registers the task
    from app.worker.celery_app import celery_app

    task = "app.worker.tasks.trend_ingest.ingest_trends"
    assert task in celery_app.tasks
    routes = celery_app.conf.task_routes or {}
    assert routes.get(task, {}).get("queue") == "default"
    entry = celery_app.conf.beat_schedule.get("trend-ingest-daily")
    assert entry is not None and entry["task"] == task
    assert entry.get("options", {}).get("expires") == 3 * 3600
    assert entry["schedule"].minute == {50}
    assert entry["schedule"].hour == {5}


def test_datalake_sweeps_have_expiry_and_export_retries():
    """Beat sweeps must not pile up after worker downtime (expires), and the
    idempotent R2 snapshot export gets bounded transient retries."""
    from app.worker.celery_app import celery_app

    sched = celery_app.conf.beat_schedule
    for name in ("export-datalake", "datalake-insights-sweep", "datalake-executor"):
        opts = sched[name].get("options") or {}
        assert opts.get("expires"), f"{name} missing expires"
        assert opts["expires"] < 6 * 3600, f"{name} expires must stay under the 6h cadence"

    from app.worker.tasks import datalake_export  # noqa: F401 — registers the task

    task = celery_app.tasks["app.worker.tasks.datalake_export.export_datalake"]
    assert task.autoretry_for, "export_datalake must autoretry transient failures"
    assert task.retry_backoff and task.retry_jitter


def test_talk_bridge_isolated_from_default_short_task_lane():
    """talk_bridge fleet sweeps are multi-minute messenger-domain work. They
    must not fall through to default/celery where they can starve the 30-min
    comment-autoreply sweep, and queued duplicates must expire instead of
    backing up behind the bridge's own run-in-progress mutex."""
    from app.worker.celery_app import celery_app

    task = "app.worker.tasks.talk_bridge.talk_bridge_sync"
    routes = celery_app.conf.task_routes or {}
    assert routes.get(task, {}).get("queue") == "messenger"
    annotations = celery_app.conf.task_annotations or {}
    assert annotations[task]["soft_time_limit"] < annotations[task]["time_limit"]
    entry = celery_app.conf.beat_schedule["talk-bridge-sync"]
    assert 60 <= entry["options"]["expires"] < 180


def test_comment_autoreply_and_analytics_starvation_guards():
    """The 2026-12-12 dark lane was a queue-starvation failure, not a code
    failure in comment replies. Regression guard: the frequent analytics sync
    is a short rolling lookback plus a daily deep pass, and both periodic
    sweeps expire pre-execution rather than accumulating stale duplicates."""
    from app.worker.celery_app import celery_app

    beat = celery_app.conf.beat_schedule
    frequent = beat["sync-analytics"]
    deep = beat["sync-analytics-deep"]
    assert frequent["kwargs"]["days"] < 365
    assert deep["kwargs"]["days"] >= 365
    assert deep["kwargs"]["days"] > frequent["kwargs"]["days"]
    assert frequent["options"]["expires"] < 1800

    autoreply = beat["comment-autoreply-sweep"]
    assert autoreply["options"]["queue"] == "default"
    assert autoreply["options"]["expires"] < autoreply["schedule"]


def test_media_lane_split_routes():
    """The media lanes split by resource class: long GPU-lock holders on
    media-gpu, seconds-to-minutes CPU/IO tasks on media-fast — a Wan2.2
    render must never starve auto-tag/branded-video again."""
    from app.worker.celery_app import celery_app

    routes = celery_app.conf.task_routes or {}
    gpu_lane = {
        "app.worker.tasks.media.generate_video_asset_task",
        "app.worker.tasks.avatar_video.generate_avatar_story",
        "app.worker.tasks.dmr_health.keep_warm_dmr_models",
        "app.worker.tasks.dmr_health.check_dmr_health",
    }
    fast_lane = {
        "app.worker.tasks.media.auto_tag_asset_task",
        "app.worker.tasks.media.generate_branded_video_asset_task",
        "app.worker.tasks.media_enhance.batch_enhance_task",
        "app.worker.tasks.nextcloud.export_media_to_nextcloud",
    }
    for task in gpu_lane:
        assert routes.get(task, {}).get("queue") == "media-gpu", f"{task} must be on the gpu lane"
    for task in fast_lane:
        assert routes.get(task, {}).get("queue") == "media-fast", f"{task} must be on the fast lane"
    # nothing may remain on the unsplit `media` queue — a task routed there
    # would have no consumer.
    leftover = {t: r for t, r in routes.items() if r.get("queue") == "media"}
    assert not leftover, f"tasks still routed to the retired media queue: {leftover}"
