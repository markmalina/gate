"""Disabled-by-default durable worker for approved reply sequences."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.reply_sends import (
    ReplySendError,
    SendApprovedReplyCommand,
    SendApprovedReplyService,
)
from app.application.reply_sequences import next_sequence_time
from app.application.worker_health import (
    REPLY_SEQUENCE_NOTICE,
    REPLY_SEQUENCE_WORKER,
    WorkerHealthReporter,
)
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.dialog_snapshots import dialog_snapshot
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.infrastructure.reply_sequence_state import ScheduledBinding, sequence_peer
from app.infrastructure.reply_sequences import SEQUENCE_CONTEXT_KEY
from app.infrastructure.sequence_notice import dispatch_notice, generation, record_stop
from app.models.domain import (
    AuditLog,
    Conversation,
    ReplyDraft,
    SendAttempt,
    SendAttemptStatus,
)
from app.services.telegram import TelegramClient

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _SequenceRow:
    """Immutable discovery projection that is safe after the DB session closes."""

    draft_id: UUID
    task_id: UUID
    conversation_id: UUID
    sequence_id: str
    position: int
    state: str
    scheduled_at: datetime
    interval_seconds: int
    account_id: UUID
    project_id: UUID
    expected_account: str
    expected_recipient_chat_id: str
    principal_subject: str
    workspace_id: str
    attempt_status: str | None
    attempt_finished_at: datetime | None
    payload_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class _DueSequenceItem:
    draft_id: UUID
    task_id: UUID
    conversation_id: UUID
    sequence_id: str
    position: int
    account_id: UUID
    project_id: UUID
    expected_account: str
    expected_recipient_chat_id: str
    principal_subject: str
    workspace_id: str
    payload_sha256: str | None = None


async def run_reply_sequence_once(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    telegram: TelegramClient,
    now: datetime | None = None,
) -> int:
    """Deliver at most one due draft per sequence and return the sent count."""

    current_time = now or datetime.now(UTC)
    rows = await _discover_sequence_rows(session_factory)

    due = _due_items(rows, now=current_time)
    if not due:
        return 0
    pending = iter(due)

    async def consume() -> int:
        sent = 0
        # next() has no await. Each candidate belongs to exactly one consumer.
        for item in pending:
            sent += await _deliver_item(
                item, settings=settings, session_factory=session_factory, telegram=telegram,
            )
        return sent

    if settings.gate_reply_sequence_max_in_flight == 1 or len(due) == 1:
        return await consume()
    # Do not cancel a sibling's in-flight RPC when a consumer loses its DB session.
    results = await asyncio.gather(consume(), consume(), return_exceptions=True)
    total = 0
    for result in results:
        if isinstance(result, BaseException):
            raise result
        total += result
    return total


async def _deliver_item(
    item: _DueSequenceItem,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    telegram: TelegramClient,
) -> int:
    # Task age is not a freshness boundary: a newer task can already be
    # part of the reviewed snapshot. The shared sender checks that exact
    # snapshot (and sequence progress) before any provider dispatch.
    principal = Principal(
        subject=item.principal_subject,
        auth_method="approved-reply-sequence",
        scopes=frozenset({"gate:messages:send"}),
        access_scope=AccessScope(
            workspace_id=item.workspace_id,
            account_ids=frozenset({item.account_id}),
            project_ids=frozenset({item.project_id}),
        ),
    )
    async with session_factory() as send_session:
        try:
            result = await SendApprovedReplyService(
                SqlTelegramReplySender(
                    session=send_session,
                    telegram=telegram,
                    settings=settings,
                    scheduled=ScheduledBinding(
                        item.task_id, item.conversation_id, item.sequence_id, item.position,
                    ),
                )
            ).execute(
                SendApprovedReplyCommand(
                    principal=principal,
                    draft_id=item.draft_id,
                    confirmed=True,
                    expected_account=item.expected_account,
                    expected_recipient_chat_id=item.expected_recipient_chat_id,
                    expected_payload_sha256=item.payload_sha256,
                )
            )
        except ReplySendError as exc:
            if exc.code in {"sequence_not_due", "sequence_slot_busy", "telegram_rate_limited"}:
                return 0
            await _record_sequence_outcome(
                session_factory=session_factory,
                item=item,
                state="stopped",
                error_code=exc.code,
                stop_remaining=True,
            )
            return 0

    if result.idempotent_replay or result.status in ("reserved", "sending"):
        return 0
    await _record_sequence_outcome(
        session_factory=session_factory,
        item=item,
        state="sent" if result.sent else result.status,
        attempt_id=result.attempt_id,
        error_code=result.error_code,
        stop_remaining=not result.sent,
    )
    return int(result.sent)


async def _discover_sequence_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[_SequenceRow, ...]:
    """Return scalar snapshots only after the discovery session has been closed."""

    rows: list[_SequenceRow] = []
    async with session_factory() as session:
        # Select whole journals, never a page of individual positions.
        meta = ReplyDraft.prompt_context[SEQUENCE_CONTEXT_KEY]
        # A UUID collision in a different approval must neither hide a ready
        # item nor pull a closed or unrelated journal into this selection.
        journal = (
            ReplyDraft.account_id, ReplyDraft.project_id, ReplyDraft.conversation_id,
            ReplyDraft.reply_task_id, meta["workspace_id"].as_string(),
            meta["principal_subject"].as_string(), meta["id"].as_string(),
        )
        active = select(*journal).where(
            meta["state"].as_string() == "scheduled",
            meta["dispatch_mode"].as_string().is_distinct_from("work"),
        )
        result = await session.execute(
            select(
                ReplyDraft.id.label("draft_id"),
                ReplyDraft.reply_task_id.label("task_id"),
                ReplyDraft.conversation_id.label("conversation_id"),
                ReplyDraft.account_id.label("account_id"),
                ReplyDraft.project_id.label("project_id"),
                ReplyDraft.prompt_context.label("prompt_context"),
                SendAttempt.status.label("attempt_status"),
                SendAttempt.finished_at.label("attempt_finished_at"),
            )
            .outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id)
            .where(tuple_(*journal).in_(active))
            .order_by(ReplyDraft.created_at, ReplyDraft.id)
        )
        for raw in result.mappings():
            row = _sequence_row_from_scalars(
                draft_id=raw["draft_id"],
                task_id=raw["task_id"],
                conversation_id=raw["conversation_id"],
                account_id=raw["account_id"],
                project_id=raw["project_id"],
                prompt_context=raw["prompt_context"],
                attempt_status=raw["attempt_status"],
                attempt_finished_at=raw["attempt_finished_at"],
            )
            if row is not None:
                rows.append(row)
        await session.rollback()
    return tuple(rows)


def _sequence_row_from_scalars(
    *,
    draft_id: UUID,
    task_id: UUID,
    conversation_id: UUID,
    account_id: UUID,
    project_id: UUID,
    prompt_context: Mapping[str, Any] | None,
    attempt_status: str | None,
    attempt_finished_at: datetime | None,
) -> _SequenceRow | None:
    """Convert JSON/scalars to a fully detached immutable sequence projection."""

    if prompt_context is None:
        return None
    metadata = prompt_context.get(SEQUENCE_CONTEXT_KEY)
    if not isinstance(metadata, Mapping):
        return None
    if metadata.get("dispatch_mode", "scheduled") != "scheduled":
        return None
    try:
        sequence_id = metadata["id"]
        if not isinstance(sequence_id, str) or not sequence_id:
            return None
        scheduled_at = datetime.fromisoformat(str(metadata["scheduled_at"]))
        if scheduled_at.tzinfo is None:
            scheduled_at = scheduled_at.replace(tzinfo=UTC)
        state = metadata["state"]
        if not isinstance(state, str):
            return None
        return _SequenceRow(
            draft_id=draft_id,
            task_id=task_id,
            conversation_id=conversation_id,
            sequence_id=sequence_id,
            position=_metadata_int(metadata["position"]),
            state=state,
            scheduled_at=scheduled_at,
            interval_seconds=_metadata_int(metadata["interval_seconds"]),
            account_id=account_id,
            project_id=project_id,
            expected_account=str(metadata["expected_account"]),
            expected_recipient_chat_id=str(metadata["expected_recipient_chat_id"]),
            principal_subject=str(metadata["principal_subject"]),
            workspace_id=str(metadata["workspace_id"]),
            attempt_status=attempt_status,
            attempt_finished_at=attempt_finished_at,
            payload_sha256=_metadata_payload_digest(metadata.get("payload_sha256")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _due_items(
    rows: Sequence[_SequenceRow],
    *,
    now: datetime,
) -> tuple[_DueSequenceItem, ...]:
    groups: dict[tuple[UUID, UUID, UUID, UUID, str, str, str], list[_SequenceRow]] = {}
    for row in rows:
        journal = (
            row.account_id, row.project_id, row.conversation_id, row.task_id,
            row.workspace_id, row.principal_subject, row.sequence_id,
        )
        groups.setdefault(journal, []).append(row)

    candidates: list[tuple[datetime, _SequenceRow]] = []
    for sequence_rows in groups.values():
        ordered = sorted(sequence_rows, key=lambda row: row.position)
        if any(row.position != index for index, row in enumerate(ordered)):
            continue
        candidate: _SequenceRow | None = None
        previous_finished_at: datetime | None = None
        blocked = False
        for row in ordered:
            if row.attempt_status is not None:
                if (
                    row.attempt_status != SendAttemptStatus.SENT.value
                    or row.attempt_finished_at is None
                ):
                    blocked = True
                    break
                previous_finished_at = row.attempt_finished_at
                continue
            if row.state != "scheduled":
                blocked = True
                break
            candidate = row
            break
        if blocked or candidate is None:
            continue
        earliest = next_sequence_time(
            candidate.scheduled_at, previous_finished_at=previous_finished_at,
            interval_seconds=candidate.interval_seconds,
        )
        if now < earliest:
            continue
        candidates.append((earliest, candidate))

    due: list[_DueSequenceItem] = []
    selected: set[tuple[UUID, str]] = set()
    for _, candidate in sorted(candidates, key=lambda pair: (pair[0], pair[1].draft_id)):
        peer = sequence_peer(candidate.account_id, candidate.expected_recipient_chat_id)
        if peer in selected:
            continue
        selected.add(peer)
        due.append(
            _DueSequenceItem(
                draft_id=candidate.draft_id,
                task_id=candidate.task_id,
                conversation_id=candidate.conversation_id,
                sequence_id=candidate.sequence_id,
                position=candidate.position,
                account_id=candidate.account_id,
                project_id=candidate.project_id,
                expected_account=candidate.expected_account,
                expected_recipient_chat_id=candidate.expected_recipient_chat_id,
                principal_subject=candidate.principal_subject,
                workspace_id=candidate.workspace_id,
                payload_sha256=candidate.payload_sha256,
            )
        )
    return tuple(due)


def _metadata_int(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("Boolean sequence metadata is not an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value)
    raise TypeError("Sequence metadata is not an integer")


def _metadata_payload_digest(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        # Retain the row as an explicit invalid approval so the send service
        # stops the series. Dropping it here could make the next item look like
        # the first unsent item and skip a predecessor.
        return "invalid"
    return value


async def _record_sequence_outcome(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    item: _DueSequenceItem,
    state: str,
    attempt_id: UUID | None = None,
    error_code: str | None = None,
    stop_remaining: bool,
) -> None:
    async with session_factory() as session:
        conversation = await session.get(Conversation, item.conversation_id)
        if conversation is None:
            return
        await dialog_snapshot(session, scope=AccessScope(
            workspace_id=item.workspace_id, account_ids=frozenset({item.account_id}),
            project_ids=frozenset({item.project_id}),
        ), conversation=conversation, lock=True)
        meta = ReplyDraft.prompt_context[SEQUENCE_CONTEXT_KEY]
        result = await session.execute(
            select(ReplyDraft).where(
                ReplyDraft.account_id == item.account_id,
                ReplyDraft.project_id == item.project_id,
                ReplyDraft.conversation_id == item.conversation_id,
                ReplyDraft.reply_task_id == item.task_id,
                meta["workspace_id"].as_string() == item.workspace_id,
                meta["principal_subject"].as_string() == item.principal_subject,
                meta["id"].as_string() == item.sequence_id,
                meta["expected_account"].as_string() == item.expected_account,
                meta["expected_recipient_chat_id"].as_string() == item.expected_recipient_chat_id,
                meta["dispatch_mode"].as_string().is_distinct_from("work"),
            ).order_by(ReplyDraft.id).with_for_update()
        )
        drafts = result.scalars().all()
        if not any(
            row.id == item.draft_id
            and row.prompt_context[SEQUENCE_CONTEXT_KEY].get("position") == item.position
            for row in drafts
        ):
            return
        for draft in drafts:
            context = dict(draft.prompt_context or {})
            metadata = context.get(SEQUENCE_CONTEXT_KEY)
            if not isinstance(metadata, dict) or metadata.get("id") != item.sequence_id:
                continue
            metadata = dict(metadata)
            position = metadata.get("position")
            if draft.id == item.draft_id:
                if stop_remaining:
                    await record_stop(session, draft, error_code or "failed")
                metadata["state"] = state
                if stop_remaining:
                    metadata.setdefault("stop_reason", error_code or "prior_sequence_send_failed")
                    metadata["auto_resume"] = False
                metadata["finished_at"] = datetime.now(UTC).isoformat()
                if attempt_id is not None:
                    metadata["attempt_id"] = str(attempt_id)
                if error_code:
                    metadata["error_code"] = error_code
            elif stop_remaining and isinstance(position, int) and position > item.position:
                if metadata.get("state") == "scheduled":
                    metadata["state"] = "cancelled"
                    metadata.setdefault("stop_reason", error_code or "prior_sequence_send_failed")
                    metadata["auto_resume"] = False
                    metadata["error_code"] = error_code or "prior_sequence_send_failed"
            context[SEQUENCE_CONTEXT_KEY] = metadata
            draft.prompt_context = context
        session.add(
            AuditLog(
                actor=f"worker:{item.principal_subject}"[:255],
                action=f"reply_sequence_item_{state}",
                account_id=item.account_id,
                project_id=item.project_id,
                metadata_={
                    "sequence_id": item.sequence_id,
                    "draft_id": str(item.draft_id),
                    "position": item.position,
                    "attempt_id": str(attempt_id) if attempt_id else None,
                    "error_code": error_code,
                    "remaining_cancelled": stop_remaining,
                },
            )
        )
        await session.commit()


async def run_reply_sequence_worker_loop(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    telegram: TelegramClient,
    health_reporter: WorkerHealthReporter | None = None,
) -> None:
    """Poll durable schedules; cancellation is owned by the application lifespan."""

    monitor_notice = generation() is not None
    while settings.gate_reply_sequence_worker_enabled:
        try:
            sent = await run_reply_sequence_once(
                settings=settings,
                session_factory=session_factory,
                telegram=telegram,
            )
            if health_reporter is not None:
                health_reporter.record_success(
                    REPLY_SEQUENCE_WORKER,
                    observed_at=datetime.now(UTC),
                )
            if sent:
                logger.info("Reply-sequence worker delivered %s message(s)", sent)
        except asyncio.CancelledError:
            raise
        except Exception:
            if health_reporter is not None:
                health_reporter.record_failure(
                    REPLY_SEQUENCE_WORKER,
                    error_code="reply_sequence_iteration_failed",
                    observed_at=datetime.now(UTC),
                )
            logger.exception("Reply-sequence worker iteration failed safely")
        try:
            await dispatch_notice(session_factory, telegram, settings)
        except Exception:
            if monitor_notice and health_reporter is not None:
                health_reporter.record_failure(
                    REPLY_SEQUENCE_NOTICE, error_code="sequence_notice_dispatch_failed",
                    observed_at=datetime.now(UTC),
                )
            logger.warning("Sequence notice unavailable, preserving the delivery latch")
        else:
            if monitor_notice and health_reporter is not None:
                # The dispatcher completed a poll. Delivery is proven only by
                # the durable item receipt, never by this heartbeat.
                health_reporter.record_success(REPLY_SEQUENCE_NOTICE, observed_at=datetime.now(UTC))
        await asyncio.sleep(settings.gate_reply_sequence_poll_seconds)
