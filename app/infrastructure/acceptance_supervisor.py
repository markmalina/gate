"""One volatile capability per process, one approved budget across all replicas."""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import Context
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.acceptance_plan import MAX_SECONDS, REVIEW_SECONDS, TASK, require
from app.application.acceptance_trial import render_trial
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_dispatch import dispatch
from app.infrastructure.acceptance_identity import TrialLifetime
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
        self._pending: run.Execution | None = None

    async def preview(
        self, drafts: tuple[UUID, ...], authenticate: Authenticate, lifetime: TrialLifetime
    ) -> str:
        principal = await authenticate()
        require("gate:drafts:write" in principal.scopes, "scope_denied")
        async with self._guard:
            require(not self._closing, "closing")
            async with self._factory.begin() as session:
                # The same advisory lock orders all replicas, activation and revocation.
                await run._unused(session)
                now = await run._now(session)
                require(lifetime.expires > now, "expired")
                if self._task is not None and not self._task.done():
                    pending = self._pending
                    require(pending is not None, "busy")
                    assert pending is not None
                    pending.check(principal)
                    require(drafts == tuple(a.draft for a in pending.plan.actions), "busy")
                    # Re-read the exact same preview. Never replace the original
                    # proof, authentication callback, snapshot or deadline.
                    current = await run.rebuild(session, pending.plan.fingerprint())
                    return render_trial(current)
                proposals = await session.scalars(
                    select(AuditLog.metadata_).where(
                        AuditLog.actor == ledger._ACTOR,
                        AuditLog.action == ledger._ACTOR + ".proposal",
                    )
                )
                for proposal in proposals:
                    end = int(proposal.get("review_until", "0")) or int(proposal["expires"])
                    if end > now:
                        retired = await session.get(AuditLog, run.retirement_id(proposal["plan"]))
                        require(
                            retired is not None and retired.actor == ledger._ACTOR
                            and retired.action == ledger._ACTOR + ".retired",
                            "busy",
                        )
                execution, preview = await run.prepare(
                    session, principal, drafts, review_expiry=lifetime.expires
                )
            # No request object, checked-out connection, token on disk or global retry.
            require(not self._closing, "closing")
            self._pending = execution
            self._task = asyncio.create_task(
                self._watch(execution, authenticate), name="owner-trial", context=Context()
            )
            return preview

    async def _watch(self, execution: run.Execution, authenticate: Authenticate) -> str:
        try:
            async with asyncio.timeout(REVIEW_SECONDS + MAX_SECONDS):
                while True:
                    async with self._factory.begin() as session:
                        decision = await ledger._locked(session, TASK)
                        if await session.get(AuditLog, ledger._id("revoke", TASK)) is not None:
                            return "revoked"
                        now = await run._now(session)
                        if decision is not None:
                            active = await run.approved_execution(session, execution, decision)
                            remaining = active.plan.expires - now
                            if remaining <= 0:
                                return "expired"
                            break
                        remaining = execution.plan.review_until - now
                        if remaining <= 0:
                            return "expired"
                    await _wait(min(15, remaining))
                async with asyncio.timeout(min(remaining, MAX_SECONDS)):
                    return await dispatch(
                        self._factory, active, self._settings, self._telegram,
                        authenticate=authenticate,
                    )
        except Exception:
            # Lost acknowledgement or a failed check never schedules a second attempt.
            return "unknown"
        finally:
            self._pending = None

    async def status(self) -> str:
        """One indexed read, no locks, proposal scan, content or recovery of proof."""
        keys = ("revoke", "decision", "notice", "notice_result")
        async with self._factory() as session:
            events = set(await session.scalars(
                select(AuditLog.action).where(
                    AuditLog.actor == ledger._ACTOR,
                    AuditLog.id.in_([ledger._id(key, TASK) for key in keys]),
                )
            ))
            if ledger._ACTOR + ".revoked" in events:
                return "revoked"
            if ledger._ACTOR + ".notice_sent" in events:
                return "notice_confirmed"
            if ledger._ACTOR + ".notice" in events:
                return "notice_unconfirmed"
            if ledger._ACTOR + ".approved" in events:
                return "approved_check_receipts"
            if events:
                return "unknown"
            execution = self._pending
            if execution is None:
                # The worker may live on a different replica or have been lost.
                return "no_decision"
            if execution.plan.review_until <= await run._now(session):
                return "expired"
            return "pending_here"

    async def stop(self) -> None:
        self._closing = True
        async with self._guard:
            pending, self._pending = self._pending, None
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
                if pending is not None:
                    async with self._factory.begin() as session:
                        await run.retire(session, pending.plan)
                if interrupted:
                    raise asyncio.CancelledError
