"""One volatile capability per process, one approved budget across all replicas."""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import Context
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.acceptance_plan import MAX_SECONDS, TASK, require
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_dispatch import dispatch
from app.models.domain import AuditLog
from app.services.telegram import TelegramClient

_wait = asyncio.sleep

Authenticate = Callable[[], Awaitable[Principal]]


class TrialSupervisor:
    """Never recreate a capability from a preview, fingerprint or journal entry."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        telegram: TelegramClient,
    ) -> None:
        self._factory = factory
        self._settings = settings
        self._telegram = telegram
        self._guard = asyncio.Lock()
        self._closing = False
        self._task: asyncio.Task[str] | None = None

    async def preview(self, drafts: tuple[UUID, ...], authenticate: Authenticate) -> str:
        principal = await authenticate()
        require("gate:drafts:write" in principal.scopes, "scope_denied")
        async with self._guard:
            require(not self._closing and (self._task is None or self._task.done()), "busy")
            async with self._factory.begin() as session:
                # The same advisory lock orders all replicas, activation and revocation.
                await run._unused(session)
                now = await run._now(session)
                proposals = await session.scalars(
                    select(AuditLog.metadata_).where(
                        AuditLog.actor == ledger._ACTOR,
                        AuditLog.action == ledger._ACTOR + ".proposal",
                    )
                )
                for proposal in proposals:
                    require(int(proposal["expires"]) <= now, "busy")
                execution, preview = await run.prepare(session, principal, drafts)
            # No request object, checked-out connection, token on disk or global retry.
            require(not self._closing, "closing")
            self._task = asyncio.create_task(
                self._watch(execution, authenticate), name="owner-trial", context=Context()
            )
            return preview

    async def _watch(self, execution: run.Execution, authenticate: Authenticate) -> str:
        try:
            async with asyncio.timeout(MAX_SECONDS):
                while True:
                    async with self._factory.begin() as session:
                        decision = await ledger._locked(session, TASK)
                        if await session.get(AuditLog, ledger._id("revoke", TASK)) is not None:
                            return "revoked"
                        remaining = execution.plan.expires - await run._now(session)
                        if remaining <= 0:
                            return "expired"
                        if decision is not None:
                            require(
                                decision.metadata_ == {"plan": execution.plan.fingerprint()},
                                "decision_mismatch",
                            )
                            break
                    await _wait(min(15, remaining))
                return await dispatch(
                    self._factory,
                    execution,
                    self._settings,
                    self._telegram,
                    authenticate=authenticate,
                )
        except Exception:
            # Lost acknowledgement or a failed check never schedules a second attempt.
            return "unknown"

    async def stop(self) -> None:
        self._closing = True
        async with self._guard:
            job = self._task
            if job is not None and not job.done():
                job.cancel()
                drain = asyncio.gather(job, return_exceptions=True)
                interrupted = False
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError:
                        interrupted = True
                if interrupted:
                    raise asyncio.CancelledError
