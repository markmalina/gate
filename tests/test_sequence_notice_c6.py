"""One-shot private interruption on isolated PostgreSQL. All transport is synthetic."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.api import mcp_routes
from app.application.reply_drafts import SaveReplyDraftCommand, SaveReplyDraftService
from app.application.reply_sends import ReplySendError
from app.application.reply_sequences import (
    QueueApprovedReplySequenceCommand,
    QueueApprovedReplySequenceService,
    ReplySequenceError,
)
from app.infrastructure import sequence_notice as notices
from app.infrastructure import sequence_notice_c6 as c6
from app.infrastructure.dialog_snapshots import dialog_event_revision
from app.infrastructure.reply_drafts import SqlReplyDraftWriter
from app.infrastructure.reply_sequence_state import scoped_sequence_status, sequence_progress
from app.infrastructure.reply_sequences import SqlReplySequenceWriter
from app.models.domain import (
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    Account,
    AuditLog,
    Conversation,
    Message,
    ReplyDraft,
    ReplyTask,
    SendAttempt,
)
from app.services.telegram import TelegramApiError
from app.worker.reply_sequences import dispatch_notice
from pydantic import SecretStr
from sqlalchemy import select, update

from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER
from test_acceptance_text import _probe
from test_dialog_snapshots_postgres import receive
from test_reply_sends_postgres import _settings
from test_reply_sequence_context_mcp import _content


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def previews(trial, monkeypatch):  # noqa: F811
    monkeypatch.delenv("GATE_REPLY_SEQUENCE_NOTICE_GENERATION", raising=False)
    monkeypatch.setattr(notices, "_wake", None)
    sessions, *_ = trial
    async with sessions.begin() as s:
        task = (await s.scalars(select(ReplyTask))).one()
        dialog = await s.get(Conversation, task.conversation_id)
        now = datetime.now(UTC)
        dialog.last_inbound_at = now
        trigger = await s.get(Message, task.trigger_message_id)
        trigger.received_at, trigger.text = now, c6.START
        await s.flush()
        revision = await dialog_event_revision(s, conversation=dialog)
        drafts = []
        service = SaveReplyDraftService(SqlReplyDraftWriter(s))
        for value in c6.TEXTS:
            drafts.append(await service.execute(SaveReplyDraftCommand(
                principal=OWNER, task_id=task.id, text=value, text_format="plain",
                expected_context_snapshot="77", expected_context_revision=revision,
            )))
        command = QueueApprovedReplySequenceCommand(
            principal=OWNER, draft_ids=tuple(d.draft_id for d in drafts),
            confirmed=True, expected_account="RU", expected_recipient_chat_id=dialog.chat_id,
            expected_payload_sha256s=tuple(d.formatting.payload_sha256 for d in drafts),
            dispatch_mode="work", expected_context_revision=revision,
        )
        seed = SimpleNamespace(
            task_id=task.id, recipient_chat_id=dialog.chat_id,
            business_connection_id=dialog.business_connection_id,
        )
    return sessions, seed, command


async def queue(sessions, command):
    async with sessions.begin() as s:
        writer = SqlReplySequenceWriter(s, notice_owner=OWNER.subject)
        return await QueueApprovedReplySequenceService(writer).execute(command)


@pytest.mark.anyio
@pytest.mark.parametrize("restricted", [False, True])
async def test_trial_mcp_requires_exact_owner_after_workspace_resolution(
    previews, monkeypatch, restricted,
):
    sessions, _, command = previews
    settings = _settings().model_copy(update={
        "gate_mcp_enabled": True, "mcp_auth_mode": mcp_routes.MCP_AUTH_MODE_OAUTH,
        "mcp_authorization_server": "https://test.invalid",
        "mcp_public_resource_url": "https://test.invalid/mcp",
        "mcp_oauth_jwks_url": "https://test.invalid/jwks",
        "gate_watch_voice_work_owner_subject": SecretStr(OWNER.subject),
        "gate_workspace_id": "mark-personal",
    })
    scope = OWNER.access_scope if restricted else replace(
        OWNER.access_scope, account_ids=frozenset(), project_ids=frozenset(),
        account_ids_restricted=False, project_ids_restricted=False,
    )
    arguments = {
        "draft_ids": [str(i) for i in command.draft_ids], "confirmed": True,
        "expected_account": "RU", "expected_recipient_chat_id": command.expected_recipient_chat_id,
        "expected_payload_sha256s": list(command.expected_payload_sha256s),
        "expected_context_revision": command.expected_context_revision,
        "dispatch_mode": "work", "interval_seconds": 60,
    }
    payload = {"method": "tools/call", "id": 1, "params": {
        "name": "gate_queue_approved_reply_sequence", "arguments": arguments,
    }}
    for subject in ("another-subject", OWNER.subject):
        auth = AsyncMock(return_value=replace(OWNER, subject=subject, access_scope=scope))
        monkeypatch.setattr(mcp_routes, "authenticate_mcp_oauth", auth)
        async with sessions() as s:
            response = await mcp_routes.mcp_endpoint(payload, settings=settings, session=s)
            content = _content(response)
            if subject != OWNER.subject:
                assert content == {"error": "c6_unavailable"}
                assert await s.get(AuditLog, c6.SLOT) is None
            else:
                assert content["queued"] is True and content["sent"] is False
                slot = await s.get(AuditLog, c6.SLOT)
                assert slot.metadata_["sequence"] == content["sequence_id"]


@pytest.mark.anyio
async def test_original_trial_has_only_one_short_lived_position(previews):
    sessions, _, command = previews
    await queue(sessions, command)
    async with sessions() as s:
        head, tail = [await s.get(ReplyDraft, i) for i in command.draft_ids]
        await sequence_progress(s, draft=head)
        with pytest.raises(ReplySendError, match="Inactive C6 approval"):
            await sequence_progress(s, draft=tail)
        head.prompt_context[notices.KEY]["notice_until"] = int(datetime.now(UTC).timestamp())
        for attempt in (None, uuid4()):
            with pytest.raises(ReplySendError, match="Inactive C6 approval"):
                await sequence_progress(s, draft=head, current_attempt_id=attempt)
        assert await s.scalar(select(SendAttempt)) is None
    assert notices._trial_key() is None


@pytest.mark.anyio
@pytest.mark.parametrize("reason", [
    "unconfirmed", "hash", "scope", "scheduled", "spent", "expired", "owner_changed", "global",
])
async def test_trial_rejects_without_enrollment(previews, reason, monkeypatch):
    sessions, _, command = previews
    async with sessions.begin() as s:
        if reason == "unconfirmed":
            command = replace(command, confirmed=False)
        elif reason == "hash":
            command = replace(command, expected_payload_sha256s=("0" * 64, "1" * 64))
        elif reason == "scope":
            command = replace(command, principal=replace(OWNER, auth_method="bearer"))
        elif reason == "scheduled":
            command = replace(command, dispatch_mode="scheduled")
        elif reason == "spent":
            s.add(AuditLog(id=c6.SLOT, action=notices.C6, actor="gate", metadata_={}))
        elif reason == "expired":
            await s.execute(update(ReplyDraft).values(
                created_at=datetime.now(UTC) - timedelta(hours=13),
            ))
        elif reason == "owner_changed":
            await s.execute(update(Account).where(
                Account.id == TELEGRAM_MARK_BY_ACCOUNT_ID,
            ).values(is_active=False))
        elif reason == "global":
            monkeypatch.setenv(
                "GATE_REPLY_SEQUENCE_NOTICE_GENERATION", "1f04e053-c479-4444-8049-76672dbe9b57",
            )
    with pytest.raises(ReplySequenceError):
        await queue(sessions, command)
    async with sessions() as s:
        assert all(notices.KEY not in d.prompt_context for d in await s.scalars(select(ReplyDraft)))
    assert notices._trial_key() is None


@pytest.mark.anyio
async def test_start_expires_during_queue_checks_without_spending_slot(previews, monkeypatch):
    sessions, seed, command = previews
    async with sessions.begin() as s:
        task = await s.get(ReplyTask, seed.task_id)
        trigger = await s.get(Message, task.trigger_message_id)
        deadline = trigger.received_at + c6.REVIEW
        # Both drafts still have an hour left at the START deadline.
        await s.execute(update(ReplyDraft).where(ReplyDraft.id.in_(command.draft_ids)).values(
            created_at=trigger.received_at + timedelta(hours=1),
        ))

    now = deadline - timedelta(microseconds=1)
    check_queue = c6.check_queue

    async def delayed_check(session, account, peer, label):
        nonlocal now
        result = await check_queue(session, account, peer, label)
        if label == "BY":
            now = deadline
        return result

    monkeypatch.setattr(c6, "datetime", SimpleNamespace(now=lambda tz: now))
    monkeypatch.setattr(c6, "check_queue", delayed_check)
    with pytest.raises(ReplySequenceError) as failure:
        await queue(sessions, command)
    assert now == deadline and failure.value.code == "c6_unavailable"
    async with sessions() as s:
        assert await s.get(AuditLog, c6.SLOT) is None
        assert all(notices.KEY not in d.prompt_context for d in await s.scalars(select(ReplyDraft)))
        assert await s.scalar(select(SendAttempt)) is None


class OwnerBot:
    def __init__(self, mode):
        self.mode = mode
        self.calls = []

    async def get_business_connection(self, *, business_connection_id):
        result = await _probe(business_connection_id)
        if self.mode == "drift":
            result["result"]["user"]["id"] = 99
        return result

    async def send_message(self, **payload):
        self.calls.append(payload)
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "429":
            raise TelegramApiError(error_code=429, description="test", http_status=429,
                                   retry_after=60)
        return {"ok": True, "result": {
            "message_id": 321, "chat": {"type": "private", "id": 10101},
            "text": payload["text"], "from": {"is_bot": True, "id": 123},
        }}


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "expected"), [
    ("normal", "sent"), ("timeout", "unknown"), ("429", "rejected"),
    ("drift", "unavailable"), ("wrong_event", "unavailable"), ("restart", "disabled"),
    ("newer_event", "unavailable"),
])
async def test_trial_interrupt_and_concurrent_dispatch(previews, mode, expected, monkeypatch):
    sessions, seed, command = previews
    series = await queue(sessions, command)
    assert notices.generation() is None and notices._trial_key() is None
    async with sessions.begin() as s:
        draft = await s.get(ReplyDraft, command.draft_ids[0])
        assert draft.prompt_context[notices.KEY]["notice_generation"] == notices.C6
        # The first synthetic delivery is already committed before the interruption.
        s.add(SendAttempt(
            reply_draft_id=draft.id, reply_task_id=draft.reply_task_id,
            conversation_id=draft.conversation_id, account_id=draft.account_id,
            project_id=draft.project_id, principal_subject=OWNER.subject,
            status="sent", account_label="RU", target_chat_id=seed.recipient_chat_id,
            business_connection_id=seed.business_connection_id, provider_message_id="88",
            finished_at=datetime.now(UTC),
        ))
    for _ in range(2):
        await receive(sessions, seed, update_id=1011, content={
            "text": "Other" if mode == "wrong_event" else c6.INTERRUPT,
            "from": {"id": 20202, "is_bot": False},
            "chat": {"type": "private", "id": 20202},
        })
    assert notices._trial_key() == notices.notice_key(series.account_id, str(series.sequence_id))
    if mode == "restart":
        monkeypatch.setattr(notices, "_wake", None)
    if mode == "newer_event":
        await receive(sessions, seed, update_id=1012)
    bot = OwnerBot(mode)
    await asyncio.gather(*(dispatch_notice(sessions, bot, _settings()) for _ in range(2)))
    await dispatch_notice(sessions, bot, _settings())
    assert len(bot.calls) == int(mode in ("normal", "timeout", "429"))
    if bot.calls:
        assert bot.calls == [{"chat_id": "10101", "text": (
            "Серия остановлена из-за нового ответа. Подтверждено 1 из 2. "
            "Осталось 1. Продолжение только после просмотра."
        )}]
    async with sessions() as s:
        history, = await scoped_sequence_status(
            s, scope=OWNER.access_scope, principal_subject=OWNER.subject, task_id=seed.task_id,
        )
        assert history["owner_notice"]["state"] == expected
        assert history["owner_notice"]["confirmed"] is (expected == "sent")
        assert history["sent_count"] == history["stopped_count"] == 1
        assert history["auto_resume"] is False
        assert (await s.scalars(select(SendAttempt))).one().status == "sent"
    assert notices.generation() is None and notices._trial_key() is None
