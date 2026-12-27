"""Attempt operations on a borrowed session, without begin, commit or rollback."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.reply_receipt import SendContextSnapshot
from app.models.domain import (
    Conversation,
    ReplyDocument,
    ReplyDraft,
    ReplyTask,
    ReplyTaskStatus,
    SendAttempt,
)


class SqlAttemptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_draft(
        self,
        *,
        draft_id: UUID,
    ) -> SendAttempt | None:
        """Read an attempt without reversing the global outcome lock order.

        Authoritative reservation and concurrent-replay callers already hold the
        conversation fence; preflight uses this only as an advisory early read. A new
        reservation takes child context locks only after it proves no active attempt
        exists, while replay deliberately keeps those child reads unlocked. Outcome
        processing locks attempt first and conversation second, so taking an attempt
        row lock here would create the inverse order. The unique draft constraint
        remains the final idempotency guard.
        """

        statement = select(SendAttempt).where(SendAttempt.reply_draft_id == draft_id)
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def by_id(
        self,
        *,
        attempt_id: UUID,
        for_update: bool,
    ) -> SendAttempt | None:
        statement = select(SendAttempt).where(SendAttempt.id == attempt_id)
        if for_update:
            statement = statement.with_for_update()
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def lock_outcome_context(
        self, *, context: SendContextSnapshot, covered_task_ids: tuple[UUID, ...],
    ) -> tuple[Conversation, ReplyDraft]:
        """Only after ingress and attempt locks. Preserve conversation → tasks → draft."""
        conversation_result = await self._session.execute(
            select(Conversation)
            .where(Conversation.id == context.conversation_id)
            # Refresh the object read before ingress with the decision under row lock.
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        conversation = conversation_result.scalar_one_or_none()
        if conversation is not None:
            await self._session.execute(
                select(ReplyTask.id)
                .where(
                    ReplyTask.id.in_(covered_task_ids),
                    ReplyTask.conversation_id == context.conversation_id,
                    ReplyTask.account_id == context.account_id,
                    ReplyTask.project_id == context.project_id,
                )
                .order_by(ReplyTask.id)
                .with_for_update()
            )
        draft_result = await self._session.execute(
            select(ReplyDraft)
            .where(ReplyDraft.id == context.draft_id)
            .with_for_update()
        )
        draft = draft_result.scalar_one_or_none()
        if draft is None or conversation is None:
            raise RuntimeError("Reply send context disappeared after delivery")
        return conversation, draft

    async def mark_covered_tasks(
        self, *, context: SendContextSnapshot, covered_task_ids: tuple[UUID, ...],
        finished_at: datetime,
    ) -> bool:
        await self._session.execute(
            update(ReplyTask)
            .where(
                ReplyTask.id.in_(covered_task_ids),
                ReplyTask.conversation_id == context.conversation_id,
                ReplyTask.account_id == context.account_id,
                ReplyTask.project_id == context.project_id,
                ReplyTask.status == ReplyTaskStatus.NEEDS_REPLY.value,
            )
            .values(
                status=ReplyTaskStatus.REPLIED.value,
                due_at=None,
                updated_at=finished_at,
            )
        )
        remaining_result = await self._session.execute(
            select(ReplyTask.id)
            .where(
                ReplyTask.conversation_id == context.conversation_id,
                ReplyTask.account_id == context.account_id,
                ReplyTask.project_id == context.project_id,
                ReplyTask.status == ReplyTaskStatus.NEEDS_REPLY.value,
            )
            .limit(1)
        )
        return remaining_result.scalar_one_or_none() is not None

    async def clear_document_bytes(self, *, draft_id: UUID) -> None:
        await self._session.execute(
            update(ReplyDocument)
            .where(ReplyDocument.reply_draft_id == draft_id)
            .values(data=None)
        )
