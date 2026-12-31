"""One separate D2 run in a throwaway PostgreSQL schema. No live transports."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.application.acceptance_plan import TASK, AdmissionDenied
from app.application.acceptance_trial import synthetic_text
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_followup import CONTROL_TEXT
from app.infrastructure.acceptance_identity import TrialLifetime
from app.infrastructure.acceptance_supervisor import TrialSupervisor
from app.models.domain import AuditLog, Message, ReplyDraft, SendAttempt
from sqlalchemy import select, update

from test_acceptance_entry import settings
from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER, _drafts


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def separate(trial):  # noqa: F811
    factory, ids, ingress = await _drafts(trial, SimpleNamespace(param=2))
    async with factory.begin() as s:
        now = await run._now(s)
        pending, _ = await run.prepare(s, OWNER, ids, review_expiry=now + 3600)
    command = "/gate_test " + pending.plan.fingerprint()
    await ingress(911, command)
    async with factory.begin() as s:
        decision = await ledger._locked(s, TASK)
        assert decision
        previous = decision.metadata_.copy()
        with pytest.raises(AdmissionDenied):
            await run.prepare(s, OWNER, ids, review_expiry=now + 3600)
        # Age only the isolated prior fixture. Preserve the earlier drafts and decision.
        binding = await s.get(AuditLog, ledger._id("binding", TASK))
        binding.metadata_ = {**binding.metadata_, "sent": str(now - 2000)}
        decision.created_at = datetime.fromtimestamp(now - 2000, UTC)
        old = (await s.scalars(select(Message))).one()

        prior = Message(
            id=uuid4(),
            bot_id=old.bot_id,
            account_id=old.account_id,
            project_id=old.project_id,
            direction="inbound",
            source="telegram",
            event_type="business_message",
            chat_id=old.chat_id,
            sender_id=old.sender_id,
            payload={},
            telegram_message_id=73,
            received_at=decision.created_at,
        )
        s.add(prior)
        await s.flush()
        await s.execute(update(ReplyDraft).values(trigger_message_id=prior.id))
        old.received_at = datetime.now(UTC)
        old.text = CONTROL_TEXT
    _, fresh, _ = await _drafts(trial, SimpleNamespace(param=2))
    async with factory.begin() as s:
        for i, key in enumerate(fresh, 1):
            draft = await s.get(ReplyDraft, key)
            draft.draft_text = synthetic_text(run.FOLLOWUP, i)
    return factory, ids, fresh, ingress, now, command, previous


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode",
    ["revoke", "notice", "attempt", "old", "same", "one", "mixed", "content", "open", "corrupt"],
)
async def test_prior_fences(separate, mode):
    factory, ids, fresh, ingress, now, _, _ = separate
    if mode == "revoke":
        await ingress(912, f"/gate_test_stop {TASK}")
    async with factory.begin() as s:
        if mode == "notice":
            s.add(ledger._event(ledger._id("notice", TASK), "notice"))
        if mode == "attempt":
            s.add(ledger._event(ledger._id("attempt", ids[0]), "reserved"))
        if mode == "old":
            await s.execute(
                update(Message).values(received_at=datetime.now(UTC) - timedelta(hours=2))
            )
        if mode == "content":
            await s.execute(update(Message).values(text="another incoming text"))
        if mode == "open":
            binding = await s.get(AuditLog, ledger._id("binding", TASK))
            binding.metadata_ = {**binding.metadata_, "sent": str(now)}
            (await ledger._locked(s, TASK)).created_at = datetime.now(UTC)
        if mode == "corrupt":
            binding = await s.get(AuditLog, ledger._id("binding", TASK))
            binding.metadata_ = {"sent": "0"}
        if mode == "same":
            fresh = ids
        if mode == "one":
            fresh = fresh[:1]
        if mode == "mixed":
            fresh = (fresh[0], ids[1])
        await s.flush()
        with pytest.raises(AdmissionDenied):
            await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["denied", "exception", "stop", "old_stop"])
async def test_separate_preview_race_and_durable_outcome(separate, monkeypatch, mode):
    factory, _, fresh, ingress, now, command, previous = separate
    ready = asyncio.Event()

    async def pause(seconds):
        await ready.wait()

    monkeypatch.setattr("app.infrastructure.acceptance_supervisor._wait", pause)
    auth = AsyncMock(return_value=OWNER)
    telegram = AsyncMock()
    readers = [TrialSupervisor(factory, settings(), telegram) for _ in range(2)]

    async def preview(reader):
        return await reader.preview(fresh, auth, TrialLifetime(now + 3600))

    try:
        results = await asyncio.gather(*(preview(r) for r in readers), return_exceptions=True)
        assert sum(isinstance(item, str) for item in results) == 1, results
        reader = next(r for r in readers if r._pending)
        plan = reader._pending.plan
        assert plan.task == run.FOLLOWUP
        assert await reader.status() == "pending_here"
        await ingress(913, command)
        async with factory.begin() as s:
            assert await ledger._locked(s, run.FOLLOWUP) is None
        if mode.endswith("stop"):
            target = TASK if mode == "old_stop" else run.FOLLOWUP
            await ingress(914, f"/gate_test_stop {target}")
        await ingress(915, "/gate_test " + plan.fingerprint())
        await ingress(916, "/gate_test " + plan.fingerprint())
        if mode == "denied":
            auth.side_effect = AdmissionDenied("scope_denied")
        if mode == "exception":
            auth.side_effect = RuntimeError("PRIVATE_SENTINEL")
        ready.set()
        await asyncio.wait_for(reader._task, 20)
        restored = TrialSupervisor(factory, settings(), telegram)
        expected = {
            "denied": "approved_1_unreserved_scope_denied",
            "exception": "approved_1_unreserved_auth_error",
        }.get(mode, "revoked")
        assert await restored.status() == expected
        auth.side_effect = None
        with pytest.raises(AdmissionDenied):
            await preview(restored)
        async with factory.begin() as s:
            assert (await ledger._locked(s, TASK)).metadata_ == previous
            assert await s.scalar(select(SendAttempt.id)) is None
            assert not any(
                "PRIVATE_SENTINEL" in str(m) for m in await s.scalars(select(AuditLog.metadata_))
            )
        assert not telegram.mock_calls
    finally:
        for reader in readers:
            await reader.stop()


@pytest.mark.anyio
async def test_new_pair_once_and_one_notice(separate):
    from app.application.acceptance_plan import NOTICE
    from app.infrastructure.acceptance_dispatch import dispatch

    from test_acceptance_text import _ack, _probe

    factory, _, fresh, ingress, now, _, previous = separate
    async with factory.begin() as s:
        pending, _ = await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
    await ingress(920, "/gate_test " + pending.plan.fingerprint())
    async with factory.begin() as s:
        decision = await ledger._locked(s, run.FOLLOWUP)
        active = await run.approved_execution(s, pending, decision)

    telegram = AsyncMock()
    seen = []

    async def probe(*, business_connection_id):
        return await _probe(business_connection_id)

    async def deliver(**data):
        seen.append(data["text"])
        result = _ack(data["text"])
        result["result"]["message_id"] += len(seen)
        if data["text"] == NOTICE:
            result["result"] = {
                "chat": {"id": 10101, "type": "private"},
                "message_id": 110,
                "text": NOTICE,
            }
        return result

    telegram.get_business_connection.side_effect = probe
    telegram.send_plain_message.side_effect = deliver

    async def wait(seconds):
        assert seconds == 60
        async with factory.begin() as s:
            await s.execute(
                update(SendAttempt).values(finished_at=datetime.now(UTC) - timedelta(seconds=61))
            )

    async def send():
        return await dispatch(
            factory,
            active,
            settings(),
            telegram,
            authenticate=AsyncMock(return_value=OWNER),
            wait=wait,
        )

    assert await send() == "sent", seen
    assert await send() == "blocked"
    assert seen == [synthetic_text(run.FOLLOWUP, i) for i in [1, 2]] + [NOTICE]
    assert await TrialSupervisor(factory, settings(), telegram).status() == "notice_confirmed"
    async with factory.begin() as s:
        assert (await ledger._locked(s, TASK)).metadata_ == previous
        assert await s.get(AuditLog, ledger._id("notice", TASK)) is None
        with pytest.raises(AdmissionDenied):
            await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
