"""Build a fresh set of Telegram health counters per startup."""

from collections.abc import Callable

from app.application.worker_health import (
    REPLY_SEQUENCE_NOTICE,
    REPLY_SEQUENCE_WORKER,
    TELEGRAM_WORKER,
    WorkerHealthRegistry,
)


def build_worker_health(
    telegram_worker_enabled: bool,
    reply_sequence_worker_enabled: bool,
    notice_generation: Callable[[], str | None],
) -> WorkerHealthRegistry:
    worker_health = WorkerHealthRegistry()
    worker_health.register(
        TELEGRAM_WORKER,
        enabled=telegram_worker_enabled,
    )
    worker_health.register(
        REPLY_SEQUENCE_WORKER,
        enabled=reply_sequence_worker_enabled,
    )
    worker_health.register(
        REPLY_SEQUENCE_NOTICE,
        enabled=reply_sequence_worker_enabled and notice_generation() is not None,
    )
    return worker_health
