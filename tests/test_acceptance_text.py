"""Private admission, synthetic provider only. PostgreSQL fixture rejects remote DSNs."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.application.acceptance_plan import TASK, AdmissionDenied, digest
from app.application.acceptance_trial import synthetic_text
from app.application.reply_sends import ReplySendError, SendApprovedReplyCommand
from app.core.config import Settings
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_text as adapter
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    Account,
    AuditLog,
    Conversation,
    Message,
    PersonalTelegramSendFence,
    Project,
    ReplyDraft,
    ReplyTask,
    SendAttempt,
    TelegramBusinessConnection,
    TelegramReceipt,
)
from sqlalchemy import select, update

from test_acceptance_ledger import KEY, PRINCIPAL, plan_for, trial  # noqa: F401


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _ack(text):
    return {
        "ok": True,
        "result": {
            "business_connection_id": "synthetic-owner-ru-connection",
            "from": {"id": 10101, "is_bot": False},
            "chat": {"type": "private", "id": 20202},
            "message_id": 88,
            "date": int(datetime.now(UTC).timestamp()),
            "text": text,
        },
    }


async def _probe(connection):
    identity = {"synthetic-owner-ru-connection": 10101, "synthetic-owner-by-connection": 20202}[
        connection
    ]
    return {
        "ok": True,
        "result": {
            "id": connection,
            "user_chat_id": identity,
            "user": {"id": identity, "is_bot": False},
            "rights": {"can_reply": True},
            "is_enabled": True,
        },
    }


def test_only_exact_plain_ack_proves_delivery():
    action = plan_for(uuid4()).actions[0]
    owner = adapter._Owner(10101, action.connection, "RU")
    receipt = _ack("synthetic")
    assert adapter._receipt(receipt, action, owner, "synthetic") == "88"
    for changed in (
        {"business_connection_id": "other"},
        {"from": {"id": 20202}},
        {"chat": {"type": "group", "id": 20202}},
        {"chat": {"id": 10101}},
        {"message_id": 0},
        {"message_id": True},
        {"date": -1},
        {"text": "edited"},
        {"entities": []},
        {"reply_markup": {}},
        {"forward_origin": {}},
        {"photo": []},
    ):
        bad = {"ok": True, "result": {**receipt["result"], **changed}}
        assert adapter._receipt(bad, action, owner, "synthetic") is None
    for bad in (None, {}, {"ok": True}, {**receipt, "ok": 1}, {**receipt, "error_code": 400}):
        assert adapter._receipt(bad, action, owner, "synthetic") is None


@pytest.mark.anyio
async def test_live_pair_requires_both_identities_and_reply_rights():
    expected = adapter._Owner(10101, "synthetic-owner-ru-connection", "RU")
    probe = await _probe(expected.connection)
    adapter._check_live(expected, probe)
    for change in (
        {"id": "other"},
        {"user": {"id": 123, "is_bot": False}},
        {"user_chat_id": 1},
        {"user": {"id": 10101, "is_bot": True}},
        {"rights": {"can_reply": 1}},
        {"is_enabled": False},
    ):
        with pytest.raises(AdmissionDenied):
            adapter._check_live(expected, {"ok": True, "result": {**probe["result"], **change}})


@pytest.fixture
async def approved(trial, request):  # noqa: F811
    sessions, plan, rid, payload = trial
    plan = replace(plan, task=TASK, notice_owner_sha256=digest(10101))
    step = plan.actions[0]
    async with sessions.begin() as s:
        task = (await s.scalars(select(ReplyTask))).one()
        await s.execute(update(Conversation).values(last_inbound_at=datetime.now(UTC)))
        actions = []
        for position in range(1, getattr(request, "param", 1) + 1):
            draft_id = step.draft if position == 1 else uuid4()
            s.add(
                ReplyDraft(
                    id=draft_id,
                    account_id=step.sender,
                    project_id=DEFAULT_PROJECT_ID,
                    reply_task_id=task.id,
                    conversation_id=task.conversation_id,
                    trigger_message_id=task.trigger_message_id,
                    source="chatgpt-mcp",
                    draft_text=synthetic_text(plan.task, position),
                    prompt_context={
                        "source": "chatgpt-mcp",
                        "follow_up": False,
                        "bounded_context": True,
                        "dialog_snapshot": "77",
                        "dialog_snapshot_workspace": "mark-personal",
                    },
                )
            )
            await s.flush()
            actions.append(await adapter.observe_text(s, PRINCIPAL, draft_id))
        plan = replace(plan, actions=tuple(actions))
        payload["message"]["text"] = "/gate_test " + plan.fingerprint()
        await s.execute(
            update(TelegramReceipt).where(TelegramReceipt.id == rid).values(payload=payload)
        )
        await ledger.activate(s, plan, rid)
    return sessions, plan


def _sender(session):
    return SqlTelegramReplySender(
        session=session,
        settings=Settings(
            _env_file=None, GATE_SEND_ENABLED=True, GATE_ACCOUNT_RU_SEND_ENABLED=True
        ),
        telegram=object(),  # cannot perform network I/O
    )


async def _run(approved, deliver, probe=_probe, index=0):
    sessions, plan = approved
    async with sessions() as session:
        return await adapter.execute_text(
            _sender(session),
            plan,
            PRINCIPAL,
            KEY,
            plan.actions[index].draft,
            probe=probe,
            deliver=deliver,
        )


@pytest.mark.anyio
async def test_race_and_visibility_to_existing_sender(approved):
    sessions, plan = approved
    calls = []

    async def deliver(connection, recipient, content):
        calls.append((connection, recipient, content))
        async with sessions() as session:
            # Ordinary route must observe the committed UNKNOWN while the provider
            # is still in flight, with no second call to its own Telegram port.
            replay = await _sender(session).send(
                SendApprovedReplyCommand(
                    principal=PRINCIPAL,
                    draft_id=plan.actions[0].draft,
                    confirmed=True,
                    expected_account="RU",
                    expected_recipient_chat_id="20202",
                )
            )
            assert replay.idempotent_replay and replay.status == "unknown"
        return _ack(content)

    results = await asyncio.gather(
        _run(approved, deliver), _run(approved, deliver), return_exceptions=True
    )
    assert results.count("sent") == 1, [type(item) for item in results]
    assert sum(isinstance(item, AdmissionDenied) for item in results) == 1
    assert calls == [(plan.actions[0].connection, "20202", synthetic_text(plan.task, 1))]
    async with sessions() as s:
        attempt = (await s.scalars(select(SendAttempt))).one()
        assert attempt.status == "sent" and attempt.provider_message_id == "88"
        event = await s.get(AuditLog, ledger._id("result", plan.actions[0].draft))
        assert event.action.endswith(".sent") and event.metadata_["attempt"] == str(attempt.id)
        assert (
            await s.scalars(
                select(Message.telegram_message_id).where(Message.direction == "outbound")
            )
        ).all() == [88]


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["timeout", "wrong_chat", "crash", "lost_projection"])
async def test_uncertainty_is_durable(approved, reason, monkeypatch):
    sessions, plan = approved
    calls = []

    async def deliver(connection, recipient, content):
        calls.append(1)
        if reason == "timeout":
            raise TimeoutError
        if reason == "crash":
            raise asyncio.CancelledError
        ack = _ack(content)
        if reason == "wrong_chat":
            ack["result"]["chat"]["id"] = 10101
        return ack

    if reason == "crash":
        with pytest.raises(asyncio.CancelledError):
            await _run(approved, deliver)
    elif reason == "lost_projection":
        monkeypatch.setattr(ledger, "settle", AsyncMock(side_effect=RuntimeError))
        assert await _run(approved, deliver) == "unknown"
    else:
        assert await _run(approved, deliver) == "unknown"
    with pytest.raises(AdmissionDenied):
        await _run(approved, deliver)
    assert calls == [1]
    async with sessions() as s:
        attempt = (await s.scalars(select(SendAttempt))).one()
        assert attempt.status == "unknown" and attempt.provider_message_id is None
        event = await s.get(AuditLog, ledger._id("result", plan.actions[0].draft))
        if reason in {"crash", "lost_projection"}:
            assert event is None
        else:
            assert event.action.endswith(".unknown")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reason",
    [
        "revoke",
        "draft",
        "version",
        "connection",
        "rights",
        "account",
        "personal",
        "project",
        "window",
        "dialog",
        "live",
        "route",
    ],
)
async def test_rereads_after_probe(approved, reason):
    sessions, plan = approved
    step = plan.actions[0]
    deliver = AsyncMock()
    probes = []

    async def probe(connection):
        probes.append(connection)
        response = await _probe(connection)
        if len(probes) == 2:
            async with sessions.begin() as s:
                if reason == "revoke":
                    await ledger.revoke(s, plan.task)
                elif reason == "draft":
                    await s.execute(update(ReplyDraft).values(draft_text="synthetic change"))
                elif reason == "version":
                    await s.execute(update(ReplyDraft).values(updated_at=datetime.now(UTC)))
                elif reason == "connection":
                    await s.execute(
                        update(TelegramBusinessConnection)
                        .where(TelegramBusinessConnection.account_id != step.sender)
                        .values(business_connection_id="changed")
                    )
                elif reason == "rights":
                    await s.execute(update(TelegramBusinessConnection).values(rights={}))
                elif reason == "account":
                    await s.execute(update(Account).values(send_enabled=False))
                elif reason == "project":
                    await s.execute(update(Project).values(is_active=False))
                elif reason == "personal":
                    s.add(
                        PersonalTelegramSendFence(
                            account_id=step.sender,
                            physical_peer_key="user:20202",
                            idempotency_key="test",
                            actor_ref="test",
                            session_ref="test",
                            peer_ref="test",
                            text_digest="test",
                            approval_digest="test",
                            fingerprint="test",
                            status="unknown",
                        )
                    )
                elif reason == "window":
                    await s.execute(
                        update(Conversation).values(
                            last_inbound_at=datetime.now(UTC) - timedelta(days=1)
                        )
                    )
                elif reason == "dialog":
                    await s.execute(update(Message).values(telegram_message_id=78))
                elif reason == "live":
                    response["result"]["is_enabled"] = False
                elif reason == "route":
                    await s.execute(update(Conversation).values(chat_id="30303"))
        return response

    with pytest.raises((AdmissionDenied, ReplySendError)):
        await _run(approved, deliver, probe=probe)
    assert len(probes) == 2
    deliver.assert_not_called()
    async with sessions() as s:
        assert await s.scalar(select(SendAttempt.id)) is None
        assert await s.get(AuditLog, ledger._id("attempt", step.draft)) is None


@pytest.mark.anyio
@pytest.mark.parametrize("approved", [3], indirect=True)
async def test_progress_requires_exact_order_interval_and_unchanged_ingress(approved):
    sessions, plan = approved
    calls = []

    async def deliver(connection, recipient, content):
        calls.append(content)
        ack = _ack(content)
        ack["result"]["message_id"] += len(calls)
        return ack

    with pytest.raises(AdmissionDenied, match="outcome_unresolved"):
        await _run(approved, deliver, index=1)
    assert await _run(approved, deliver) == "sent"
    with pytest.raises(AdmissionDenied, match="not_due"):
        await _run(approved, deliver, index=1)
    # Simulate the passage of one minute without sleeping or changing system clocks.
    async with sessions.begin() as s:
        await s.execute(
            update(SendAttempt).values(finished_at=datetime.now(UTC) - timedelta(seconds=61))
        )
    assert await _run(approved, deliver, index=1) == "sent"
    async with sessions.begin() as s:
        await s.execute(
            update(SendAttempt).values(finished_at=datetime.now(UTC) - timedelta(seconds=61))
        )
        s.add(
            TelegramReceipt(
                bot_key="telegram_business",
                update_id=778,
                status="received",
                payload={
                    "edited_business_message": {
                        "message_id": 77,
                        "business_connection_id": plan.actions[0].connection,
                        "chat": {"type": "private", "id": 20202},
                    }
                },
                received_at=datetime.now(UTC),
            )
        )
    with pytest.raises(AdmissionDenied):
        await _run(approved, deliver, index=2)
    assert calls == [synthetic_text(TASK, 1), synthetic_text(TASK, 2)]


@pytest.mark.anyio
async def test_wrong_assignment_or_proof_never_calls_provider():
    plan = replace(plan_for(uuid4()), task=TASK, notice_owner_sha256=digest(10101))
    step = plan.actions[0]
    import hashlib

    action = replace(
        step,
        context=digest("fixture"),
        payload_sha256=hashlib.sha256(synthetic_text(TASK, 1).encode()).hexdigest(),
    )
    plan = replace(plan, actions=(action,))
    stub = AsyncMock()
    with pytest.raises(AdmissionDenied):
        await adapter.execute_text(
            None, plan, PRINCIPAL, b"x" * 32, action.draft, probe=stub, deliver=stub
        )
    with pytest.raises(AdmissionDenied):
        await adapter.execute_text(
            None,
            replace(plan, notice_owner_sha256=""),
            PRINCIPAL,
            KEY,
            action.draft,
            probe=stub,
            deliver=stub,
        )
    stub.assert_not_called()
