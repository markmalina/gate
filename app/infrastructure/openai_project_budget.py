"""One project wallet per Production installation. No duplicate usage or ledger entries."""

import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.telegram_voice_transcription import (
    ProviderTranscript,
    TranscriptionProviderError,
)
from app.infrastructure.openai_alarm import notify
from app.infrastructure.transcription_pricing import token_cost_microusd
from app.models.billing import BillingBudgetReservationModel as Hold
from app.models.canonical import Workspace
from app.services.telegram import TelegramClient

_LOG = logging.getLogger(__name__)
_SCOPE = "openai_project"
HARD = 20_000_000
STOP = 18_000_000
CAPS = {"speech": 8_000_000, "archive": 2_000_000, "other": 8_000_000}


@dataclass(frozen=True)
class ProjectBudget:
    sessions: async_sessionmaker[AsyncSession]
    workspace: str
    alarm_bot: TelegramClient | None = None

    async def reserve(self, model: str, bucket: str) -> UUID:
        # Charge a full 16k audio input AND 2k output before each upload.
        amount = token_cost_microusd(model, input_tokens=16_000, output_tokens=2_000, details=None)
        async with self.sessions() as session, session.begin():
            workspace_id = await session.scalar(
                select(Workspace.id)
                .where(Workspace.key == self.workspace, Workspace.is_active.is_(True))
                .with_for_update()
            )
            if workspace_id is None:
                raise denied()
            now = datetime.now(UTC)
            period = now.strftime("%Y-%m")
            totals = await budget_totals(session, workspace_id, period)
            held = totals["held_microusd"]
            if (
                held + amount > STOP
                or totals[bucket] + amount > CAPS[bucket]
                or totals["overflow_count"]
            ):
                _LOG.warning("openai_project_budget_denied bucket=%s", bucket)
                raise denied()
            row = Hold(
                workspace_id=workspace_id,
                reservation_key=f"openai-part:{uuid4().hex}",
                product="gate",
                scope_kind=_SCOPE,
                scope_ref=bucket,
                operation="transcription",
                period_key=period,
                reserved_microusd=amount,
                state="reserved",
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.flush()
            return row.id

    async def finish(self, key: UUID, state: str, amount: int | None = None) -> None:
        async with self.sessions() as session, session.begin():
            row = await session.scalar(
                select(Hold)
                .where(
                    Hold.id == key,
                    Hold.workspace_id == select(Workspace.id).where(
                        Workspace.key == self.workspace
                    ).scalar_subquery(),
                    Hold.scope_kind == _SCOPE,
                    Hold.product == "gate",
                    Hold.operation == "transcription",
                    Hold.state == "reserved",
                )
                .with_for_update()
            )
            if row is None:
                raise ValueError("openai_hold_missing")
            if amount is not None and amount > row.reserved_microusd:
                row.state = "unknown"
                row.error_code = "openai_price_overflow"
            else:
                row.state = state
                row.settled_microusd = amount
                if state == "unknown":
                    row.error_code = "openai_outcome_unknown"
            row.updated_at = datetime.now(UTC)
            if state == "settled":
                row.period_key = row.updated_at.strftime("%Y-%m")
        if amount is not None and amount > row.reserved_microusd:
            raise ValueError("openai_price_overflow")


async def budget_totals(session: AsyncSession, workspace_id: UUID, period: str) -> dict[str, int]:
    base = and_(Hold.workspace_id == workspace_id, Hold.scope_kind == _SCOPE)
    first = select(func.min(Hold.created_at)).where(base).scalar_subquery()
    # Pre-rollout receipts lack token splits. Hold the worst input-rate ratio,
    # never rewrite the ledger or label the buffer a provider charge.
    old = int(
        await session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (Hold.state == "settled", Hold.settled_microusd),
                            else_=Hold.reserved_microusd,
                        )
                    ),
                    0,
                )
            ).where(
                Hold.workspace_id == workspace_id,
                Hold.scope_kind != _SCOPE,
                Hold.operation.in_(("transcription", "model_response")),
                Hold.period_key == period,
                Hold.state.in_(("unknown", "settled")),
                or_(first.is_(None), Hold.updated_at < first),
            )
        )
        or 0
    )
    buffer = (old * 12 + 4) // 5
    totals = dict.fromkeys(CAPS, 0)
    totals["speech"] = buffer
    settled = pending = overflow = 0
    rows = (
        await session.execute(
            select(
                Hold.scope_ref,
                Hold.state,
                func.sum(Hold.settled_microusd),
                func.sum(Hold.reserved_microusd),
                func.count().filter(Hold.error_code == "openai_price_overflow"),
            )
            .where(base, or_(Hold.period_key == period, Hold.state.in_(("reserved", "unknown"))))
            .group_by(Hold.scope_ref, Hold.state)
        )
    ).all()
    for bucket, state, actual, reserved, errors in rows:
        overflow += int(errors)
        if state == "settled":
            settled += int(actual)
            totals[bucket] += int(actual)
        elif state in ("unknown", "reserved"):
            pending += int(reserved)
            totals[bucket] += int(reserved)
    return {
        **totals,
        "held_microusd": buffer + settled + pending,
        "legacy_buffer_microusd": buffer,
        "project_settled_microusd": settled,
        "pending_microusd": pending,
        "overflow_count": overflow,
        "stop_microusd": STOP,
        "hard_limit_microusd": HARD,
    }


_runtime: ProjectBudget | None = None


def bind_project_budget(runtime: ProjectBudget | None) -> None:
    global _runtime
    _runtime = runtime


def production_guarded() -> bool:
    return _runtime is not None or os.getenv("GATE_ENV", "").lower() == "production"


def denied() -> TranscriptionProviderError:
    return TranscriptionProviderError("openai_project_budget_denied", outcome_unknown=False)


async def metered_part(
    model: str, call: Callable[[], Awaitable[ProviderTranscript]], *, bucket: str = "speech"
) -> ProviderTranscript:
    budget = _runtime
    if budget is None:
        if production_guarded():
            raise denied()
        return await call()
    try:
        key = await budget.reserve(model, bucket)
    except Exception:
        raise denied() from None
    try:
        result = await call()
    except TranscriptionProviderError as exc:
        try:
            await budget.finish(key, "unknown" if exc.outcome_unknown else "released")
        except Exception:
            _LOG.error("openai_project_hold_unresolved")
        if exc.code == "openai_transcription_quota_unavailable":
            _LOG.warning("openai_project_quota_unavailable")
            if exc.exhausted_credit and budget.alarm_bot is not None:
                try:
                    await notify(budget.sessions, budget.workspace, key, budget.alarm_bot)
                except Exception:
                    _LOG.warning("openai_owner_alert_unconfirmed")
        raise
    try:
        await budget.finish(key, "settled", result.actual_microusd)
    except Exception:
        raise TranscriptionProviderError(
            "openai_project_settlement_unknown", outcome_unknown=True
        ) from None
    return result
