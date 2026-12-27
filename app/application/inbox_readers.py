"""Read-only ports for one scoped, transaction-bound inbox request."""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.application.inbox_projection import DialogPosition, HistoryRow, JsonObject
from app.core.mcp_security import AccessScope
from app.models.domain import (
    Account,
    Conversation,
    Message,
    ReplyTask,
    TelegramReceipt,
    TelegramUpdate,
    TelegramVoiceArchive,
)

CursorKey = tuple[datetime, int, UUID]
TaskRow = tuple[ReplyTask, Conversation, Message, TelegramUpdate | None, Account, str | None]
PendingRow = tuple[
    ReplyTask, Conversation, Message, TelegramUpdate | None, Account, int, str | None
]
AnsweredRow = tuple[Message, TelegramUpdate | None, Account, UUID | None, str | None]
VoiceRow = tuple[TelegramVoiceArchive, TelegramReceipt]
EventPage = tuple[list[JsonObject], bool, bool]


class DialogReader(Protocol):
    @property
    def scope(self) -> AccessScope: ...

    async def pending(self, limit: int) -> Sequence[PendingRow]: ...

    async def answered(self, limit: int) -> Sequence[AnsweredRow]: ...

    async def ru_task(self, account_id: UUID, chat_id: str) -> UUID | None: ...

    async def task(self, task_id: UUID) -> TaskRow | None: ...

    async def revision(self, conversation: Conversation) -> str: ...

    async def snapshot(self, conversation: Conversation) -> str | None: ...

    async def history(
        self, conversation: Conversation, cursor_key: CursorKey | None, limit: int,
    ) -> Sequence[HistoryRow]: ...

    async def verified_ids(self, account_id: UUID, person_id: UUID) -> set[str]: ...

    async def voices(
        self, conversation: Conversation, cursor_key: CursorKey | None, limit: int,
    ) -> Sequence[VoiceRow]: ...

    async def events(
        self, conversation: Conversation, owner_id: int | None, position: DialogPosition,
    ) -> EventPage: ...

    async def issue(
        self, conversation: Conversation, events: list[JsonObject], latest_message_id: str | None,
    ) -> str | None: ...


class SequenceReader(Protocol):
    async def sequences(
        self, task_id: UUID, principal_subject: str | None,
    ) -> list[JsonObject]: ...


class InboxReader(DialogReader, SequenceReader, Protocol):
    """Both sides are bound to one caller-owned read context."""
