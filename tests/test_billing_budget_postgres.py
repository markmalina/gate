"""PostgreSQL concurrency proof for the provider-neutral hard budget."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.application.billing import (
    BillingDomainError,
    BillingProduct,
    BudgetReservationState,
    ReserveBudgetCommand,
    UsageAttribution,
    UsageOperation,
    UsageUnit,
)
from app.infrastructure.billing_budget import SqlBillingBudgetService
from app.models.billing import (
    BillingBudgetReservationModel,
    BillingEntitlementModel,
    BillingLedgerEntryModel,
    BillingUsageEventModel,
)
from app.models.canonical import Workspace
from app.models.domain import Base
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

NOW = datetime(2026, 7, 17, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def postgres_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required for PostgreSQL billing tests")

    schema = f"billing_budget_test_{uuid4().hex}"
    admin_engine = create_async_engine(database_url)
    async with admin_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        database_url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin_engine.dispose()


def attribution() -> UsageAttribution:
    return UsageAttribution(
        workspace_key="mark-personal",
        product=BillingProduct.ALPHA,
        scope_kind="installation",
        scope_ref="opaque-alpha-installation",
    )


def command(key: str, amount: int) -> ReserveBudgetCommand:
    return ReserveBudgetCommand(
        reservation_key=key,
        attribution=attribution(),
        operation=UsageOperation.MODEL_RESPONSE,
        requested_microusd=amount,
        occurred_at=NOW,
    )


async def seed_budget(
    sessions: async_sessionmaker[AsyncSession],
    *,
    hard_limit_microusd: int = 50_000_000,
) -> None:
    workspace_id = uuid4()
    async with sessions() as session, session.begin():
        session.add(
            Workspace(
                id=workspace_id,
                key="mark-personal",
                display_name="Mark",
                is_active=True,
            )
        )
        await session.flush()
        session.add(
            BillingEntitlementModel(
                workspace_id=workspace_id,
                entitlement_key="alpha-test-budget",
                product=BillingProduct.ALPHA.value,
                scope_kind="installation",
                scope_ref="opaque-alpha-installation",
                plan_key="alpha-test",
                state="active",
                valid_from=NOW,
                valid_until=None,
                hard_limit_microusd=hard_limit_microusd,
            )
        )


@pytest.mark.anyio
async def test_concurrent_reservations_cannot_jointly_exceed_hard_limit() -> None:
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        first = SqlBillingBudgetService(sessions)
        second = SqlBillingBudgetService(sessions)

        results = await asyncio.gather(
            first.reserve(command("reservation-a", 30_000_000), period_key="2026-07"),
            second.reserve(command("reservation-b", 30_000_000), period_key="2026-07"),
        )

        assert sum(result.allowed for result in results) == 1
        assert {result.reason_code for result in results} == {
            "billing_reserved",
            "billing_hard_limit_exceeded",
        }


@pytest.mark.anyio
async def test_exact_reservation_replay_is_idempotent() -> None:
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        service = SqlBillingBudgetService(sessions)
        request = command("reservation-replay", 10_000_000)

        first = await service.reserve(request, period_key="2026-07")
        replay = await service.reserve(request, period_key="2026-07")

        assert first.allowed is True
        assert replay.allowed is False
        assert replay.reason_code == "billing_reservation_replayed"
        assert replay.reservation is None


@pytest.mark.anyio
async def test_reservation_key_reuse_with_new_amount_fails_closed() -> None:
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        service = SqlBillingBudgetService(sessions)
        await service.reserve(
            command("reservation-conflict", 10_000_000),
            period_key="2026-07",
        )

        with pytest.raises(
            BillingDomainError,
            match="billing_reservation_key_reused",
        ):
            await service.reserve(
                command("reservation-conflict", 11_000_000),
                period_key="2026-07",
            )


@pytest.mark.anyio
async def test_settlement_persists_matching_usage_and_cost_ledger() -> None:
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        service = SqlBillingBudgetService(sessions)
        admission = await service.reserve(
            command("reservation-settle", 10_000),
            period_key="2026-07",
        )
        assert admission.reservation is not None

        await service.settle(
            admission.reservation,
            actual_microusd=1_100,
            quantity=820,
            unit=UsageUnit.TOKENS,
            provider_operation_ref="provider-request-1",
            occurred_at=NOW,
        )

        async with sessions() as session:
            reservation = await session.scalar(
                select(BillingBudgetReservationModel).where(
                    BillingBudgetReservationModel.reservation_key
                    == "reservation-settle"
                )
            )
            usage = await session.scalar(select(BillingUsageEventModel))
            ledger = await session.scalar(select(BillingLedgerEntryModel))

        assert reservation is not None
        assert reservation.state == BudgetReservationState.SETTLED.value
        assert reservation.settled_microusd == 1_100
        assert usage is not None
        assert usage.quantity == 820
        assert usage.unit == UsageUnit.TOKENS.value
        assert usage.cost_microusd == 1_100
        assert usage.provider_operation_ref == "provider-request-1"
        assert ledger is not None
        assert ledger.amount_microusd == 1_100
        assert ledger.source_event_key == usage.event_key


@pytest.mark.anyio
async def test_settlement_above_reservation_is_persisted_unknown() -> None:
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        service = SqlBillingBudgetService(sessions)
        admission = await service.reserve(
            command("reservation-overflow", 1_000),
            period_key="2026-07",
        )
        assert admission.reservation is not None

        with pytest.raises(
            BillingDomainError,
            match="billing_settlement_exceeds_reservation",
        ):
            await service.settle(
                admission.reservation,
                actual_microusd=1_001,
                quantity=820,
                unit=UsageUnit.TOKENS,
                provider_operation_ref="provider-request-overflow",
                occurred_at=NOW,
            )

        async with sessions() as session:
            reservation = await session.scalar(
                select(BillingBudgetReservationModel).where(
                    BillingBudgetReservationModel.reservation_key
                    == "reservation-overflow"
                )
            )
            usage_rows = await session.scalars(select(BillingUsageEventModel))
            usage_count = len(usage_rows.all())

        assert reservation is not None
        assert reservation.state == BudgetReservationState.UNKNOWN.value
        assert reservation.error_code == "billing_settlement_exceeds_reservation"
        assert usage_count == 0


@pytest.mark.anyio
async def test_project_parts_contend_and_unknown_survives_rollover(monkeypatch):
    from app.application.telegram_voice_transcription import TranscriptionProviderError
    from app.infrastructure import openai_project_budget as wallet

    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        budget = wallet.ProjectBudget(sessions, "mark-personal")
        monkeypatch.setattr(wallet, "STOP", 58_000)
        model = "gpt-4o-mini-transcribe"
        results = await asyncio.gather(
            budget.reserve(model, "speech"), budget.reserve(model, "archive"),
            return_exceptions=True,
        )
        assert sum(isinstance(item, TranscriptionProviderError) for item in results) == 1
        key = next(item for item in results if not isinstance(item, Exception))
        await budget.finish(key, "released")
        key = await budget.reserve(model, "speech")
        await budget.finish(key, "unknown")
        async with sessions() as session:
            workspace_id = await session.scalar(select(Workspace.id))
            totals = await wallet.budget_totals(session, workspace_id, "2099-12")
            assert totals["pending_microusd"] == 58_000
        with pytest.raises(TranscriptionProviderError):
            await budget.reserve(model, "speech")
        with pytest.raises(ValueError):
            await budget.finish(key, "released")


def test_archive_inventory_excludes_replays_and_unknowns():
    from app.infrastructure.openai_report import inventory

    error = "openai_transcription_quota_unavailable"
    rows = [("rejected", error, 181, str(i)) for i in range(120)]
    result = inventory([*rows, rows[0], ("unknown", error, 23, "ambiguous"),
                        ("rejected", error, None, "missing"),
                        ("rejected", "telegram_voice_no_speech", 12, "empty")])
    assert result == {
        "candidates": 120, "seconds": 21720, "parts": 240, "estimated_microusd": 1086000,
        "initial_reservations_microusd": 2172000, "unknown": 1, "no_speech": 1,
        "other": 0, "duplicates": 1, "unmeasured": 1,
    }


@pytest.mark.anyio
async def test_production_meter_before_http_and_preserves_ledger(monkeypatch):
    from app.application.telegram_voice_transcription import (
        ProviderTranscript,
        TranscriptionProviderError,
    )
    from app.infrastructure import openai_project_budget as wallet
    from app.infrastructure.openai_report import openai_report

    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        budget = wallet.ProjectBudget(sessions, "mark-personal")
        monkeypatch.setattr(wallet, "_runtime", budget)
        model = "gpt-4o-mini-transcribe"
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            async with sessions() as session:
                report = await openai_report(session, "mark-personal", "synthetic")
                assert report["wallet"]["pending_microusd"] == 58_000
            return ProviderTranscript(text="synthetic", provider_operation_ref=None,
                                      billed_quantity=5, actual_microusd=15)

        await wallet.metered_part(model, send, bucket="archive")
        monkeypatch.setitem(wallet.CAPS, "archive", 58_014)
        with pytest.raises(TranscriptionProviderError):
            await wallet.metered_part(model, send, bucket="archive")
        with pytest.raises(TranscriptionProviderError):
            await wallet.metered_part("unpriced", send)
        assert calls == 1
        async with sessions() as session:
            report = await openai_report(session, "mark-personal", "synthetic")
            assert report["wallet"]["archive"] == report["wallet"]["held_microusd"] == 15
            assert await session.scalar(select(BillingLedgerEntryModel.id)) is None
