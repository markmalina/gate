"""Own all background jobs started by one FastAPI lifespan."""

import asyncio
import logging
from collections.abc import Callable, Coroutine

logger = logging.getLogger(__name__)


def _observe(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        # Worker failures can contain URLs, credentials or message contents.
        logger.error("Gate background task failed: %s", task.get_name())


class WorkerTasks:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closing = False

    def start(
        self, name: str, factory: Callable[[], Coroutine[object, object, None]]
    ) -> None:
        if self._closing or name in self._tasks:
            raise RuntimeError("Gate background task unavailable")
        job = factory()
        try:
            task = asyncio.create_task(job, name=name)
        except BaseException:
            job.close()
            raise
        self._tasks[name] = task
        task.add_done_callback(_observe)

    async def stop(self) -> None:
        self._closing = True
        tasks = list(reversed(self._tasks.values()))
        # Deliver cancellation to *all* consumers before yielding to a SQL/RPC finalizer.
        for task in tasks:
            if not task.done():
                task.cancel()
        drained = asyncio.gather(*tasks, return_exceptions=True)
        interrupted = False
        while not drained.done():
            try:
                await asyncio.shield(drained)
            except asyncio.CancelledError:
                # A second shutdown request must not interrupt worker-owned cleanup.
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError
        for outcome in drained.result():
            if isinstance(outcome, asyncio.CancelledError):
                continue
            if isinstance(outcome, BaseException):
                raise outcome
