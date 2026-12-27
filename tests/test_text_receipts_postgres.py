"""Contradictory post-dispatch evidence cannot confirm a send or enable retry."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.application.telegram_formatting import FORMAT_KEY, compile_text
from app.infrastructure import sequence_notice as notices
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.models.domain import AuditLog, Message, ReplyDraft, SendAttempt
from sqlalchemy import func, select

from test_dialog_snapshots_postgres import receive
from test_reply_sends_postgres import (
    _command,
    _ImmediateTelegram,
    _postgres_sessions,
    _seed_reply,
    _settings,
)
from test_reply_sequence_tailstop_postgres import OwnerBot, queue, status, tick


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Receipt:
    def __init__(self, change):
        self.change = change

    def reply(self, kwargs):
        message = {
            "message_id": 321,
            "chat": {"id": int(kwargs["chat_id"]), "type": "private"},
            "text": kwargs["text"],
        }
        if "business_connection_id" in kwargs:
            message["business_connection_id"] = kwargs["business_connection_id"]
        return {"ok": True, "result": {**message, **self.change}}


class Business(_ImmediateTelegram):
    def __init__(self, receipt):
        super().__init__()
        self.receipt = receipt

    async def send_plain_message(self, **kwargs):
        self.send_calls += 1
        return self.receipt.reply(kwargs)

    async def send_formatted_message(self, **kwargs):
        assert kwargs["entities"]
        return await self.send_plain_message(**kwargs)


CASES = [
    {},
    {"chat": {"id": 77777}},
    {"chat": {}},
    {"business_connection_id": "unexpected"},
    {"text": "unexpected"},
]


@pytest.mark.anyio
@pytest.mark.parametrize("change", CASES)
@pytest.mark.parametrize("formatted", [False, True])
async def test_business_receipt_replays_without_new_effect(formatted, change):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        command = _command(seed, seed.draft_ids[0])
        if formatted:
            preview = compile_text("**synthetic**", "markdown")
            async with sessions.begin() as s:
                draft = await s.get(ReplyDraft, command.draft_id)
                draft.draft_text = preview.text
                draft.prompt_context = {**draft.prompt_context, FORMAT_KEY: preview.to_dict()}
            command = replace(command, expected_payload_sha256=preview.payload_sha256)

        bot = Business(Receipt(change))
        for replay in (False, True):
            async with sessions() as session:
                result = await SqlTelegramReplySender(
                    session=session, telegram=bot, settings=_settings()
                ).send(command)
            assert result.idempotent_replay is replay
            assert result.status == ("unknown" if change else "sent")
            assert result.sent is (not change)
            assert result.provider_message_id == (None if change else "321")
            assert "unexpected" not in repr(result)
        assert bot.send_calls == bot.probe_calls == 1
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(SendAttempt)) == 1
            outbound = await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.source == "gate-approved-draft")
            )
            assert outbound == int(not change)


@pytest.mark.anyio
@pytest.mark.parametrize("change", CASES)
async def test_notice_receipt_does_not_resume_or_retry(monkeypatch, change):
    class Notice(OwnerBot):
        async def send_message(self, **kwargs):
            self.notices.append(kwargs)
            return Receipt(change).reply(kwargs)

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions, draft_count=2)
        monkeypatch.setattr(notices, "TELEGRAM_MARK_RU_ACCOUNT_ID", seed.account_id)
        monkeypatch.setenv("GATE_REPLY_SEQUENCE_NOTICE_GENERATION", str(uuid4()))
        clock = [datetime.now(UTC)]
        queued = await queue(sessions, seed, clock[0])
        bot = Notice("normal")
        assert await tick(sessions, bot, clock) == 1
        await receive(sessions, seed, update_id=77, content={"text": "synthetic reply"})
        for _ in range(2):
            await notices.dispatch_notice(sessions, bot, _settings())
        result = await status(sessions, seed)
        assert not result["auto_resume"]
        assert result["owner_notice"]["state"] == ("unknown" if change else "sent")
        assert result["owner_notice"]["confirmed"] is (not change)
        assert len(bot.notices) == len(bot.plain_calls) == 1
        async with sessions() as s:
            row = await s.get(
                AuditLog, notices.notice_key(seed.account_id, str(queued.sequence_id))
            )
            assert row.metadata_["receipt"] == (None if change else 321)
            assert "unexpected" not in repr(row.metadata_)
