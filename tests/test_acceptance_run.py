"""One private budget and notice. No message goes to an external transport."""

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from app.application.acceptance_plan import NOTICE, AdmissionDenied, digest
from app.application.acceptance_trial import synthetic_text
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_owner as owner
from app.infrastructure import acceptance_run as run
from app.models.domain import AuditLog, TelegramBusinessConnection, TelegramReceipt
from sqlalchemy import select, update

from test_acceptance_ledger import PRINCIPAL, trial  # noqa: F401


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def store_command(session, rid, payload, text):
    now = datetime.now(UTC)
    command = {**payload["message"], "date": int(now.timestamp()), "text": text}
    await session.execute(
        update(TelegramReceipt)
        .where(TelegramReceipt.id == rid)
        .values(
            payload={**payload, "message": command},
            received_at=now,
        )
    )


@pytest.fixture
async def previews(trial, monkeypatch):  # noqa: F811
    sessions, old, rid, payload = trial
    snapshots = {
        a.draft: replace(
            a,
            context=digest(a.context),
            payload_sha256=hashlib.sha256(synthetic_text(run.TASK, i).encode()).hexdigest(),
        )
        for i, a in enumerate(old.actions, 1)
    }

    async def snapshot(_session, key):
        return snapshots[key]

    monkeypatch.setattr(owner, "snapshot_text", snapshot)
    async with sessions.begin() as s:
        execution, preview = await run.prepare(s, PRINCIPAL, tuple(snapshots))
        other, _ = await run.prepare(s, PRINCIPAL, tuple(snapshots))
        assert other.plan.worker != execution.plan.worker
        assert NOTICE in preview and execution.proof.hex() not in preview
        assert execution.proof.hex() not in repr(execution)
        assert execution.plan.notice_owner_sha256 == digest(10101)
        await store_command(s, rid, payload, "/gate_test " + execution.plan.fingerprint())
    return sessions, execution, other, rid, payload, snapshots


@pytest.mark.anyio
async def test_single_budget_across_sessions_and_one_unknown_notice(previews):
    sessions, execution, other, rid, _, snapshots = previews
    plan = execution.plan
    with pytest.raises(AdmissionDenied):
        async with sessions.begin() as s:
            await run.approve(s, rid, other.plan.fingerprint())
    async with sessions.begin() as s:
        await run.approve(s, rid, plan.fingerprint())
    with pytest.raises(AdmissionDenied, match="already_decided"):
        async with sessions.begin() as s:
            await run.prepare(s, PRINCIPAL, tuple(snapshots))
    with pytest.raises(AdmissionDenied, match="execution_changed"):
        replace(execution, proof=other.proof).check(PRINCIPAL)
    for action in plan.actions:
        with pytest.raises(AdmissionDenied, match="not_complete"):
            async with sessions.begin() as s:
                await run.reserve_notice(s, execution, PRINCIPAL)
        async with sessions.begin() as s:
            token = await ledger.reserve(s, plan, PRINCIPAL, execution.proof, action)
        async with sessions.begin() as s:
            await ledger.settle(s, token, "sent")

    async def worker():
        try:
            async with sessions.begin() as s:
                return await run.reserve_notice(s, execution, PRINCIPAL)
        except AdmissionDenied as exc:
            assert str(exc) == "notice_consumed"
            return None

    winners = [v for v in await asyncio.gather(worker(), worker()) if v]
    assert len(winners) == 1
    token = winners[0]
    assert token.owner == 10101
    good = {"message_id": 45, "text": NOTICE, "chat": {"type": "private", "id": token.owner}}
    assert token.confirmed({"ok": True, "result": good})
    for change in (
        {"message_id": True},
        {"text": "other"},
        {"chat": {"id": 10101}},
        {"chat": {"id": 40404, "type": "private"}},
        {"business_connection_id": "unexpected"},
    ):
        assert not token.confirmed({"ok": True, "result": {**good, **change}})
    async with sessions.begin() as s:
        await run.settle_notice(s, token, None)
    with pytest.raises(AdmissionDenied, match="settlement_conflict"):
        async with sessions.begin() as s:
            await run.settle_notice(s, token, {"ok": True, "result": good})
    assert await worker() is None
    async with sessions.begin() as s:
        rows = (await s.scalars(select(AuditLog))).all()
        data = json.dumps([row.metadata_ for row in rows])
        assert all(term not in data for term in (execution.proof.hex(), "synthetic", NOTICE))
        assert sum(row.action.endswith(".notice_unknown") for row in rows) == 1


@pytest.mark.anyio
async def test_mutation_and_stop_without_business(previews):
    sessions, execution, _, rid, payload, snapshots = previews
    a = execution.plan.actions[0]
    snapshots[a.draft] = replace(a, context=digest("changed"))
    with pytest.raises(AdmissionDenied, match="proposal_changed"):
        async with sessions.begin() as s:
            await run.approve(s, rid, execution.plan.fingerprint())
    async with sessions.begin() as s:
        await s.execute(update(TelegramBusinessConnection).values(is_enabled=False))
        await store_command(s, rid, payload, "/gate_test_stop " + str(run.TASK))
    async with sessions.begin() as s:
        await run.stop(s, rid)
    with pytest.raises(AdmissionDenied, match="already_decided"):
        async with sessions.begin() as s:
            await run.approve(s, rid, execution.plan.fingerprint())
