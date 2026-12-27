"""Narrow attempt reads and outcome changes on the caller's current transaction."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.application.reply_receipt import SendContextSnapshot


class AttemptRepository[Attempt, Dialog, Draft](Protocol):
    async def by_draft(self, *, draft_id: UUID) -> Attempt | None: ...

    async def by_id(self, *, attempt_id: UUID, for_update: bool) -> Attempt | None: ...

    async def lock_outcome_context(
        self, *, context: SendContextSnapshot, covered_task_ids: tuple[UUID, ...],
    ) -> tuple[Dialog, Draft]: ...

    async def mark_covered_tasks(
        self, *, context: SendContextSnapshot, covered_task_ids: tuple[UUID, ...],
        finished_at: datetime,
    ) -> bool:
        """Return whether the conversation still has other unanswered tasks."""
        ...

    async def clear_document_bytes(self, *, draft_id: UUID) -> None: ...
