"""Application contract for one explicitly approved sequence of saved replies."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from app.application.dialog_snapshots import REVISION_PATTERN
from app.core.mcp_security import Principal

QUEUE_SEQUENCE_SCOPE = "gate:messages:send"
SEQUENCE_INTERVAL_SECONDS = 60
MIN_SEQUENCE_DRAFTS = 2
MAX_SEQUENCE_DRAFTS = 50


def next_sequence_time(
    scheduled_at: datetime, *, previous_finished_at: datetime | None = None,
    continuation_at: datetime | None = None, interval_seconds: int = SEQUENCE_INTERVAL_SECONDS,
) -> datetime:
    """Combine the appointment, inherited deadline and confirmed predecessor."""
    earliest = scheduled_at
    if previous_finished_at is not None:
        gap = timedelta(seconds=max(SEQUENCE_INTERVAL_SECONDS, interval_seconds))
        earliest = max(earliest, previous_finished_at + gap)
    if continuation_at is not None:
        earliest = max(earliest, continuation_at)
    return earliest


class ReplySequenceError(Exception):
    """Expected queueing error safe to expose through MCP."""

    def __init__(self, *, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_sequence_draft_ids(
    draft_ids: tuple[UUID, ...], *, allow_single: bool = False,
) -> None:
    """Enforce the same sequence bounds at the application and SQL boundaries."""

    minimum = 1 if allow_single else MIN_SEQUENCE_DRAFTS
    if not minimum <= len(draft_ids) <= MAX_SEQUENCE_DRAFTS:
        raise ReplySequenceError(
            code="invalid_sequence",
            message=(
                f"A reply sequence must contain {minimum} to "
                f"{MAX_SEQUENCE_DRAFTS} drafts"
            ),
        )
    if len(set(draft_ids)) != len(draft_ids):
        raise ReplySequenceError(
            code="invalid_sequence",
            message="A reply sequence cannot contain duplicate drafts",
        )


def validate_sequence_payload_digests(
    draft_ids: tuple[UUID, ...], payloads: tuple[str, ...] | None
) -> None:
    if payloads is None:
        return
    if len(payloads) != len(draft_ids) or any(
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
        for value in payloads
    ):
        raise ReplySequenceError(
            code="invalid_confirmation",
            message="One ordered SHA-256 payload digest is required for every draft",
        )


@dataclass(frozen=True, slots=True)
class QueueApprovedReplySequenceCommand:
    """One explicit approval covering an ordered set of persisted drafts."""

    principal: Principal
    draft_ids: tuple[UUID, ...]
    confirmed: bool
    expected_account: str
    expected_recipient_chat_id: str
    interval_seconds: int = SEQUENCE_INTERVAL_SECONDS
    expected_payload_sha256s: tuple[str, ...] | None = None
    dispatch_mode: str = "scheduled"
    expected_context_revision: str | None = None
    continues_sequence_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class QueuedReplySequenceItem:
    draft_id: UUID
    position: int
    scheduled_at: datetime
    payload_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class QueuedReplySequence:
    sequence_id: UUID
    task_id: UUID
    account_id: UUID
    project_id: UUID
    account_alias: str
    account_label: str
    recipient_chat_id: str
    interval_seconds: int
    items: tuple[QueuedReplySequenceItem, ...]
    dispatch_mode: str = "scheduled"


class ReplySequenceWriter(Protocol):
    async def queue(self, command: QueueApprovedReplySequenceCommand) -> QueuedReplySequence: ...


class QueueApprovedReplySequenceService:
    """Validate a single owner confirmation before scheduling external effects."""

    def __init__(self, writer: ReplySequenceWriter) -> None:
        self._writer = writer

    async def execute(self, command: QueueApprovedReplySequenceCommand) -> QueuedReplySequence:
        principal = command.principal
        if QUEUE_SEQUENCE_SCOPE not in principal.scopes:
            raise ReplySequenceError(
                code="insufficient_scope",
                message=f"Scope {QUEUE_SEQUENCE_SCOPE} is required",
            )
        if not principal.access_scope.is_explicit:
            raise ReplySequenceError(
                code="invalid_access_scope",
                message="Explicit workspace, account, and project grants are required",
            )
        if command.confirmed is not True:
            raise ReplySequenceError(
                code="confirmation_required",
                message="Explicit confirmation of the complete ordered sequence is required",
            )
        if command.dispatch_mode not in ("scheduled", "work"):
            raise ReplySequenceError(code="invalid_arguments", message="Unknown dispatch mode")
        if (
            command.dispatch_mode == "work" or command.continues_sequence_id is not None
            or command.expected_context_revision is not None
        ) and (
            command.expected_context_revision is None
            or re.fullmatch(REVISION_PATTERN, command.expected_context_revision) is None
        ):
            raise ReplySequenceError(
                code="context_snapshot_required", message="Confirm a reviewed context_revision",
            )
        validate_sequence_draft_ids(
            command.draft_ids,
            allow_single=(
                command.dispatch_mode == "work" or command.continues_sequence_id is not None
            ),
        )
        validate_sequence_payload_digests(command.draft_ids, command.expected_payload_sha256s)
        if command.interval_seconds != SEQUENCE_INTERVAL_SECONDS:
            raise ReplySequenceError(
                code="invalid_interval",
                message=f"Reply sequences require a {SEQUENCE_INTERVAL_SECONDS}-second interval",
            )
        account = command.expected_account.strip().upper()
        if account not in {"RU", "BY"}:
            raise ReplySequenceError(
                code="invalid_confirmation",
                message="Expected account must be RU or BY",
            )
        recipient = command.expected_recipient_chat_id.strip()
        if not recipient:
            raise ReplySequenceError(
                code="invalid_confirmation",
                message="Expected recipient chat id is required",
            )
        return await self._writer.queue(
            QueueApprovedReplySequenceCommand(
                principal=principal,
                draft_ids=command.draft_ids,
                confirmed=True,
                expected_account=account,
                expected_recipient_chat_id=recipient,
                interval_seconds=SEQUENCE_INTERVAL_SECONDS,
                expected_payload_sha256s=command.expected_payload_sha256s,
                dispatch_mode=command.dispatch_mode,
                expected_context_revision=command.expected_context_revision,
                continues_sequence_id=command.continues_sequence_id,
            )
        )
