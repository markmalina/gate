"""Synthetic #991 pagination and durable delivery boundaries. No network transports."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from app.application.telegram_processing import AcceptTelegramReceiptCommand
from app.core.telegram_connectors import TelegramConnectorKey
from app.infrastructure.telegram_processing import SqlTelegramReceiptStore
from app.models.domain import TelegramOutboxEvent, TelegramReceipt
from app.personal_telegram import ru_events
from app.personal_telegram.command_scope import utc_now
from app.personal_telegram.ru_event_store import SubscriptionRow
from sqlalchemy import func, select
from telethon.tl import types

from test_personal_by_dialog import (
    BY,
    GROUP,
    NOW,
    OWNER,
    ByBridge,
    ByRead,
    GroupBridge,
    GroupRead,
    GroupTelegram,
    Telegram,
    TelegramBy,
    TelegramOwnerGroup,
)
from test_personal_by_dialog import journal as journal
from test_personal_command_runtime_postgres import pg_runtime as pg_runtime
from test_personal_ru_events import Harness, message
from test_reply_sends_postgres import _postgres_sessions, _seed_reply


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("group", [False, True])
async def test_four_answers_after_240_outgoing_are_repeatable_two_by_two(journal, group):
    peer = GROUP if group else BY
    client = GroupTelegram() if group else Telegram()
    dialog = (
        TelegramOwnerGroup(client, OWNER, peer, BY) if group
        else TelegramBy(client, OWNER, peer, "ConfiguredBy")
    )
    await dialog.resolve()

    async def connected(action):
        return await action(dialog)

    bridge = (GroupBridge if group else ByBridge)(peer, journal, connected)
    query = (GroupRead if group else ByRead)(peer_id=peer, after_id=100, limit=2)
    incoming = [101, 105, 111, 125]
    client.messages = {
        i: types.Message(
            id=i, peer_id=types.PeerChat(-GROUP) if group else types.PeerUser(BY),
            date=NOW, message="test", out=i not in incoming,
            from_id=types.PeerUser(BY if i in incoming else OWNER),
        ) for i in range(100, 366)
    }
    for _ in range(2):
        cursor = None
        pages = []
        for _ in range(5):
            result = await bridge.call(query.model_copy(update={"cursor": cursor}))
            assert result["snapshot_id"] == 365 and result["state"] != "awaiting_reply"
            pages.append([m["message_id"] for m in result["messages"]])
            cursor = result["next_cursor"]
            if not cursor:
                break
        assert cursor is None
        assert pages == [[], [], [125, 111], [105, 101]]
    assert not client.sends


@pytest.mark.anyio
async def test_delivery_key_edit_and_disconnect_on_either_side_of_commit(monkeypatch):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        body = {
            "business_connection_id": seed.business_connection_id,
            "chat": {"id": 12345}, "from": {"id": 12345},
            "message_id": 1, "text": "synthetic",
        }
        original = AcceptTelegramReceiptCommand(
            bot_key=TelegramConnectorKey.BUSINESS.value, update_id=17,
            payload={"update_id": 17, "business_message": body},
            received_at=datetime.now(UTC),
        )

        async def counts():
            async with sessions() as reader:
                return [
                    await reader.scalar(select(func.count()).select_from(table))
                    for table in (TelegramReceipt, TelegramOutboxEvent)
                ]

        for committed in (False, True):
            async with sessions() as writer:
                real_commit = writer.commit

                async def disconnect(committed=committed, real_commit=real_commit):
                    if committed:
                        await real_commit()
                    raise ConnectionError("synthetic disconnect")

                monkeypatch.setattr(writer, "commit", disconnect)
                with pytest.raises(ConnectionError):
                    await SqlTelegramReceiptStore(writer).create_if_absent(original)
            assert await counts() == [int(committed)] * 2

        receipts = []
        for _ in range(10):
            async with sessions() as writer:
                result = await SqlTelegramReceiptStore(writer).create_if_absent(original)
                assert result.duplicate
                receipts.append((result.receipt_id, result.outbox_event_id))
        assert len(set(receipts)) == 1
        assert await counts() == [1, 1]
        edit = replace(original, update_id=19, payload={
            "update_id": 19, "edited_business_message": {**body, "text": "edited"},
        })
        other_chat = replace(original, update_id=29, payload={
            "update_id": 29, "business_message": {**body, "chat": {"id": 54321}},
        })
        other_connector = replace(original, bot_key="test_second_connector")
        for command in (edit, other_chat, other_connector):
            async with sessions() as writer:
                ack = await SqlTelegramReceiptStore(writer).create_if_absent(command)
                assert not ack.duplicate
        assert await counts() == [4, 4]
        async with sessions() as reader:
            events = await reader.execute(select(
                TelegramReceipt.bot_key, TelegramReceipt.update_id, TelegramReceipt.payload,
            ).join(TelegramOutboxEvent, TelegramOutboxEvent.receipt_id == TelegramReceipt.id))
            assert {(bot, update): payload for bot, update, payload in events} == {
                (cmd.bot_key, cmd.update_id): cmd.payload
                for cmd in (original, edit, other_chat, other_connector)
            }


async def _subscribed(pg_runtime, monkeypatch):
    first = Harness(pg_runtime, [message(100)])
    token = await pg_runtime.store.acquire_owner(now=utc_now(), ttl=timedelta(minutes=3))

    async def shared(action):
        return await action(first.client, token)

    async def verify(*args):
        return None

    monkeypatch.setattr(first.worker, "shared_call", shared)
    monkeypatch.setattr(ru_events, "verify_callback", verify)
    assert "result" in await first.subscribe()
    return first


@pytest.mark.anyio
@pytest.mark.parametrize("arrival", ["live", "history"])
async def test_late_ru_event_after_outgoing_watermark(pg_runtime, monkeypatch, arrival):
    harness = await _subscribed(pg_runtime, monkeypatch)
    history = harness.client.history
    history.extend(message(i, outgoing=True) for i in range(102, 342))
    await harness.events._recover()
    assert (await harness.store.active())[0].position == 341
    assert not await harness.rows()
    incoming = message(101)
    if arrival == "history":
        history.append(incoming)
        await harness.events._recover()
    else:
        await harness.events._accept_update(incoming, utc_now())
    assert [row.message_id for row in await harness.rows()] == [101]
    for _ in range(2):
        await harness.events._accept_update(incoming, utc_now())
        await harness.events._accept_update(message(100), utc_now())
        await harness.events._recover()
    assert [row.message_id for row in await harness.rows()] == [101]
    async with pg_runtime.sessions() as session:
        sub = await session.scalar(select(SubscriptionRow))
        assert sub.position == 341 and sub.gap_detected_at is None


@pytest.mark.anyio
async def test_ru_recovery_legacy_floor_full_window_and_rollback(pg_runtime, monkeypatch):
    from sqlalchemy import event

    harness = await _subscribed(pg_runtime, monkeypatch)
    history = harness.client.history
    # Simulate a previous writer whose encrypted target lacked a separate floor.
    async with pg_runtime.sessions.begin() as writer:
        row = await writer.scalar(select(SubscriptionRow))
        data = harness.store._open(row.target)
        row.target = harness.store._seal({k: data[k] for k in ("target", "kinds", "detail")})
        row.position = 341
    history.extend([message(101), message(341), message(342)])
    calls = []
    original = harness.client.event_history

    async def read(dialog, *, after, limit, latest=False):
        calls.append((after, limit))
        return await original(dialog, after=after, limit=limit, latest=latest)

    monkeypatch.setattr(harness.client, "event_history", read)
    db = pg_runtime.sessions.kw["bind"].sync_engine

    def fail_insert(conn, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO personal_ru_event_deliveries"):
            raise RuntimeError("interrupted registration")

    event.listen(db, "before_cursor_execute", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="interrupted registration"):
            await harness.events._recover()
    finally:
        event.remove(db, "before_cursor_execute", fail_insert)
    assert (await harness.store.active())[0].position == 341
    assert not await harness.rows()
    history.extend(message(i, outgoing=True) for i in range(343, 970))
    for _ in range(3):
        calls.clear()
        before = (await harness.store.active())[0].position
        await harness.events._recover()
        assert 1 <= len(calls) <= 3
        assert all(after >= 341 and limit <= 100 for after, limit in calls)
        assert (await harness.store.active())[0].position > before
    await harness.events._accept_update(message(341), utc_now())
    assert [row.message_id for row in await harness.rows()] == [342]
    async with pg_runtime.sessions() as reader:
        assert (await reader.scalar(select(SubscriptionRow))).gap_detected_at is not None


@pytest.mark.anyio
async def test_ru_periodic_scan_stays_forward_only_and_scope_is_immutable(pg_runtime, monkeypatch):
    harness = await _subscribed(pg_runtime, monkeypatch)
    harness.client.history.extend(message(i, outgoing=True) for i in range(102, 342))
    await harness.events._recover()
    calls = []
    original = harness.client.event_history

    async def read(dialog, *, after, limit, latest=False):
        calls.append((after, limit))
        return await original(dialog, after=after, limit=limit, latest=latest)

    monkeypatch.setattr(harness.client, "event_history", read)
    await harness.events._recover(overlap=False)
    assert calls == [(341, 100)]
    calls.clear()
    await harness.events._recover()
    assert len(calls) <= 3 and calls[0] == (100, 100)
    assert not await harness.rows()
    harness.allowed = False
    assert (await harness.subscribe())["error"] == "ru_event_scope_denied"
