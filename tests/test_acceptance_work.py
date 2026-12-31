"""One Work approval, no private bot command, real queue with isolated Telegram."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from app.application.reply_drafts import SaveReplyDraftCommand, SaveReplyDraftService
from app.application.reply_sequences import (
    QueueApprovedReplySequenceCommand,
    QueueApprovedReplySequenceService,
    ReplySequenceError,
)
from app.infrastructure.dialog_snapshots import dialog_event_revision
from app.infrastructure.reply_drafts import SqlReplyDraftWriter
from app.infrastructure.reply_sequences import SqlReplySequenceWriter
from app.models.domain import Conversation, ReplyTask, SendAttempt
from app.worker.reply_sequences import run_reply_sequence_once
from sqlalchemy import select, update

from test_acceptance_entry import settings
from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER
from test_acceptance_text import _ack, _probe


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_one_work_confirmation_two_scheduled_messages(trial):  # noqa: F811
    factory, _, _, _ = trial
    async with factory.begin() as s:
        task = (await s.scalars(select(ReplyTask))).one()
        dialog = await s.get(Conversation, task.conversation_id)
        dialog.last_inbound_at = datetime.now(UTC)
        await s.flush()
        revision = await dialog_event_revision(s, conversation=dialog)
        drafts = [
            await SaveReplyDraftService(SqlReplyDraftWriter(s)).execute(SaveReplyDraftCommand(
                principal=OWNER, task_id=task.id, text=f"Gate #1012 · Work · {i}/2",
                text_format="plain", expected_context_snapshot="77",
                expected_context_revision=revision,
            ))
            for i in [1, 2]
        ]
        cmd = QueueApprovedReplySequenceCommand(
            principal=OWNER, draft_ids=tuple(d.draft_id for d in drafts),
            confirmed=False, expected_account="RU", expected_recipient_chat_id="20202",
            expected_payload_sha256s=tuple(d.formatting.payload_sha256 for d in drafts),
            expected_context_revision=revision,
        )
        # Backdate only the isolated queue so the second slot is due on its clock.
        q = QueueApprovedReplySequenceService(SqlReplySequenceWriter(
            s, now=datetime.now(UTC) - timedelta(seconds=62),
        ))
        with pytest.raises(ReplySequenceError, match="confirmation"):
            await q.execute(cmd)
        result = await q.execute(replace(cmd, confirmed=True))
        assert result.dispatch_mode == "scheduled" and result.interval_seconds == 60

    telegram = AsyncMock()
    seen = []

    async def probe(**kw):
        return await _probe(kw["business_connection_id"])

    async def send(**kw):
        assert str(kw["chat_id"]) == "20202"
        seen.append(kw["text"])
        ack = _ack(kw["text"])
        ack["result"]["message_id"] += len(seen)
        return ack

    telegram.get_business_connection.side_effect = probe
    telegram.send_plain_message.side_effect = send

    async def tick():
        return await run_reply_sequence_once(
            settings=settings(), session_factory=factory, telegram=telegram,
        )

    assert await tick() == 1
    assert await tick() == 0
    async with factory.begin() as s:
        await s.execute(
            update(SendAttempt).values(finished_at=datetime.now(UTC) - timedelta(seconds=61))
        )
    assert await tick() == 1
    assert await tick() == 0
    assert seen == [d.text for d in drafts]
