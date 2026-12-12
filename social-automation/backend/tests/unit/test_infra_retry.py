"""Tests for the infra-transient retry wrapper.

2026-12-06 incident: Docker Desktop engine flaps hard-killed Postgres 5×
in an hour; every "the database system is starting up" failure on a beat
task became a critical ops incident via recur>=2. These errors must retry
quietly (task_retry, no task_failure signal) instead.
"""

from unittest.mock import ANY, MagicMock

import pytest
from celery.exceptions import Retry

from app.worker.tasks._infra_retry import (
    _INFRA_MAX_RETRIES,
    _INFRA_RETRY_COUNTDOWN,
    is_infra_transient,
    retry_infra_transient,
)


class TestIsInfraTransient:
    @pytest.mark.parametrize(
        "msg",
        [
            "the database system is starting up",
            "the database system is in recovery mode",
            "server closed the connection unexpectedly",
            "ConnectionRefusedError: connection refused",
            "could not connect to server",
            "Error 111 connecting to redis:6379. Connection refused.",
            "connection timed out",
            "temporary failure in name resolution",
            "[Errno -2] Name or service not known",
        ],
    )
    def test_marks_infra_signatures(self, msg):
        assert is_infra_transient(Exception(msg))

    def test_marks_sqlalchemy_wrapper(self):
        from sqlalchemy.exc import OperationalError

        exc = OperationalError("SELECT 1", {}, Exception("opaque"))
        assert is_infra_transient(exc)

    @pytest.mark.parametrize(
        "msg",
        [
            "duplicate key value violates unique constraint",
            "publish failed: 403 Forbidden",
            "token expired",
            "KeyError: 'caption'",
        ],
    )
    def test_logic_errors_not_transient(self, msg):
        assert not is_infra_transient(Exception(msg))


class TestSuppressInfraTaskAlert:
    """The task_failure funnel guard — every task in the fleet gets the
    infra-transient cooldown without needing the decorator."""

    @pytest.fixture(autouse=True)
    def _reset_cooldown(self):
        from app.worker import celery_app as cap

        cap._task_alert_last.clear()
        yield
        cap._task_alert_last.clear()

    def _guard(self):
        from app.worker.celery_app import _suppress_infra_task_alert

        return _suppress_infra_task_alert

    def test_first_infra_failure_alerts_then_suppresses(self):
        guard = self._guard()
        exc = Exception("the database system is starting up")
        assert guard("t.x", exc) is False  # first posts
        assert guard("t.x", exc) is True  # repeat inside cooldown
        assert guard("t.y", exc) is False  # different task still posts

    def test_cooldown_expires(self, monkeypatch):
        import time as _time

        from app.worker import celery_app as cap

        guard = self._guard()
        exc = Exception("connection refused")
        assert guard("t.x", exc) is False
        real_time = _time.time
        monkeypatch.setattr(_time, "time", lambda: real_time() + cap._TASK_ALERT_INFRA_COOLDOWN_S + 1)
        assert guard("t.x", exc) is False  # cooldown elapsed — posts again

    def test_logic_errors_never_suppressed(self):
        guard = self._guard()
        exc = ValueError("duplicate key")
        assert guard("t.x", exc) is False
        assert guard("t.x", exc) is False

    def test_none_exception_posts(self):
        assert self._guard()("t.x", None) is False


class TestRetryInfraTransient:
    def _task_self(self):
        self_ = MagicMock()
        self_.name = "test.task"
        self_.retry.side_effect = Retry()
        return self_

    def test_transient_becomes_retry(self):
        self_ = self._task_self()

        @retry_infra_transient
        def task(s):
            raise Exception("the database system is starting up")

        with pytest.raises(Retry):
            task(self_)
        self_.retry.assert_called_once_with(
            exc=ANY,
            countdown=_INFRA_RETRY_COUNTDOWN,
            max_retries=_INFRA_MAX_RETRIES,
        )

    def test_non_transient_propagates(self):
        self_ = self._task_self()

        @retry_infra_transient
        def task(s):
            raise ValueError("duplicate key")

        with pytest.raises(ValueError):
            task(self_)
        self_.retry.assert_not_called()

    def test_success_passthrough(self):
        self_ = self._task_self()

        @retry_infra_transient
        def task(s):
            return {"ok": True}

        assert task(self_) == {"ok": True}
        self_.retry.assert_not_called()


def test_dns_sensitive_beat_tasks_use_infra_retry_decorator():
    """Regression wiring: LinkedIn Messenger and devapp channel actions were
    the production `[Errno -2] Name or service not known` incident sources.
    functools.wraps leaves ``__wrapped__`` only when retry_infra_transient is
    actually stacked inside the Celery task decorator."""
    from app.worker.tasks.devapp_channel_actions import run_channel_actions
    from app.worker.tasks.linkedin_messenger import poll_linkedin_messenger

    assert getattr(run_channel_actions.run, "__wrapped__", None) is not None
    assert getattr(poll_linkedin_messenger.run, "__wrapped__", None) is not None
