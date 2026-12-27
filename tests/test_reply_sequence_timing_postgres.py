"""Calendar and pre-RPC deferral checks with synthetic PostgreSQL journals only."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from app.application.reply_sends import ReplySendError
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.infrastructure.reply_sequences import SqlReplySequenceWriter
from app.models.domain import AuditLog, ReplyDraft, SendAttempt
from app.models.reply_media import ReplyMediaBudgetReservation, ReplyMediaExecutionBudget
from sqlalchemy import select

from test_reply_sends_postgres import (
    _command,
    _postgres_sessions,
    _seed_reply,
    _sequence_command,
    _settings,
)
from test_reply_sequence_tailstop_postgres import Recorder, clock, tick

sequence_clock = clock


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def setup(sessions, first_due, mode):
    seed = await _seed_reply(sessions, draft_count=2)
    async with sessions.begin() as s:
        queued = await SqlReplySequenceWriter(s, now=first_due).queue(
            replace(_sequence_command(seed, seed.draft_ids), dispatch_mode=mode),
        )
    return tuple(replace(_command(seed, draft), sequence_id=queued.sequence_id)
                 for draft in seed.draft_ids)


async def deliver(sessions, telegram, command, sender=SqlTelegramReplySender):
    async with sessions() as session:
        return await sender(session=session, settings=_settings(), telegram=telegram).send(command)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["work", "scheduled"])
async def test_direct_calendar_bound_and_exact_replay(mode, sequence_clock):
    now = sequence_clock
    due = now[0] + timedelta(seconds=90)
    async with _postgres_sessions() as sessions:
        first, _ = await setup(sessions, due, mode)
        telegram = Recorder()
        for delta in (90, 0.001):
            now[0] = due - timedelta(seconds=delta)
            with pytest.raises(ReplySendError, match="Wait") as wait:
                await deliver(sessions, telegram, first)
            assert wait.value.code == "sequence_not_due"
            assert not telegram.plain_calls
        async with sessions() as s:
            assert await s.scalar(select(SendAttempt)) is None
        now[0] = due
        assert (await deliver(sessions, telegram, first)).sent
        now[0] -= timedelta(seconds=30)
        replay = await deliver(sessions, telegram, first)
        assert replay.sent and replay.idempotent_replay
        assert len(telegram.plain_calls) == 1


@pytest.mark.anyio
async def test_legacy_work_without_schedule_keeps_receipt_deadline(sequence_clock):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        first, second = await setup(sessions, now[0], "work")
        async with sessions.begin() as s:
            for draft in await s.scalars(select(ReplyDraft)):
                meta = dict(draft.prompt_context["reply_sequence"])
                del meta["scheduled_at"]
                draft.prompt_context = {**draft.prompt_context, "reply_sequence": meta}
        telegram = Recorder()
        assert await tick(sessions, telegram, now) == 0
        assert (await deliver(sessions, telegram, first)).sent
        now[0] += timedelta(seconds=59, milliseconds=999)
        with pytest.raises(ReplySendError) as wait:
            await deliver(sessions, telegram, second)
        assert wait.value.code == "sequence_not_due"
        now[0] += timedelta(milliseconds=1)
        assert (await deliver(sessions, telegram, second)).sent
        assert len(telegram.plain_calls) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["work", "scheduled"])
async def test_clock_reversal_at_admission_only_releases_own_unstarted_slot(mode, sequence_clock):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        first, _ = await setup(sessions, now[0], mode)
        if mode == "work":
            first = replace(first, execution_id="synthetic-timing")
            async with sessions.begin() as s:
                s.add(ReplyMediaExecutionBudget(
                    workspace_id=first.principal.access_scope.workspace_id,
                    principal_subject=first.principal.subject, execution_id=first.execution_id,
                    expires_at=now[0] + timedelta(hours=1),
                    writes_reserved=1, messages_reserved=2,
                ))
        telegram = Recorder()

        class Rewind(SqlTelegramReplySender):
            async def _admit_dispatch(self, **kwargs):
                now[0] -= timedelta(milliseconds=1)
                await super()._admit_dispatch(**kwargs)

        with pytest.raises(ReplySendError) as wait:
            await deliver(sessions, telegram, first, Rewind)
        assert wait.value.code == "sequence_not_due"
        assert not telegram.plain_calls
        async with sessions() as s:
            assert await s.scalar(select(SendAttempt)) is None
            assert await s.scalar(select(ReplyMediaBudgetReservation)) is None
            if mode == "work":
                budget = await s.scalar(select(ReplyMediaExecutionBudget))
                assert (budget.writes_reserved, budget.messages_reserved) == (1, 2)
            events = (await s.scalars(select(AuditLog).where(AuditLog.action.in_([
                "reply_send_reserved_from_mcp", "reply_sequence_pre_dispatch_deferred",
            ])))).all()
            assert len(events) == 2
            assert len({event.metadata_["attempt_id"] for event in events}) == 1
        now[0] += timedelta(milliseconds=1)
        if mode == "scheduled":
            assert await tick(sessions, telegram, now) == 1
        else:
            assert (await deliver(sessions, telegram, first)).sent
        assert (await deliver(sessions, telegram, first)).idempotent_replay
        assert len(telegram.plain_calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["sent", "unknown", "sending"])
async def test_conflicting_durable_evidence_never_releases_the_fence(status, sequence_clock):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        first, _ = await setup(sessions, now[0], "work")
        telegram = Recorder()

        class Contested(SqlTelegramReplySender):
            async def _admit_dispatch(self, **kwargs):
                async with sessions.begin() as s:
                    attempt = await s.scalar(select(SendAttempt))
                    attempt.status = status
                    if status != "unknown":
                        attempt.provider_message_id = "123"
                    if status != "sending":
                        attempt.finished_at = now[0]
                raise ReplySendError(code="sequence_not_due", message="synthetic")

        with pytest.raises(ReplySendError):
            await deliver(sessions, telegram, first, Contested)
        async with sessions() as s:
            attempt = await s.scalar(select(SendAttempt))
            assert attempt.status == status
            assert not await s.scalar(select(AuditLog).where(
                AuditLog.action == "reply_sequence_pre_dispatch_deferred",
            ))
        assert (await deliver(sessions, telegram, first)).idempotent_replay
        assert not telegram.plain_calls


@pytest.mark.anyio
async def test_same_error_after_entering_transport_is_unknown_never_released(sequence_clock):
    async with _postgres_sessions() as sessions:
        first, _ = await setup(sessions, sequence_clock[0], "work")

        class LostAck(Recorder):
            async def send_plain_message(self, **kwargs):
                await super().send_plain_message(**kwargs)
                raise ReplySendError(code="sequence_not_due", message="late response lost")

        telegram = LostAck()
        result = await deliver(sessions, telegram, first)
        assert result.status == "unknown"
        replay = await deliver(sessions, telegram, first)
        assert replay.idempotent_replay and replay.status == "unknown"
        assert len(telegram.plain_calls) == 1


@pytest.mark.anyio
async def test_live_sending_row_alone_cannot_authorize_release(sequence_clock):
    async with _postgres_sessions() as sessions:
        first, _ = await setup(sessions, sequence_clock[0], "work")

        class Sender(SqlTelegramReplySender):
            async def _admit_dispatch(self, **kwargs):
                await super()._admit_dispatch(**kwargs)
                self.reservation = kwargs["reservation"]

        class Interrupted(Recorder):
            async def send_plain_message(self, **kwargs):

                await super().send_plain_message(**kwargs)
                # The provider has accepted, but no receipt is recorded yet.
                assert not await sender._defer_unstarted_sequence(first, sender.reservation)
                raise asyncio.CancelledError


        telegram = Interrupted()
        async with sessions() as s:
            sender = Sender(session=s, settings=_settings(), telegram=telegram)
            with pytest.raises(asyncio.CancelledError):
                await sender.send(first)
            assert not await sender._defer_unstarted_sequence(first, sender.reservation)
        replay = await deliver(sessions, telegram, first)
        assert replay.idempotent_replay and replay.status == "sending"
        assert len(telegram.plain_calls) == 1
