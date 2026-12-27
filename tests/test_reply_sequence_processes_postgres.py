"""Cross-process journal admission with a synthetic Telegram adapter and barriers."""

import asyncio
import multiprocessing
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.core.config import Settings
from app.infrastructure import reply_sends, reply_sequence_state
from app.models.domain import AuditLog, Conversation, Message, ReplyDraft, ReplyTask, SendAttempt
from app.worker.reply_sequences import run_reply_sequence_once
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from test_dialog_snapshots_postgres import receive
from test_reply_sends_postgres import _postgres_sessions, _seed_reply, _settings
from test_reply_sequence_tailstop_postgres import Recorder, queue, status


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _process(schema, channel, limit):
    try:
        if not re.fullmatch("reply_send_test_[0-9a-f]{32}", schema):
            raise ValueError("unexpected test schema")
        asyncio.run(_serve(schema, channel, limit))
    except BaseException as exc:
        channel.send(("failure", type(exc).__name__))
        raise SystemExit(1) from None
    finally:
        channel.close()


async def _serve(schema, channel, limit):
    db = create_async_engine(
        Settings(_env_file=None).database_url,
        connect_args={"server_settings": {
            "search_path": schema, "application_name": schema,
        }},
        hide_parameters=True,
    )
    sessions = async_sessionmaker(db, expire_on_commit=False)
    settings = _settings().model_copy(update={"gate_reply_sequence_max_in_flight": limit})

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    reply_sends.datetime = reply_sequence_state.datetime = Clock

    class Provider(Recorder):
        async def send_plain_message(self, **kwargs):
            target = {"12345": "A", "54321": "B"}[kwargs["chat_id"]]
            position = int(kwargs["text"].split()[-1])
            self.plain_calls.append((target, position))
            if action == "barrier":
                channel.send(("entered", target, position))
                assert channel.poll(120) and channel.recv() == "release"
            if action == "unknown":
                raise httpx.ReadTimeout("synthetic")
            return {"ok": True, "result": {"message_id": 1000 + position}}

    try:
        async with db.connect() as conn:
            channel.send(("ready", await conn.scalar(text("select pg_backend_pid()"))))
        while channel.poll(150):
            command = channel.recv()
            if command == "exit":
                return
            action, instant = command
            provider = Provider()
            count = await run_reply_sequence_once(
                settings=settings, session_factory=sessions, telegram=provider, now=instant,
            )
            channel.send(("done", count, sorted(provider.plain_calls)))
    finally:
        await db.dispose()


async def _read(channel):
    assert await asyncio.to_thread(channel.poll, 90), "poller timed out"
    return channel.recv()


@asynccontextmanager
async def _pollers(sessions, limit):
    async with sessions() as session:
        schema = await session.scalar(text("SELECT current_schema()"))
    ctx = multiprocessing.get_context("spawn")
    owned = []
    try:
        for _ in range(2):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=_process, args=(schema, child, limit))
            process.start()
            child.close()
            owned.append((process, parent))
        one, two = owned
        assert one[0].pid != two[0].pid
        a, b = await asyncio.gather(_read(one[1]), _read(two[1]))
        assert a[0] == b[0] == "ready" and a[1] != b[1]
        yield one[1], two[1]
        for _, parent in owned:
            parent.send("exit")
        for process, _ in owned:
            await asyncio.to_thread(process.join, 15)
            assert process.exitcode == 0
    finally:
        for process, parent in owned:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)
            if process.is_alive():
                process.kill()
                await asyncio.to_thread(process.join, 5)
            parent.close()


async def _another_dialog(sessions, a):
    """Same bot, account, connection and project, but an independent chat."""
    b = await _seed_reply(sessions, draft_count=2)
    async with sessions() as session:
        conversation = await session.get(Conversation, b.conversation_id)
        trigger = await session.get(Message, b.trigger_message_id)
        task = await session.get(ReplyTask, b.task_id)
        drafts = [await session.get(ReplyDraft, draft_id) for draft_id in b.draft_ids]
        for row in (conversation, trigger, task, *drafts):
            row.account_id, row.project_id = a.account_id, a.project_id
        for row in (conversation, trigger):
            row.bot_id, row.chat_id = a.bot_id, "54321"
            row.business_connection_id = a.business_connection_id
        trigger.sender_id = "54321"
        await session.commit()
    return replace(
        b, account_id=a.account_id, project_id=a.project_id, bot_id=a.bot_id,
        business_connection_id=a.business_connection_id, recipient_chat_id="54321",
    )


async def _attempts(sessions):
    async with sessions() as session:
        rows = (await session.execute(select(
            SendAttempt.reply_draft_id, SendAttempt.status,
        ))).all()
        assert len(rows) == len(dict(rows))
        return dict(rows)


async def _check_pending(sessions, seed, stage):
    result = await status(sessions, seed)
    assert result["state"] == "scheduled", (
        stage, result["stop_reason"],
        [(i["state"], i["error_code"]) for i in result["items"]],
    )


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "failure"), [(1, False), (2, False), (2, True)])
async def test_two_processes_respect_slots_pause_and_order(limit, failure):
    async with _postgres_sessions() as sessions:
        a = await _seed_reply(sessions, draft_count=2)
        b = await _another_dialog(sessions, a)
        now = datetime.now(UTC)
        await queue(sessions, a, now)
        async with _pollers(sessions, limit) as (first, second):
            first.send(("barrier", now))
            assert await _read(first) == ("entered", "A", 1)
            async with sessions() as observer:
                # The sending marker is durable and no sender transaction spans RPC.
                assert await observer.scalar(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE "
                    "application_name=current_schema() AND xact_start IS NOT NULL"
                )) == 0
            await queue(sessions, b, now)
            second.send(("unknown" if failure else "run", now))
            busy = {a.draft_ids[0]: "sending"}
            if limit == 1:
                assert await _read(second) == ("done", 0, [])
            else:
                assert await _read(second) == ("done", int(not failure), [("B", 1)])
                busy[b.draft_ids[0]] = "unknown" if failure else "sent"
            assert await _attempts(sessions) == busy
            await _check_pending(sessions, a, "before first releases")
            first.send("release")
            assert await _read(first) == ("done", 1, [("A", 1)])
            await _check_pending(sessions, a, "after release")
            if limit == 1:
                second.send(("run", now))
                assert await _read(second) == ("done", 1, [("B", 1)])
            for update_id in (101, 101, 102):
                await receive(sessions, a, update_id=update_id, owner=True, content={
                    "message_id": 1001, "text": "Approved draft 1",
                })
            await _check_pending(sessions, a, "after repeated own echo")
            assert (await status(sessions, a))["sent_count"] == 1
            assert (await status(sessions, b))["sent_count"] == int(not failure)
            async with sessions() as session:
                session.add(AuditLog(
                    actor="telegram", action="business_send_retry_after", bot_id=a.bot_id,
                    metadata_={"until": (now + timedelta(seconds=65)).isoformat()},
                ))
                await session.commit()
            for poller in (first, second):
                poller.send(("run", now + timedelta(seconds=60)))
            for poller in (first, second):
                assert await _read(poller) == ("done", 0, [])
            assert len(await _attempts(sessions)) == 2
            await _check_pending(sessions, a, "after pause")
            first.send(("run", now + timedelta(seconds=65)))
            expected = [("A", 2)] if failure else [("A", 2), ("B", 2)]
            result = await _read(first)
            if result != ("done", len(expected), expected):
                await _check_pending(sessions, a, "failed A after pause")
            assert result == ("done", len(expected), expected)
            second.send(("run", now + timedelta(days=1)))
            assert await _read(second) == ("done", 0, [])
            assert (await status(sessions, a))["sent_count"] == 2
            assert (await status(sessions, b))["sent_count"] == (0 if failure else 2)
            assert len(await _attempts(sessions)) == 2 + len(expected)


@pytest.mark.anyio
async def test_same_chat_has_only_one_inflight_attempt_across_processes():
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions, draft_count=4)
        a = replace(seed, draft_ids=seed.draft_ids[:2])
        b = replace(seed, draft_ids=seed.draft_ids[2:])
        now = datetime.now(UTC)
        await queue(sessions, a, now)
        async with _pollers(sessions, 2) as (first, second):
            first.send(("barrier", now))
            assert await _read(first) == ("entered", "A", 1)
            await queue(sessions, b, now)
            second.send(("run", now))
            assert await _read(second) == ("done", 0, [])
            assert await _attempts(sessions) == {a.draft_ids[0]: "sending"}
            first.send("release")
            assert await _read(first) == ("done", 1, [("A", 1)])
            assert await _attempts(sessions) == {a.draft_ids[0]: "sent"}


@pytest.mark.anyio
async def test_two_preflighted_chats_share_unchanged_business_connection():
    from app.models.domain import TelegramBusinessConnection

    async with _postgres_sessions() as sessions:
        a = await _seed_reply(sessions, draft_count=2)
        b = await _another_dialog(sessions, a)
        now = datetime.now(UTC)
        for seed in a, b:
            await queue(sessions, seed, now)

        async def state():
            async with sessions() as session:
                return (await session.execute(select(
                    TelegramBusinessConnection.last_update_at,
                    TelegramBusinessConnection.updated_at,
                    TelegramBusinessConnection.rights,
                    TelegramBusinessConnection.is_enabled,
                ).where(TelegramBusinessConnection.account_id == a.account_id))).one()

        initial = await state()
        ready = asyncio.Barrier(2)

        class Pair(Recorder):
            async def get_business_connection(self, *, business_connection_id):
                assert business_connection_id == a.business_connection_id
                await ready.wait()
                return await super().get_business_connection(
                    business_connection_id=business_connection_id,
                )

        provider = Pair()
        async with asyncio.timeout(30):
            count = await run_reply_sequence_once(
                settings=_settings().model_copy(update={"gate_reply_sequence_max_in_flight": 2}),
                session_factory=sessions, telegram=provider, now=now,
            )
        final = await state()
        assert initial[2:] == final[2:]
        reasons = [(await status(sessions, seed))["stop_reason"] for seed in (a, b)]
        assert count == 2, (reasons, initial[:2] != final[:2])
        assert initial == final
        assert sorted(c["chat_id"] for c in provider.plain_calls) == ["12345", "54321"]


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["probe", "reserved"])
@pytest.mark.parametrize("change", ["rights", "revoked", "reconnected", "peer", "timestamp"])
async def test_same_id_business_changes_still_refuse_dispatch(stage, change):
    from app.application.reply_sends import ReplySendError
    from app.infrastructure.reply_sends import SqlTelegramReplySender
    from app.infrastructure.reply_sequence_state import ScheduledBinding
    from app.models.domain import TelegramBusinessConnection

    from test_reply_sends_postgres import _command

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions, draft_count=2)
        queued = await queue(sessions, seed, datetime.now(UTC))

        async def change_connection():
            async with sessions() as writer:
                connection = await writer.scalar(select(TelegramBusinessConnection))
                original = connection.business_connection_id
                if change == "rights":
                    connection.rights = {"can_reply": False}
                elif change in ("revoked", "reconnected"):
                    connection.is_enabled = False
                elif change == "peer":
                    connection.telegram_user_id += 1
                else:
                    connection.last_update_at += timedelta(seconds=1)
                await writer.commit()
                if change == "reconnected":
                    connection.is_enabled = True
                    await writer.commit()
                assert connection.business_connection_id == original

        class Race(SqlTelegramReplySender):
            async def _probe_connection(self, intent):
                probe = await super()._probe_connection(intent)
                if stage == "probe":
                    await change_connection()
                return probe

            async def _admit_dispatch(self, **kwargs):
                if stage == "reserved":
                    await change_connection()
                await super()._admit_dispatch(**kwargs)

        provider = Recorder()
        async with sessions() as session:
            sender = Race(
                session=session, telegram=provider, settings=_settings(),
                scheduled=ScheduledBinding(
                    seed.task_id, seed.conversation_id, str(queued.sequence_id), 0,
                ),
            )
            with pytest.raises(ReplySendError) as caught:
                await sender.send(_command(seed, seed.draft_ids[0]))
            assert caught.value.code == "send_context_changed"
            assert not provider.plain_calls
        expected = {} if stage == "probe" else {seed.draft_ids[0]: "failed"}
        assert await _attempts(sessions) == expected


@pytest.mark.anyio
async def test_scheduled_probe_still_persists_changed_rights_before_final_admission():
    from app.models.domain import TelegramBusinessConnection

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions, draft_count=2)
        now = datetime.now(UTC)
        await queue(sessions, seed, now)

        class Fresh(Recorder):
            async def get_business_connection(self, *, business_connection_id):
                response = await super().get_business_connection(
                    business_connection_id=business_connection_id,
                )
                response["result"]["rights"]["can_read_messages"] = True
                return response

        provider = Fresh()
        assert await run_reply_sequence_once(
            settings=_settings(), session_factory=sessions, telegram=provider, now=now,
        ) == 1
        async with sessions() as reader:
            connection = await reader.scalar(select(TelegramBusinessConnection))
            assert connection.rights == {"can_reply": True, "can_read_messages": True}
        assert len(provider.plain_calls) == 1
