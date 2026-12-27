"""Retryable drain for durable, content-free Beta checkpoint wake-ups."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from app.infrastructure.beta_checkpoint_dispatch import (
    BetaCheckpointDispatchEnvelope,
    BetaCheckpointDispatchError,
    build_beta_checkpoint_dispatch,
)
from app.models.beta_space import BetaCheckpointDispatchIntentModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

MAX_BACKOFF_SECONDS = 900
DISPATCH_LEASE = timedelta(minutes=2)
_AMBIGUOUS_CODES = frozenset(
    {
        "beta_checkpoint_dispatch_unavailable",
        "beta_checkpoint_dispatch_response_oversized",
    }
)


class BetaCheckpointDispatcher(Protocol):
    async def dispatch(
        self, *, space_id: str, accepted_sequence: int
    ) -> BetaCheckpointDispatchEnvelope: ...


@dataclass(frozen=True, slots=True)
class BetaCheckpointDispatchDrainResult:
    disposition: str
    space_id: str | None = None
    accepted_sequence: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _Claim:
    workspace_id: uuid.UUID
    binding_id: uuid.UUID
    space_id: str
    accepted_sequence: int
    wake_generation: int
    attempt: int
    lease_expires_at: datetime


class SessionFactoryBetaCheckpointDispatchDrain:
    """Claim one due intent, dispatch outside its transaction, then settle."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        dispatcher: BetaCheckpointDispatcher,
    ) -> None:
        self._sessions = sessions
        self._dispatcher = dispatcher

    async def drain_once(
        self, *, now: datetime | None = None
    ) -> BetaCheckpointDispatchDrainResult:
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        async with self._sessions.begin() as session:
            intent = await session.scalar(
                select(BetaCheckpointDispatchIntentModel)
                .where(
                    (
                        (
                            BetaCheckpointDispatchIntentModel.state == "pending"
                        )
                        & (
                            BetaCheckpointDispatchIntentModel.next_attempt_at
                            <= observed_at
                        )
                    )
                    | (
                        (
                            BetaCheckpointDispatchIntentModel.state == "sending"
                        )
                        & (
                            BetaCheckpointDispatchIntentModel.lease_expires_at
                            <= observed_at
                        )
                    ),
                    (
                        BetaCheckpointDispatchIntentModel.accepted_sequence
                        > BetaCheckpointDispatchIntentModel.dispatched_sequence
                    )
                    | (
                        BetaCheckpointDispatchIntentModel.wake_generation
                        > BetaCheckpointDispatchIntentModel.dispatched_wake_generation
                    ),
                )
                .order_by(
                    BetaCheckpointDispatchIntentModel.next_attempt_at,
                    BetaCheckpointDispatchIntentModel.updated_at,
                    BetaCheckpointDispatchIntentModel.space_id,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if intent is None:
                return BetaCheckpointDispatchDrainResult("idle")
            if intent.state == "sending":
                intent.state = "unknown"
                intent.lease_expires_at = None
                intent.last_error_code = "beta_checkpoint_dispatch_lease_expired"
                intent.settled_at = observed_at
                intent.updated_at = observed_at
                return BetaCheckpointDispatchDrainResult(
                    "unknown",
                    intent.space_id,
                    intent.accepted_sequence,
                    intent.last_error_code,
                )
            if intent.attempt_count >= intent.max_attempts:
                intent.state = "failed"
                intent.lease_expires_at = None
                intent.last_error_code = "beta_checkpoint_dispatch_attempts_exhausted"
                intent.settled_at = observed_at
                intent.updated_at = observed_at
                return BetaCheckpointDispatchDrainResult(
                    "failed",
                    intent.space_id,
                    intent.accepted_sequence,
                    intent.last_error_code,
                )
            intent.state = "sending"
            intent.attempt_count += 1
            intent.lease_expires_at = observed_at + DISPATCH_LEASE
            intent.updated_at = observed_at
            claim = _Claim(
                intent.workspace_id,
                intent.binding_id,
                intent.space_id,
                intent.accepted_sequence,
                intent.wake_generation,
                intent.attempt_count,
                intent.lease_expires_at,
            )

        try:
            expected = build_beta_checkpoint_dispatch(
                space_id=claim.space_id, accepted_sequence=claim.accepted_sequence
            )
            envelope = await self._dispatcher.dispatch(
                space_id=claim.space_id, accepted_sequence=claim.accepted_sequence
            )
        except asyncio.CancelledError:
            await self._settle(
                claim, "unknown", "beta_checkpoint_dispatch_cancelled", now=now
            )
            raise
        except BetaCheckpointDispatchError as exc:
            disposition = "unknown" if exc.code in _AMBIGUOUS_CODES else "deferred"
            return await self._settle(claim, disposition, exc.code, now=now)
        except Exception:
            return await self._settle(
                claim, "unknown", "beta_checkpoint_dispatch_unavailable", now=now
            )
        if envelope != expected:
            return await self._settle(
                claim, "unknown", "beta_checkpoint_dispatch_result_mismatch", now=now
            )
        return await self._settle(claim, "sent", None, now=now)

    async def _settle(
        self,
        claim: _Claim,
        disposition: str,
        error_code: str | None,
        *,
        now: datetime | None,
    ) -> BetaCheckpointDispatchDrainResult:
        # A wake can advance the watermark during the RPC. It cannot transfer
        # ownership or let a late response overwrite a reaped lease.
        async with self._sessions.begin() as session:
            intent = await session.get(
                BetaCheckpointDispatchIntentModel,
                (claim.workspace_id, claim.binding_id),
                with_for_update=True,
            )
            if intent is None:
                return BetaCheckpointDispatchDrainResult(
                    "missing", claim.space_id, claim.accepted_sequence
                )
            if (
                intent.state != "sending"
                or intent.attempt_count != claim.attempt
                or intent.lease_expires_at != claim.lease_expires_at
                or intent.space_id != claim.space_id
                or intent.accepted_sequence < claim.accepted_sequence
                or intent.wake_generation < claim.wake_generation
            ):
                return BetaCheckpointDispatchDrainResult(
                    "unknown", claim.space_id, claim.accepted_sequence,
                    "beta_checkpoint_dispatch_claim_stale",
                )
            settled_at = (now or datetime.now(UTC)).astimezone(UTC)
            if settled_at >= claim.lease_expires_at:
                disposition = "unknown"
                error_code = "beta_checkpoint_dispatch_lease_expired"
            intent.lease_expires_at = None
            intent.last_error_code = error_code
            intent.updated_at = settled_at
            if disposition == "unknown":
                intent.state = "unknown"
                intent.settled_at = settled_at
            elif disposition == "deferred":
                delay = min(2 ** min(claim.attempt, 10), MAX_BACKOFF_SECONDS)
                intent.state = "pending"
                intent.next_attempt_at = settled_at + timedelta(seconds=delay)
            else:
                intent.dispatched_sequence = max(
                    intent.dispatched_sequence, claim.accepted_sequence
                )
                intent.dispatched_wake_generation = max(
                    intent.dispatched_wake_generation, claim.wake_generation
                )
                pending = (
                    intent.accepted_sequence > intent.dispatched_sequence
                    or intent.wake_generation > intent.dispatched_wake_generation
                )
                intent.state = "pending" if pending else "sent"
                intent.next_attempt_at = settled_at
                intent.settled_at = None if pending else settled_at
        return BetaCheckpointDispatchDrainResult(
            disposition, claim.space_id, claim.accepted_sequence, error_code
        )
