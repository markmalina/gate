"""F3. Observe actual receipt locks and statement counts on disposable PostgreSQL."""

import re
from datetime import timedelta
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.infrastructure import reply_sends
from app.infrastructure.dialog_snapshots import dialog_snapshot
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.models.domain import Conversation, ConversationStatus, Message, ReplyDraft, ReplyTask
from sqlalchemy import event, func, select
from sqlalchemy.engine import make_url

from test_reply_sends_postgres import (
    _command,
    _dismiss_task_and_close_conversation,
    _LiteralRecordingTelegram,
    _postgres_sessions,
    _seed_reply,
    _settings,
    _TimeoutTelegram,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _prepare(sessions, size):
    seed = await _seed_reply(sessions)
    command = _command(seed, seed.draft_ids[0])
    async with sessions.begin() as session:
        conversation = await session.get(Conversation, seed.conversation_id)
        trigger = await session.get(Message, seed.trigger_message_id)
        tasks = []
        for n in range(1, size):
            key = uuid4()
            session.add(Message(
                id=key, bot_id=seed.bot_id, account_id=seed.account_id, project_id=seed.project_id,
                direction="inbound", source="telegram", event_type="business_message",
                chat_id=seed.recipient_chat_id, sender_id=seed.recipient_chat_id,
                business_connection_id=seed.business_connection_id, text="synthetic", payload={},
                received_at=trigger.received_at - timedelta(seconds=n),
            ))
            tasks.append(ReplyTask(
                account_id=seed.account_id, project_id=seed.project_id,
                conversation_id=seed.conversation_id, trigger_message_id=key,
                status="needs_reply", priority=100, reason="synthetic",
            ))
        await session.flush()
        session.add_all(tasks)
        await session.flush()
        draft = await session.get(ReplyDraft, command.draft_id)
        draft.prompt_context = {"dialog_snapshot": await dialog_snapshot(
            session, scope=command.principal.access_scope, conversation=conversation,
        )}
    return command, seed.conversation_id


def _signature(statement):
    sql = " ".join(statement.lower().split())
    if "pg_advisory_xact_lock" in sql:
        return "ingress"
    match = re.search(r"\b(?:from|update|insert into) ([a-z_]+)", sql)
    assert match
    if "for update" in sql:
        if match[1] == "reply_tasks":
            assert "order by reply_tasks.id for update" in sql
        return "lock " + match[1]
    return sql.split()[0] + " " + match[1]


@pytest.mark.anyio
async def test_receipt_statement_count_and_lock_order(record_property):
    url = Settings(_env_file=None).database_url
    if not url or make_url(url).host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("requires a local disposable PostgreSQL instance")

    traces = []
    active = False
    trace = []
    connections = set()

    class ObservedSender(SqlTelegramReplySender):
        async def _finalize_success(self, **kwargs):
            nonlocal active
            active = True
            try:
                return await super()._finalize_success(**kwargs)
            finally:
                active = False

    def observe(conn, cursor, statement, parameters, context, executemany):
        if active:
            connections.add(id(conn))
            trace.append(_signature(statement))

    def commit(conn):
        if active:
            connections.add(id(conn))
            trace.append("commit")

    async with _postgres_sessions() as sessions:
        engine = sessions.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", observe)
        event.listen(engine, "commit", commit)
        try:
            for size in (1, 10, 100):
                command, dialog_id = await _prepare(sessions, size)
                telegram = _LiteralRecordingTelegram()
                trace.clear()
                connections.clear()
                async with sessions() as session:
                    result = await ObservedSender(
                        session=session, telegram=telegram, settings=_settings(),
                    ).send(command)
                    assert not session.in_transaction()
                assert result.sent and len(telegram.plain_calls) == 1
                assert len(connections) == 1
                assert trace[-1] == "commit" and trace.count("commit") == 1
                locks = [op for op in trace if op == "ingress" or op.startswith("lock ")]
                assert locks == [
                    "ingress", "lock send_attempts", "lock conversations",
                    "lock reply_tasks", "lock reply_drafts",
                ]
                assert trace.count("update reply_tasks") == 1
                assert trace.count("insert messages") == 1
                async with sessions() as session:
                    assert await session.scalar(
                        select(func.count()).select_from(ReplyTask).where(
                            ReplyTask.conversation_id == dialog_id, ReplyTask.status == "replied",
                        )
                    ) == size
                traces.append(trace.copy())
        finally:
            event.remove(engine, "before_cursor_execute", observe)
            event.remove(engine, "commit", commit)
    assert traces[0] == traces[1] == traces[2]
    record_property("receipt_steps", " | ".join(traces[0]))


@pytest.mark.anyio
async def test_committed_receipt_survives_projection_error(monkeypatch):
    url = Settings(_env_file=None).database_url
    if not url or make_url(url).host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("requires a local disposable PostgreSQL instance")

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        command = _command(seed, seed.draft_ids[0])
        telegram = _LiteralRecordingTelegram()
        async with sessions() as session:
            sender = SqlTelegramReplySender(
                session=session, telegram=telegram, settings=_settings(),
            )

            def fail_projection(**kwargs):
                assert not session.in_transaction()
                raise ValueError("synthetic presentation failure")

            monkeypatch.setattr(sender, "_attempt_result", fail_projection)
            with pytest.raises(ValueError, match="synthetic presentation failure"):
                await sender.send(command)

        async with sessions() as session:
            replay = await SqlTelegramReplySender(
                session=session, telegram=telegram, settings=_settings(),
            ).send(command)
        assert replay.sent and replay.idempotent_replay and replay.provider_message_id == "700"
        assert len(telegram.plain_calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("terminal", [ConversationStatus.CLOSED, ConversationStatus.MUTED])
async def test_human_decision_between_receipt_read_and_lock(monkeypatch, terminal):
    url = Settings(_env_file=None).database_url
    if not url or make_url(url).host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("requires a local disposable PostgreSQL instance")

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        command = _command(seed, seed.draft_ids[0])
        telegram = _LiteralRecordingTelegram()
        ingress = reply_sends.lock_dialog_ingress
        decided = False

        async def close_before_ingress(session):
            nonlocal decided
            if telegram.plain_calls and not decided:
                await _dismiss_task_and_close_conversation(
                    sessions, seed=seed, conversation_status=terminal.value,
                )
                decided = True
            await ingress(session)

        monkeypatch.setattr(reply_sends, "lock_dialog_ingress", close_before_ingress)
        for replay in (False, True):
            async with sessions() as session:
                result = await SqlTelegramReplySender(
                    session=session, telegram=telegram, settings=_settings(),
                ).send(command)
            assert result.sent and result.idempotent_replay is replay
            assert decided and len(telegram.plain_calls) == 1
            async with sessions() as session:
                conversation = await session.get(Conversation, seed.conversation_id)
                assert conversation.status == terminal.value
                assert not conversation.requires_reply
                assert conversation.last_outbound_at is not None


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["failed", "unknown"])
async def test_failure_commit_survives_projection_error(monkeypatch, outcome):
    url = Settings(_env_file=None).database_url
    if not url or make_url(url).host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("requires a local disposable PostgreSQL instance")

    class Reject(_TimeoutTelegram):
        async def send_plain_message(self, **kwargs):
            self.send_calls += 1
            raise reply_sends.TelegramApiError(error_code=400, description="rejected")

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        command = _command(seed, seed.draft_ids[0])
        telegram = Reject() if outcome == "failed" else _TimeoutTelegram()
        async with sessions() as session:
            sender = SqlTelegramReplySender(
                session=session, telegram=telegram, settings=_settings(),
            )

            def fail_projection(**kwargs):
                raise ValueError("synthetic presentation failure")

            monkeypatch.setattr(sender, "_attempt_result", fail_projection)
            with pytest.raises(ValueError, match="synthetic presentation failure"):
                await sender.send(command)

        async with sessions() as session:
            replay = await SqlTelegramReplySender(
                session=session, telegram=telegram, settings=_settings(),
            ).send(command)
        assert replay.status == outcome
        assert not replay.sent and replay.idempotent_replay
        assert replay.error_code == (
            "telegram_api_400" if outcome == "failed" else "telegram_timeout"
        )
        assert telegram.send_calls == telegram.probe_calls == 1
