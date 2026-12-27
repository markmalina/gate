"""E4/T19. Project-wallet boundaries with PostgreSQL locks and a local HTTP transport."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from app.application.telegram_voice_transcription import NormalizedVoice, TranscriptionProviderError
from app.infrastructure import openai_project_budget as wallet
from app.infrastructure import openai_report as reports
from app.infrastructure.openai_transcription import (
    OpenAITranscriptionClient,
    OpenAITranscriptionConfig,
)
from app.infrastructure.transcription_pricing import token_cost_microusd
from app.models.billing import BillingBudgetReservationModel as Hold
from app.models.canonical import Workspace
from sqlalchemy import event, select, text

from test_billing_budget_postgres import postgres_sessions

pytestmark = pytest.mark.anyio
MODEL = "gpt-4o-mini-transcribe"
AMOUNT = token_cost_microusd(MODEL, input_tokens=16_000, output_tokens=2_000, details=None)
END = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
NEXT = END + timedelta(seconds=2)


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
async def database(anyio_backend):
    async with postgres_sessions() as sessions:
        yield sessions


@pytest.fixture
async def project(database, monkeypatch):
    class Clock(datetime):
        instant = END

        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return cls.instant

    monkeypatch.setattr(wallet, "datetime", Clock)
    monkeypatch.setattr(reports, "datetime", Clock)
    wid = uuid4()
    key = f"synthetic-{wid.hex}"
    async with database.begin() as s:
        s.add(Workspace(id=wid, key=key, display_name="fixture", is_active=True))
    budget = wallet.ProjectBudget(database, key)
    monkeypatch.setattr(wallet, "_runtime", budget)
    return budget, wid, Clock


async def balances(budget, wid, period):
    async with budget.sessions() as s:
        return await wallet.budget_totals(s, wid, period)


async def entries(budget, wid):
    async with budget.sessions() as s:
        return list(
            await s.scalars(select(Hold).where(Hold.workspace_id == wid).order_by(Hold.created_at))
        )


async def transcribe(handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="synthetic", enabled=True), http=http
        )
        return await adapter.transcribe(
            NormalizedVoice(b"fixture", "fixture.wav", "audio/wav"), language="ru"
        )


async def test_new_year_reserve_dispatch_usage_settlement_and_reconciliation(project):
    budget, wid, clock = project
    # Two pre-existing unknown outcomes, never replayed or reassigned.
    clock.instant = END - timedelta(days=35)
    for _ in range(2):
        await budget.finish(await budget.reserve(MODEL, "speech"), "unknown")
    clock.instant = END
    requests = []

    async def handler(request):
        requests.append(request.url.path)
        before = await balances(budget, wid, "2026-12")
        assert before["pending_microusd"] == 3 * AMOUNT
        clock.instant = NEXT
        assert (await balances(budget, wid, "2027-01"))["pending_microusd"] == 3 * AMOUNT
        return httpx.Response(
            200,
            json={
                "text": "fixture",
                "usage": {
                    "type": "tokens",
                    "input_tokens": 800,
                    "output_tokens": 20,
                    "total_tokens": 820,
                },
            },
        )

    result = await transcribe(handler)
    assert requests == ["/v1/audio/transcriptions"]
    assert result.actual_microusd == 2500
    data = await entries(budget, wid)
    assert [(x.period_key, x.state) for x in data] == [("2026-11", "unknown")] * 2 + [
        ("2027-01", "settled")
    ]
    row = data[-1]
    assert (row.created_at, row.updated_at, row.settled_microusd) == (END, NEXT, 2500)
    with pytest.raises(ValueError, match="openai_hold_missing"):
        await budget.finish(row.id, "released")
    async with budget.sessions() as s:
        report = await reports.openai_report(s, budget.workspace, "fixture")
    totals = report["wallet"]
    assert totals["pending_microusd"] == 2 * AMOUNT
    assert totals["project_settled_microusd"] == 2500
    assert totals["held_microusd"] == 2 * AMOUNT + 2500
    assert totals["legacy_buffer_microusd"] == 0
    # Existing UTC dispatch-day report differs from the settlement-month wallet.
    assert report["daily"]["2026-12-31"] == 2500 and report["daily"]["2027-01-01"] == 0
    assert (await balances(budget, wid, "2026-12"))["project_settled_microusd"] == 0


@pytest.mark.parametrize("kind", ["speech", "archive", "other", "STOP"])
async def test_two_real_waiters_one_remaining_reservation(project, kind):
    budget, wid, clock = project
    shared = kind == "STOP"
    bucket = "archive" if shared else kind
    # Historical exposure above one category exposes STOP independently of the next category.
    amount = (wallet.STOP if shared else wallet.CAPS[kind]) - AMOUNT
    async with budget.sessions.begin() as s:
        s.add(
            Hold(
                workspace_id=wid,
                reservation_key="prior",
                product="gate",
                scope_kind="openai_project",
                scope_ref="other" if shared else kind,
                operation="transcription",
                period_key="2026-11",
                reserved_microusd=amount,
                state="unknown",
                error_code="openai_outcome_unknown",
                created_at=END - timedelta(days=35),
                updated_at=END - timedelta(days=35),
            )
        )
    pids = set()
    engine = budget.sessions.kw["bind"].sync_engine

    def waiting(conn, cursor, statement, *args):
        if "FROM workspaces" in statement and "FOR UPDATE" in statement:
            pids.add(conn.connection.driver_connection.get_server_pid())

    async with budget.sessions.begin() as s:
        await s.scalar(select(Workspace.id).where(Workspace.id == wid).with_for_update())
        event.listen(engine, "before_cursor_execute", waiting)
        try:
            tasks = [asyncio.create_task(budget.reserve(MODEL, bucket)) for _ in range(2)]
            for _ in range(250):
                if len(pids) == 2:
                    counts = [
                        await s.scalar(
                            text("select cardinality(pg_blocking_pids(:pid))"), {"pid": pid}
                        )
                        for pid in pids
                    ]
                    if min(counts) > 0:
                        break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("both competing sessions must wait for the account lock")
        finally:
            event.remove(engine, "before_cursor_execute", waiting)
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)
    assert sum(isinstance(v, UUID) for v in results) == 1
    assert (
        sum(isinstance(v, TranscriptionProviderError) and not v.outcome_unknown for v in results)
        == 1
    )
    assert (await balances(budget, wid, "2026-12"))["held_microusd"] == amount + AMOUNT
    key = next(v for v in results if isinstance(v, UUID))
    race = await asyncio.gather(
        budget.finish(key, "released"), budget.finish(key, "released"), return_exceptions=True
    )
    assert race.count(None) == 1 and sum(isinstance(v, ValueError) for v in race) == 1
    assert (await balances(budget, wid, "2026-12"))["held_microusd"] == amount


@pytest.mark.parametrize(
    ("mode", "terminal"),
    [
        ("insufficient_quota", "released"),
        ("rate_limit_exceeded", "released"),
        ("timeout", "unknown"),
        ("incomplete", "unknown"),
    ],
)
async def test_failure_after_dispatch_retains_only_unknown(project, mode, terminal):
    budget, wid, clock = project
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        clock.instant = NEXT
        if mode == "timeout":
            raise httpx.ReadTimeout("fixture")
        if mode == "incomplete":
            return httpx.Response(
                200, json={"text": "fixture", "usage": {"type": "tokens", "input_tokens": 100}}
            )
        return httpx.Response(429, json={"error": {"code": mode}})

    with pytest.raises(TranscriptionProviderError) as caught:
        await transcribe(handler)
    assert len(calls) == 1 and caught.value.outcome_unknown == (terminal == "unknown")
    (row,) = await entries(budget, wid)
    assert (row.state, row.period_key, row.settled_microusd) == (terminal, "2026-12", None)
    assert (await balances(budget, wid, "2027-01"))["held_microusd"] == (
        AMOUNT if terminal == "unknown" else 0
    )


async def test_reservation_commit_error_never_dispatches(project, monkeypatch):
    budget, wid, _ = project
    dispatched = []

    async def handler(request):
        dispatched.append(request.url.path)
        raise AssertionError

    @event.listens_for(budget.sessions.kw["bind"].sync_engine, "commit", once=True)
    def stop_before_commit(conn):
        raise RuntimeError("fixture")

    with pytest.raises(TranscriptionProviderError, match="openai_project_budget_denied"):
        await transcribe(handler)
    assert not dispatched and not await entries(budget, wid)


async def test_overflow_preserves_unknown_and_blocks_future_month(project):
    budget, wid, clock = project
    key = await budget.reserve(MODEL, "speech")
    clock.instant = NEXT
    with pytest.raises(ValueError, match="openai_price_overflow"):
        await budget.finish(key, "settled", AMOUNT + 1)
    (row,) = await entries(budget, wid)
    assert row.state == "unknown" and row.settled_microusd is None
    totals = await balances(budget, wid, "2027-01")
    assert totals["pending_microusd"] == AMOUNT and totals["overflow_count"] == 1
    with pytest.raises(TranscriptionProviderError):
        await budget.reserve(MODEL, "other")


@pytest.mark.parametrize(
    ("state", "amount"), [("released", None), ("unknown", None), ("settled", 1200)]
)
async def test_foreign_workspace_cannot_finish_another_project_hold(project, state, amount):
    budget, wid, _ = project
    key = await budget.reserve(MODEL, "speech")
    other = wallet.ProjectBudget(budget.sessions, f"foreign-{wid.hex}")
    async with budget.sessions.begin() as s:
        s.add(Workspace(id=uuid4(), key=other.workspace, display_name="fixture", is_active=True))
    with pytest.raises(ValueError, match="openai_hold_missing"):
        await other.finish(key, state, amount)
    assert (await balances(budget, wid, "2026-12"))["pending_microusd"] == AMOUNT
    await budget.finish(key, "settled", 1200)


async def test_settlement_failure_after_dispatch_retains_exact_reservation(project):
    budget, wid, clock = project
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        clock.instant = NEXT

        @event.listens_for(budget.sessions.kw["bind"].sync_engine, "commit", once=True)
        def stop_before_commit(conn):
            raise RuntimeError("fixture")

        return httpx.Response(
            200,
            json={
                "text": "fixture",
                "usage": {
                    "type": "tokens",
                    "input_tokens": 800,
                    "output_tokens": 20,
                    "total_tokens": 820,
                },
            },
        )

    with pytest.raises(
        TranscriptionProviderError, match="openai_project_settlement_unknown"
    ) as error:
        await transcribe(handler)
    assert len(calls) == 1 and error.value.outcome_unknown
    (row,) = await entries(budget, wid)
    assert (row.state, row.period_key, row.settled_microusd) == ("reserved", "2026-12", None)
    assert (await balances(budget, wid, "2027-01"))["held_microusd"] == AMOUNT


async def test_legacy_provision_and_actual_project_charge_are_distinct(project):
    budget, wid, _ = project
    async with budget.sessions.begin() as s:
        s.add(
            Hold(
                workspace_id=wid,
                reservation_key="prior",
                product="gate",
                scope_kind="legacy",
                scope_ref="prior",
                operation="transcription",
                period_key="2026-12",
                reserved_microusd=1000,
                settled_microusd=501,
                state="settled",
                created_at=END - timedelta(days=1),
                updated_at=END - timedelta(days=1),
            )
        )
    await budget.finish(await budget.reserve(MODEL, "speech"), "settled", 1200)
    totals = await balances(budget, wid, "2026-12")
    assert totals["legacy_buffer_microusd"] == 1203
    assert totals["project_settled_microusd"] == 1200
    assert totals["held_microusd"] == 2403
    assert (await balances(budget, wid, "2027-01"))["held_microusd"] == 0
