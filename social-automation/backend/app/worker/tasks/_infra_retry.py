"""Infra-transient retry for beat tasks.

Docker Desktop engine flaps (vsock loss, Postgres hard-kill → crash
recovery) make every DB-touching beat task fail in waves with
connection-level errors — 2026-12-06: 5 unclean Postgres restarts in an
hour produced 30+ task failures, each funnelling through ``task_failure``
→ ``_notify_task_failure`` → ops incident → ``recur>=2`` → critical page.

These are environment faults, not task faults — the work isn't wrong, the
database is just rebooting — so they get a quiet Celery retry budget
(``task_retry`` signal only, never ``task_failure``) instead of an alert.
A persistent outage still exhausts the budget and alerts once, which is
the correct signal.

Marker list mirrors ``report_videos._INFRA_MARKERS`` — keep the two in
sync when adding new transient signatures.
"""

from functools import wraps
from logging import getLogger

logger = getLogger(__name__)

# Substrings (lowercased) marking a task failure as an environment fault.
# Kept narrow: content/logic errors must still reach task_failure.
_INFRA_MARKERS = (
    # Postgres boot / crash-recovery windows
    "database system is starting up",
    "database system is in recovery",
    "database system is shutting down",
    "cannot connect now",
    "server closed the connection",
    "terminating connection",
    "connection is closed",
    # Transport-level drops (engine flap, proxy death, container recreate)
    "connection refused",
    "connection reset",
    "connection timed out",
    "could not connect",
    "cannot assign requested address",
    "name or service not known",
    "temporary failure in name resolution",
    "broken pipe",
    # SQLAlchemy / asyncpg wrappers around the above
    "operationalerror",
    "interfaceerror",
    "connecterror",
    # Broker blips
    "broker",
    "redis",
)

_INFRA_RETRY_COUNTDOWN = 30
# ~5 min of quiet retry per invocation — covers the observed Postgres
# crash-recovery windows (seconds-to-minutes per restart). Beat re-fires
# the task anyway, so exhaustion still leaves continuous coverage.
_INFRA_MAX_RETRIES = 10


def is_infra_transient(exc: BaseException) -> bool:
    """True when the exception text marks an environment fault.

    Substring match on ``<ExceptionClass>: <message>`` lowercased — the
    class name is included so bare ``OperationalError`` markers still hit
    when the driver message is opaque.
    """
    r = f"{type(exc).__name__}: {exc}".lower()
    return any(m in r for m in _INFRA_MARKERS)


def retry_infra_transient(fn):
    """Decorator for ``bind=True`` shared tasks.

    Transient infra errors become ``self.retry(countdown=30,
    max_retries=10)`` — silent re-queues that produce no task_failure
    signal and therefore no incident. Non-transient errors and exhausted
    budgets propagate unchanged.
    """

    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:
            if not is_infra_transient(exc):
                raise
            logger.warning(
                "%s: infra-transient fault (%s) — quiet retry in %ds",
                getattr(self, "name", fn.__name__),
                exc,
                _INFRA_RETRY_COUNTDOWN,
            )
            raise self.retry(
                exc=exc,
                countdown=_INFRA_RETRY_COUNTDOWN,
                max_retries=_INFRA_MAX_RETRIES,
            ) from exc

    return wrapper
