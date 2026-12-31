"""One real SQL path from Gate drafts and durable owner ingress to synthetic RPCs."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from app.application.acceptance_plan import NOTICE, TASK, AdmissionDenied
from app.application.acceptance_trial import synthetic_text
from app.application.reply_drafts import SaveReplyDraftCommand, SaveReplyDraftService
from app.application.telegram_processing import AcceptTelegramReceiptCommand
from app.core.config import Settings
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_text import execute_text
from app.infrastructure.dialog_snapshots import dialog_event_revision
from app.infrastructure.reply_drafts import SqlReplyDraftWriter
from app.infrastructure.telegram_processing import SqlTelegramReceiptStore
from app.models.domain import AuditLog, Conversation, ReplyTask, SendAttempt
from sqlalchemy import select, update

from test_acceptance_ledger import PRINCIPAL, trial  # noqa: F401
from test_acceptance_text import _ack, _probe, _sender

OWNER = replace(PRINCIPAL, scopes=PRINCIPAL.scopes | {"gate:drafts:write"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _drafts(seed, request):
    sessions, _, _, payload = seed
    async with sessions.begin() as s:
        task = (await s.scalars(select(ReplyTask))).one()
        await s.execute(update(Conversation).values(last_inbound_at=datetime.now(UTC)))
        revision = None
        if getattr(request, "revision", False):
            dialog = await s.get(Conversation, task.conversation_id)
            revision = await dialog_event_revision(s, conversation=dialog)
        ids = []
        for pos in range(1, getattr(request, "param", 1) + 1):
            draft = await SaveReplyDraftService(SqlReplyDraftWriter(s)).execute(
                SaveReplyDraftCommand(
                    principal=OWNER,
                    task_id=task.id,
                    text=synthetic_text(TASK, pos),
                    expected_context_snapshot="77",
                    expected_context_revision=revision,
                )
            )
            ids.append(draft.draft_id)

    async def ingress(number, command, identity=10101):
        now = datetime.now(UTC)
        record = {
            "update_id": number,
            "message": {
                **payload["message"],
                "message_id": number,
                "date": int(now.timestamp()),
                "text": command,
                "from": {"id": identity, "is_bot": False},
                "chat": {"id": identity, "type": "private"},
            },
        }
        async with sessions() as session:
            return await SqlTelegramReceiptStore(session).create_if_absent(
                AcceptTelegramReceiptCommand(
                    bot_key="telegram_business", update_id=number, payload=record, received_at=now
                )
            )

    return sessions, tuple(ids), ingress


@pytest.fixture
async def prepared(trial, request):  # noqa: F811
    sessions, ids, ingress = await _drafts(trial, request)
    async with sessions.begin() as s:
        execution, preview = await run.prepare(s, OWNER, tuple(ids))
    assert execution.plan.fingerprint() in preview

    return sessions, execution, ingress


@pytest.mark.anyio
@pytest.mark.parametrize("stop", [True, False])
async def test_real_path_and_notice(prepared, stop):
    sessions, execution, ingress = prepared
    calls = []
    command = "/gate_test " + execution.plan.fingerprint()
    await ingress(901, command, 90909)

    async def deliver(connection, recipient, content):
        calls.append((connection, recipient, content))
        return _ack(content)

    async def send():
        async with sessions() as s:
            return await execute_text(
                _sender(s),
                execution.plan,
                OWNER,
                execution.proof,
                execution.plan.actions[0].draft,
                probe=_probe,
                deliver=deliver,
            )

    with pytest.raises(AdmissionDenied, match="approval_unavailable"):
        await send()
    await ingress(902, command)
    await ingress(903, command)
    if stop:
        await ingress(904, f"/gate_test_stop {TASK}")
        with pytest.raises(AdmissionDenied, match="revoked"):
            await send()
        assert calls == []
        return
    assert await send() == "sent"
    with pytest.raises(AdmissionDenied):
        await send()
    assert len(calls) == 1

    settings = Settings(
        _env_file=None,
        GATE_SEND_ENABLED=True,
        GATE_ACCOUNT_RU_SEND_ENABLED=True,
        TELEGRAM_BOT_USERNAME="gate_m_bot",
    )

    async def notify(owner, text):
        calls.append((owner, text))
        return {
            "ok": True,
            "result": {
                "message_id": 909,
                "text": text,
                "chat": {"id": int(owner), "type": "private"},
            },
        }

    async def finish():
        async with sessions() as s:
            return await run.execute_notice(
                s, execution, OWNER, settings, probe=_probe, deliver=notify
            )

    outcomes = await asyncio.gather(finish(), finish(), return_exceptions=True)
    assert (
        outcomes.count("sent") == 1 and sum(isinstance(v, AdmissionDenied) for v in outcomes) == 1
    )
    assert len(calls) == 2 and calls[-1] == ("10101", NOTICE)
    async with sessions.begin() as s:
        assert (await s.scalars(select(SendAttempt))).one().status == "sent"
        events = (await s.scalars(select(AuditLog))).all()
        receipts = [item for item in events if item.action.endswith(".notice_sent")]
        assert len(receipts) == 1 and receipts[0].metadata_["provider_message_id"] == "909"
