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
from app.infrastructure.acceptance_followup import CONTROL_TEXT, PAIR_INPUT
from app.infrastructure.acceptance_identity import TrialLifetime
from app.infrastructure.acceptance_supervisor import TrialSupervisor
from app.models.domain import AuditLog, Conversation, Message, ReplyDraft, SendAttempt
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
    _, historical, _ = await _drafts(trial, SimpleNamespace(param=2))
    _, fresh, _ = await _drafts(trial, SimpleNamespace(param=2, revision=True))
    async with factory.begin() as s:
        for i, key in enumerate(fresh, 1):
            draft = await s.get(ReplyDraft, key)
            draft.draft_text = synthetic_text(run.FOLLOWUP, i)
    return factory, ids, fresh, ingress, now, command, previous, historical


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode",
    ["revoke", "notice", "attempt", "old", "same", "one", "mixed", "content", "open", "corrupt"],
)
async def test_prior_fences(separate, mode):
    factory, ids, fresh, ingress, now, _, _, _ = separate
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
    factory, _, fresh, ingress, now, command, previous, _ = separate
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


async def history(factory, key, mode):
    async with factory.begin() as s:
        draft = await s.get(ReplyDraft, key)
        dialog = await s.get(Conversation, draft.conversation_id)
        draft.prompt_context = {"reply_sequence": {
            "id": str(uuid4()), "state": "scheduled", "expected_account": "RU",
            "expected_recipient_chat_id": dialog.chat_id, "workspace_id": "mark-personal",
            "principal_subject": OWNER.subject,
        }}
        if mode == "pending":
            return
        receipt = {"missing": None, "invalid": "0", "overflow": "2147483648", "bad": "9x"}
        s.add(SendAttempt(
            reply_draft_id=key, reply_task_id=draft.reply_task_id,
            conversation_id=dialog.id, account_id=draft.account_id,
            project_id=draft.project_id, account_label="RU",
            principal_subject="other" if mode == "other" else OWNER.subject,
            business_connection_id="old" if mode == "wrong" else dialog.business_connection_id,
            target_chat_id="999" if mode == "chat" else dialog.chat_id,
            status=mode if mode in {"sending", "unknown", "rejected"} else "sent",
            finished_at=None if mode == "unfinished" else datetime.now(UTC),
            provider_message_id=receipt.get(mode, "65"),
        ))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", [
    "pending", "sending", "unknown", "rejected", "missing", "invalid", "overflow", "bad",
    "unfinished", "wrong", "chat", "other",
])
async def test_busy_before_review_including_unproven_tail(separate, mode):
    factory, _, fresh, _, now, _, _, ids = separate
    await history(factory, ids[0], "sent")
    await history(factory, ids[1], mode)
    async with factory.begin() as s:
        with pytest.raises(AdmissionDenied, match="sequence_busy"):
            await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)


@pytest.fixture
async def isolated(separate, trial):  # noqa: F811
    return await _isolated(separate, trial)


async def _isolated(separate, trial):  # noqa: F811
    factory, ids, second, ingress, now, command, previous, historical = separate
    async with factory.begin() as s:
        pending, _ = await run.prepare(s, OWNER, second, review_expiry=now + 3600)
    await ingress(917, "/gate_test " + pending.plan.fingerprint())
    reader = TrialSupervisor(factory, settings(), AsyncMock())
    await reader._record_stop(pending, "sequence_busy")
    async with factory.begin() as s:
        # Age both decisions only in the throwaway schema. Keep distinct sources.
        for task, age in [(TASK, 4200), (run.FOLLOWUP, 2000)]:
            binding = await s.get(AuditLog, ledger._id("binding", task))
            binding.metadata_ = {**binding.metadata_, "sent": str(now - age)}
            decision = await ledger._locked(s, task)
            decision.created_at = datetime.fromtimestamp(now - age, UTC)
        live = (await s.scalars(select(Message).where(Message.telegram_message_id == 77))).one()
        prior = Message(
            id=uuid4(), bot_id=live.bot_id, account_id=live.account_id,
            project_id=live.project_id, direction="inbound", source="telegram",
            event_type="business_message", chat_id=live.chat_id, sender_id=live.sender_id,
            payload={}, telegram_message_id=74, received_at=decision.created_at,
            text=CONTROL_TEXT,
        )
        s.add(prior)
        await s.flush()
        await s.execute(
            update(ReplyDraft).where(ReplyDraft.id.in_(second)).values(trigger_message_id=prior.id)
        )
        live.text = PAIR_INPUT
    assert "pair_history=checked" in await reader.diagnostics()
    _, fresh, _ = await _drafts(trial, SimpleNamespace(param=2, revision=True))
    async with factory.begin() as s:
        for i, key in enumerate(fresh, 1):
            draft = await s.get(ReplyDraft, key)
            draft.draft_text = synthetic_text(run.D2_PAIR, i)
    return factory, ids, fresh, ingress, now, command, previous, historical


@pytest.mark.anyio
async def test_isolated_preview_cannot_restart(isolated):
    factory, _, fresh, _, now, _, _, _ = isolated
    telegram = AsyncMock()
    readers = [TrialSupervisor(factory, settings(), telegram) for _ in range(2)]

    async def preview(reader):
        auth = AsyncMock(return_value=OWNER)
        return await reader.preview(fresh, auth, TrialLifetime(now + 3600))

    try:
        results = await asyncio.gather(*(preview(r) for r in readers), return_exceptions=True)
        assert sum(isinstance(item, str) for item in results) == 1, results
        owner = next(r for r in readers if r._pending)
        assert await owner.status() == "pending_here"
        assert await preview(owner) in results
    finally:
        for reader in readers:
            await reader.stop()
    restarted = TrialSupervisor(factory, settings(), telegram)
    assert await restarted.status() == "offer_consumed"
    with pytest.raises(AdmissionDenied):
        await preview(restarted)
    assert not telegram.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["halt", "unknown", "changed", "stop", "retired", "race"])
async def test_isolated_pair_budget(isolated, mode):
    factory, first, fresh, ingress, now, old_command, _, _ = isolated
    if mode == "unknown":
        await history(factory, first[0], "unknown")
    async with factory.begin() as s:
        if mode == "halt":
            halt = await s.get(AuditLog, ledger._id("halt", run.FOLLOWUP))
            halt.metadata_ = {**halt.metadata_, "code": "other"}
        if mode in {"halt", "unknown"}:
            with pytest.raises(AdmissionDenied):
                await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
            return
        pending, _ = await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
        assert pending.plan.task == run.D2_PAIR
        if mode == "changed":
            await s.execute(update(Message).values(text=CONTROL_TEXT))
        if mode == "retired":
            await run.retire(s, pending.plan)
    await ingress(921, old_command)
    if mode == "stop":
        await ingress(922, f"/gate_test_stop {run.D2_PAIR}")
    async with factory.begin() as s:
        assert await ledger._locked(s, run.D2_PAIR) is None
        with pytest.raises(AdmissionDenied):
            await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
    command = "/gate_test " + pending.plan.fingerprint()
    await asyncio.gather(ingress(923, command), ingress(924, command))
    async with factory.begin() as s:
        decision = await ledger._locked(s, run.D2_PAIR)
        assert (decision is not None) == (mode == "race")
        assert await s.scalar(select(SendAttempt.id)) is None


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["separate", "isolated"])
async def test_new_pair_once_and_one_notice(scenario, separate, trial):  # noqa: F811
    from app.application.acceptance_plan import NOTICE
    from app.infrastructure.acceptance_dispatch import dispatch

    from test_acceptance_text import _ack, _probe

    target = run.FOLLOWUP
    if scenario == "isolated":
        separate = await _isolated(separate, trial)
        target = run.D2_PAIR
    factory, _, fresh, ingress, now, _, previous, ids = separate
    await history(factory, ids[0], "sent")
    async with factory.begin() as s:
        pending, _ = await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
    await ingress(920, "/gate_test " + pending.plan.fingerprint())
    async with factory.begin() as s:
        decision = await ledger._locked(s, target)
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
    assert seen == [synthetic_text(target, i) for i in [1, 2]] + [NOTICE]
    reader = TrialSupervisor(factory, settings(), telegram)
    assert await reader.status() == "notice_confirmed"
    telegram.reset_mock()
    if scenario == "isolated":
        from app.infrastructure.sequence_notice import C6_SLOT

        good = " d2_pair=texts_and_notice_confirmed c6_slot="
        for _ in range(2):
            assert (await reader.diagnostics()).endswith(good + "unused")
        async with factory.begin() as s:
            s.add(AuditLog(id=C6_SLOT, actor="gate", action="test", metadata_={}))
        assert (await reader.diagnostics()).endswith(good + "used")

        # A stale status on its own cannot prove the identity or either delivery.
        for key, field, value in [
            (ledger._id("offer", target), "plan", "a" * 64),
            (ledger._id("binding", target), "review", "b" * 64),
            (run._proposal_id(pending.plan.fingerprint()), "assignment", str(TASK)),
            (ledger._id("result", fresh[0]), "attempt", str(uuid4())),
            (ledger._id("projected", fresh[1]), "attempt", str(uuid4())),
            (ledger._id("notice", target), "plan", "c" * 64),
            (ledger._id("notice", target), "owner", "d" * 64),
            (run._proposal_id(pending.plan.fingerprint()), "drafts",
             ",".join(str(k) for k in reversed(fresh))),
            (ledger._id("notice_result", target), "attempt", str(uuid4())),
            (ledger._id("notice_result", target), "provider_message_id", "0"),
        ]:
            async with factory.begin() as s:
                row = await s.get(AuditLog, key)
                original = row.metadata_.copy()
                row.metadata_ = {**original, field: value}
            assert await reader.status() == "notice_confirmed"
            assert (await reader.diagnostics()).endswith(" d2_pair=reconcile c6_slot=used")
            async with factory.begin() as s:
                (await s.get(AuditLog, key)).metadata_ = original
        async with factory.begin() as s:
            delivered = (await s.scalars(select(Message).where(
                Message.text == synthetic_text(target, 2),
                Message.direction == "outbound",
            ))).one()
            delivered.text = "changed"
        assert (await reader.diagnostics()).endswith(" d2_pair=reconcile c6_slot=used")
        async with factory.begin() as s:
            await s.execute(update(Message).where(
                Message.direction == "outbound", Message.text == "changed",
            ).values(text=synthetic_text(target, 2)))
        assert (await reader.diagnostics()).endswith(good + "used")
    else:
        assert "d2_pair=" not in await reader.diagnostics()
    assert not telegram.mock_calls
    async with factory.begin() as s:
        assert (await ledger._locked(s, TASK)).metadata_ == previous
        assert await s.get(AuditLog, ledger._id("notice", TASK)) is None
        with pytest.raises(AdmissionDenied):
            await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)


@pytest.mark.anyio
async def test_live_queue_change_and_read_only_diagnostics(separate):
    factory, _, fresh, ingress, now, _, _, ids = separate
    telegram = AsyncMock()
    worker = TrialSupervisor(factory, settings(), telegram)
    assert await worker.diagnostics() == "ru_by=empty"
    async with factory.begin() as s:
        pending, _ = await run.prepare(s, OWNER, fresh, review_expiry=now + 3600)
    await ingress(920, "/gate_test " + pending.plan.fingerprint())
    async with factory.begin() as s:
        decision = await ledger._locked(s, run.FOLLOWUP)
        active = await run.approved_execution(s, pending, decision)

    # A peer series starts after review. The final fence must still stop the first RPC.
    from app.infrastructure.acceptance_dispatch import dispatch

    await history(factory, ids[0], "pending")
    reasons = []
    assert await dispatch(
        factory, active, settings(), telegram,
        authenticate=AsyncMock(return_value=OWNER), on_stop=reasons.append,
    ) == "blocked"
    assert reasons == ["sequence_busy"]
    await worker._record_stop(pending, reasons[0])
    assert await worker.diagnostics() == "sequence_busy"
    await history(factory, ids[0], "sent")
    for _ in range(2):
        assert await worker.diagnostics() == "ru_by=settled drafts=checked_2"
        assert await worker.status() == "approved_1_unreserved_sequence_busy"
    async with factory.begin() as s:
        assert (await s.scalars(select(SendAttempt.reply_draft_id))).all() == [ids[0]]
        await s.execute(update(Conversation).values(requires_reply=False))
    assert await worker.diagnostics() == "ru_by=settled drafts=draft_unavailable"
    assert not telegram.mock_calls


@pytest.mark.anyio
async def test_no_owner_prompt_or_proposal_during_pause(separate):
    from app.application.reply_sends import ReplySendError

    factory, _, fresh, _, now, _, _, _ = separate
    telegram = AsyncMock()
    worker = TrialSupervisor(factory, settings(), telegram)
    async with factory.begin() as s:
        dialog = (await s.scalars(select(Conversation))).one()
        s.add(AuditLog(
            actor="telegram", action="business_send_retry_after", bot_id=dialog.bot_id,
            metadata_={"until": (datetime.now(UTC) + timedelta(minutes=3)).isoformat()},
        ))
        await s.flush()
        before = set(await s.scalars(select(AuditLog.id)))
    with pytest.raises(ReplySendError, match="Paused"):
        await worker.preview(fresh, AsyncMock(return_value=OWNER), TrialLifetime(now + 3600))
    async with factory.begin() as s:
        assert set(await s.scalars(select(AuditLog.id))) == before
    assert worker._pending is worker._task is None
    assert not telegram.mock_calls
