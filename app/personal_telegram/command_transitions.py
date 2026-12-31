"""Steps inside a caller-owned command transaction. No commits or external I/O."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.personal_telegram.command_rows import (
    LeaseToken,
    RuntimeAttemptRow,
    RuntimeBindingRow,
    RuntimeOperationRow,
)
from app.personal_telegram.command_scope import CommandRuntimeError


async def acquire(
    session: AsyncSession, row: RuntimeBindingRow, *, now: datetime, ttl: timedelta,
    expected_session_generation: int | None,
) -> LeaseToken:
    # Expiry is not proof that the old TCP owner has stopped.
    if row.lease_owner is not None or row.custody_state != "prepared":
        raise CommandRuntimeError("session_owner_unavailable")
    if (
        expected_session_generation is not None
        and row.session_generation != expected_session_generation
    ):
        raise CommandRuntimeError("ru_recovery_generation_conflict")
    owner = uuid4()
    generation = await session.scalar(
        update(RuntimeBindingRow)
        .where(
            RuntimeBindingRow.id == row.id,
            RuntimeBindingRow.lease_owner.is_(None),
            RuntimeBindingRow.custody_state == "prepared",
            RuntimeBindingRow.session_generation == row.session_generation,
        )
        .values(
            lease_owner=owner,
            lease_generation=RuntimeBindingRow.lease_generation + 1,
            lease_expires_at=now + ttl,
            health_state="connecting",
        )
        .returning(RuntimeBindingRow.lease_generation)
    )
    if generation is None:
        raise CommandRuntimeError("session_owner_unavailable")
    return LeaseToken(owner, generation)


async def select_queued(
    session: AsyncSession, *, binding_id: UUID, now: datetime,
    operation_id: UUID | None, has_permit: bool,
) -> RuntimeOperationRow | None:
    """Lock one eligible operation, leaving unknown peers quarantined."""
    quarantine = aliased(RuntimeOperationRow)
    blocked_peer = (
        select(quarantine.id)
        .where(
            quarantine.binding_id == RuntimeOperationRow.binding_id,
            quarantine.peer_key == RuntimeOperationRow.peer_key,
            quarantine.state.in_(("running", "unknown")),
        )
        .exists()
    )
    queued = (
        select(RuntimeOperationRow)
        .where(
            RuntimeOperationRow.binding_id == binding_id,
            RuntimeOperationRow.state == "queued",
            RuntimeOperationRow.available_at <= now,
            ~blocked_peer,
        )
        .order_by(RuntimeOperationRow.created_at, RuntimeOperationRow.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if operation_id is not None:
        queued = queued.where(RuntimeOperationRow.id == operation_id)
    if not has_permit:
        queued = queued.where(RuntimeOperationRow.permit_approval_ref.is_(None))
    row: RuntimeOperationRow | None = await session.scalar(queued)
    return row


def validate_outcome(state: str, receipt_ref: str | None, error_code: str | None) -> None:
    if state not in {"succeeded", "rejected", "unknown"}:
        raise CommandRuntimeError("command_outcome_invalid")
    if state == "succeeded" and not receipt_ref:
        raise CommandRuntimeError("command_receipt_required")
    if (
        error_code is not None
        and not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error_code)
        or receipt_ref is not None
        and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", receipt_ref)
    ):
        raise CommandRuntimeError("command_outcome_invalid")


async def finish_attempt(
    session: AsyncSession, row: RuntimeOperationRow, *, token: LeaseToken, attempt_id: UUID,
    state: str, receipt_ref: str | None, error_code: str | None,
) -> None:
    attempt = await session.get(RuntimeAttemptRow, attempt_id)
    if (
        row.attempt_id != attempt_id
        or attempt is None
        or attempt.lease_owner != token.owner
        or attempt.lease_generation != token.generation
        or row.state not in {"running", "unknown"}
    ):
        raise CommandRuntimeError("command_attempt_conflict")
    row.state = state
    row.receipt_ref = receipt_ref
    row.error_code = error_code
    attempt.state = state
