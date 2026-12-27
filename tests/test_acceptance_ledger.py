"""Owner-only business trial. Two SQL callers, no Telegram transport or credentials."""

import asyncio
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.application.acceptance_plan import (
    AcceptancePlan,
    AdmissionDenied,
    digest,
    executor,
)
from app.application.acceptance_plan import (
    TestAction as Action,
)
from app.infrastructure.acceptance_ledger import activate, reserve, revoke, settle
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    AuditLog,
    TelegramBusinessConnection,
    TelegramReceipt,
)
from sqlalchemy import select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from test_owner_reply_readiness import _database, _principal, _seed


@pytest.fixture
def anyio_backend():
    return "asyncio"


KEY = b"synthetic-worker-key".ljust(32, b"-")
PRINCIPAL = replace(
    _principal(),
    auth_method="oauth2",
    oauth_issuer="https://test.invalid",
    oauth_client_id="local",
    scopes=frozenset({"gate:inbox:read", "gate:messages:send"}),
)


def plan_for(installation):
    one = Action(
        uuid4(),
        TELEGRAM_MARK_RU_ACCOUNT_ID,
        DEFAULT_PROJECT_ID,
        20202,
        "synthetic-owner-ru-connection",
        "dialog-v1",
        digest("synthetic message"),
    )
    two = replace(
        one,
        draft=uuid4(),
        sender=TELEGRAM_MARK_BY_ACCOUNT_ID,
        recipient=10101,
        connection="synthetic-owner-by-connection",
        context="dialog-v2",
    )
    return AcceptancePlan(
        installation,
        uuid4(),
        executor(PRINCIPAL, KEY),
        (one, two),
        int(datetime.now(UTC).timestamp()) + 600,
    )


def test_bounds():
    plan = plan_for(uuid4())
    one, two = plan.actions
    assert replace(plan, actions=(two, one)).fingerprint() != plan.fingerprint()
    for change in (
        (),
        (one, one),
        tuple(replace(one, draft=uuid4()) for _ in range(9)),
        (replace(one, operation="forward"),),
        (replace(one, cost_micros=True),),
        (replace(one, cost_micros=1),),
        (replace(one, recipient=-1),),
    ):
        with pytest.raises(AdmissionDenied):
            replace(plan, actions=change).fingerprint()
    with pytest.raises(AdmissionDenied):
        executor(replace(PRINCIPAL, auth_method="bearer"), KEY)


@pytest.fixture
async def trial():
    url = os.environ.get("DATABASE_URL")
    if not url:
        if os.environ.get("GATE_ENV") == "ci":
            pytest.fail("missing isolated PostgreSQL")
        pytest.skip("local PostgreSQL required")
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.host in {"localhost", "127.0.0.1", "::1"} and not parsed.query
    async with _database("postgres") as session:
        sessions = async_sessionmaker(session.bind, expire_on_commit=False)
        seed = await _seed(session, backend="postgres")
        async with session.begin():
            plan = plan_for(seed["connector"])
            now = datetime.now(UTC)
            await session.execute(update(Account).values(owner="mark-personal"))
            payload = {
                "update_id": 777,
                "message": {
                    "message_id": 88,
                    "date": int(now.timestamp()),
                    "chat": {"type": "private", "id": 10101},
                    "from": {"id": 10101, "is_bot": False},
                    "text": "/gate_test " + plan.fingerprint(),
                },
            }
            await session.execute(
                update(TelegramReceipt)
                .where(TelegramReceipt.id == seed["receipt"])
                .values(received_at=now, payload=payload)
            )
        yield sessions, plan, seed["receipt"], payload


@pytest.mark.anyio
async def test_trial_race_and_replay(trial):
    sessions, plan, rid, _ = trial
    one, two = plan.actions
    async with sessions.begin() as s:
        await activate(s, plan, rid)
    with pytest.raises(AdmissionDenied):
        async with sessions.begin() as s:
            await activate(s, plan, rid)
    effects = []

    async def dispatch():
        try:
            async with sessions.begin() as s:
                token = await reserve(s, plan, PRINCIPAL, KEY, one)
        except AdmissionDenied:
            return False
        effects.append(token)
        return True

    assert sorted(await asyncio.gather(dispatch(), dispatch())) == [False, True]
    assert len(effects) == 1
    # A restarted worker cannot repeat or skip an uncertain step.
    for action in (one, two):
        with pytest.raises(AdmissionDenied, match="unresolved"):
            async with sessions.begin() as s:
                await reserve(s, plan, PRINCIPAL, KEY, action)
    async with sessions.begin() as s:
        await settle(s, effects[0], "sent")
    assert not await dispatch()
    async with sessions.begin() as s:
        last = await reserve(s, plan, PRINCIPAL, KEY, two)
    async with sessions.begin() as s:
        await settle(s, last, "sent")
    with pytest.raises(AdmissionDenied, match="spent"):
        async with sessions.begin() as s:
            await reserve(s, plan, PRINCIPAL, KEY, two)
    async with sessions.begin() as s:
        events = (await s.scalars(select(AuditLog))).all()
        assert sum(e.action.endswith(".reserved") for e in events) == 2
        data = json.dumps([e.metadata_ for e in events])
        assert all(x not in data for x in ("synthetic", KEY.hex(), one.connection, one.context))


@pytest.mark.anyio
async def test_changed_authority_and_revocation(trial):
    sessions, plan, rid, _ = trial
    one, two = plan.actions
    async with sessions.begin() as s:
        await activate(s, plan, rid)
    for proposal, actor, key, step in (
        (replace(plan, task=uuid4()), PRINCIPAL, KEY, one),
        (replace(plan, expires=plan.expires + 1), PRINCIPAL, KEY, one),
        (plan, replace(PRINCIPAL, oauth_client_id="different"), KEY, one),
        (plan, replace(PRINCIPAL, subject="different"), KEY, one),
        (plan, PRINCIPAL, b"x" * 32, one),
        (plan, PRINCIPAL, KEY, two),
        *(
            (plan, PRINCIPAL, KEY, replace(one, **c))
            for c in [
                {"context": "new"},
                {"payload_sha256": digest("new")},
                {"recipient": 40004},
                {"draft": uuid4()},
                {"sender": two.sender},
                {"project": uuid4()},
                {"connection": "different"},
            ]
        ),
    ):
        with pytest.raises(AdmissionDenied):
            async with sessions.begin() as s:
                await reserve(s, proposal, actor, key, step)
    async with sessions.begin() as s:
        await s.execute(update(TelegramBusinessConnection).values(rights={"can_reply": False}))
    with pytest.raises(AdmissionDenied, match="pair"):
        async with sessions.begin() as s:
            await reserve(s, plan, PRINCIPAL, KEY, one)
    async with sessions.begin() as s:
        await revoke(s, plan.task)
    with pytest.raises(AdmissionDenied, match="revoked"):
        async with sessions.begin() as s:
            await reserve(s, plan, PRINCIPAL, KEY, one)


@pytest.mark.anyio
async def test_approval_is_independent_and_exact(trial):
    sessions, plan, rid, payload = trial
    for changes in (
        {"forward_date": 1},
        {"from": {"id": 90001, "is_bot": False}},
        {"text": "confirmed=true"},
        {"date": 0},
        {"edit_date": 1},
    ):
        async with sessions.begin() as s:
            await s.execute(
                update(TelegramReceipt)
                .where(TelegramReceipt.id == rid)
                .values(payload={**payload, "message": {**payload["message"], **changes}})
            )
        with pytest.raises(AdmissionDenied):
            async with sessions.begin() as s:
                await activate(s, plan, rid)
    async with sessions.begin() as s:
        await s.execute(
            update(TelegramReceipt).where(TelegramReceipt.id == rid).values(payload=payload)
        )
        await revoke(s, plan.task)
    with pytest.raises(AdmissionDenied):
        async with sessions.begin() as s:
            await activate(s, plan, rid)


@pytest.mark.anyio
async def test_stop_and_first_activation_are_serialized(trial):
    sessions, plan, rid, _ = trial

    async def start():
        try:
            async with sessions.begin() as s:
                await activate(s, plan, rid)
        except AdmissionDenied as exc:
            assert str(exc) == "already_decided"

    async def stop():
        async with sessions.begin() as s:
            await revoke(s, plan.task)

    await asyncio.gather(start(), stop(), stop())
    with pytest.raises(AdmissionDenied, match="revoked|approval_unavailable"):
        async with sessions.begin() as s:
            await reserve(s, plan, PRINCIPAL, KEY, plan.actions[0])


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["unknown", "rejected"])
async def test_uncertain_or_failed_stops_the_whole_plan(trial, outcome):
    sessions, plan, rid, _ = trial
    async with sessions.begin() as s:
        await activate(s, plan, rid)
    async with sessions.begin() as s:
        token = await reserve(s, plan, PRINCIPAL, KEY, plan.actions[0])
    async with sessions.begin() as s:
        await settle(s, token, outcome)
    async with sessions.begin() as s:
        await settle(s, token, outcome)
    with pytest.raises(AdmissionDenied, match="settlement_conflict"):
        async with sessions.begin() as s:
            await settle(s, token, "sent")
    for step in plan.actions:
        with pytest.raises(AdmissionDenied, match="unresolved"):
            async with sessions.begin() as s:
                await reserve(s, plan, PRINCIPAL, KEY, step)


@pytest.mark.anyio
async def test_expiry_after_activation(trial):
    sessions, plan, rid, payload = trial
    now = int(datetime.now(UTC).timestamp())
    expired = replace(plan, expires=now - 1)
    too_long = replace(plan, expires=payload["message"]["date"] + 1801)
    for proposal in (expired, too_long):
        modified = {
            **payload,
            "message": {**payload["message"], "text": "/gate_test " + proposal.fingerprint()},
        }
        async with sessions.begin() as s:
            await s.execute(
                update(TelegramReceipt).where(TelegramReceipt.id == rid).values(payload=modified)
            )
        with pytest.raises(AdmissionDenied, match="approval_invalid"):
            async with sessions.begin() as s:
                await activate(s, proposal, rid)
    async with sessions.begin() as s:
        await s.execute(
            update(TelegramReceipt).where(TelegramReceipt.id == rid).values(payload=payload)
        )
        await activate(s, plan, rid)
    # Force the DB clock observation to the exact deadline without sleeping.
    from unittest.mock import patch

    from app.infrastructure import acceptance_ledger as ledger
    from sqlalchemy import literal

    with patch.object(ledger, "func") as clock:
        clock.clock_timestamp.return_value = literal(datetime.fromtimestamp(plan.expires, UTC))
        with pytest.raises(AdmissionDenied, match="expired"):
            async with sessions.begin() as s:
                await reserve(s, plan, PRINCIPAL, KEY, plan.actions[0])
