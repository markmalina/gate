"""One authenticated worker call can outlive HTTP only after a sealed large-media claim.

The worker still owns the original session/DB context. A poll reads the journal;
it cannot resume or start a send. No file bytes or signed URLs go into storage.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from time import monotonic
from typing import Any
from uuid import UUID

INLINE = 8 * 1024 * 1024
SESSION_SECONDS = 240
CLAIM_SECONDS = 280
type Receipt = dict[str, Any]
type Key = tuple[UUID, str, UUID]
_signal: ContextVar[asyncio.Future[Receipt] | None] = ContextVar("media_signal", default=None)
_active: set[asyncio.Task[Receipt]] = set()
_checks: dict[Key, tuple[float, Receipt | None]] = {}


def large(receipt: Receipt) -> bool:
    return sum(int(f["size"]) for f in receipt.get("files", [])) > INLINE


def extended() -> bool:
    signal = _signal.get()
    return signal is not None and signal.done() and not signal.cancelled()


def publish(receipt: Receipt) -> None:
    signal = _signal.get()
    if signal is not None and not signal.done():
        if str(receipt.get("operation_id", "")).startswith("story_"):
            signal.set_result({**receipt, "retry_after": 5, "next": "Poll gate_story_result."})
            return
        signal.set_result({**receipt, "retry_after": 5,
                           "next": "Poll media_result with reconcile=true. Never resend."})


def _done(task: asyncio.Task[Receipt]) -> None:
    _active.discard(task)
    if not task.cancelled() and task.exception() is not None:
        # Never pass the underlying exception, URLs or document names to logging.
        logging.getLogger(__name__).debug("media worker call ended with an exception")


async def worker_call(name: str, action: Coroutine[Any, Any, Receipt]) -> Receipt:
    if name not in {"media_execute", "media_result", "story_execute"}:
        return await action
    signal: asyncio.Future[Receipt] = asyncio.get_running_loop().create_future()
    token = _signal.set(signal)
    try:
        task = asyncio.create_task(action)
    finally:
        _signal.reset(token)
    _active.add(task)
    task.add_done_callback(_done)
    try:
        await asyncio.wait((signal, task), return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        if not signal.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise
    if task.done():
        return task.result()
    return signal.result()


async def verify(key: Key, receipt: Receipt, check: Callable[[], Awaitable[Receipt]]) -> Receipt:
    """Coalesce concurrent large readbacks. Hand off only the proof, once, to a poll."""
    if not large(receipt) or _signal.get() is None:
        return await check()
    now = monotonic()
    for old in [k for k, (until, _) in _checks.items() if until <= now]:
        del _checks[old]
    pending = {**receipt, "reconciliation": {"status": "checking"}, "retry_after": 5,
               "next": "Poll media_result with reconcile=true. Never resend."}
    if key in _checks:
        _, proof = _checks[key]
        if proof is None:
            return pending
        del _checks[key]
        if proof["state"] == receipt["state"]:
            return {**receipt, **proof}
    _checks[key] = (now + CLAIM_SECONDS, None)
    publish(pending)
    try:
        result = await check()
        proof = {field: result[field] for field in ("state", "reconciliation", "retry_after")
                 if field in result}
        _checks[key] = (monotonic() + 120, proof)
        return result
    except BaseException:
        _checks.pop(key, None)
        raise
