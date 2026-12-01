"""T12 and T13 with synthetic MTProto objects, PostgreSQL and a fake Work endpoint."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import timedelta
from hashlib import sha256

import pytest
from app.personal_telegram import ru_event_webhook, ru_events
from app.personal_telegram.cloud_worker import RuCloudWorker, TelethonRuntimeClient
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.dialog_catalog import CONTROL_GROUP_TITLE, CatalogEntry, make_dialog_card
from app.personal_telegram.ru_event_store import EVENT_NAME, DeliveryRow, EventStore
from app.personal_telegram.ru_event_webhook import callback_address, signed_headers
from app.personal_telegram.ru_events import RuEvents
from app.personal_telegram.ru_history import ChannelGrant, ResolvedHistory
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.saved_messages_read import SavedSearch
from cryptography.fernet import Fernet
from sqlalchemy import select
from telethon import utils
from telethon.tl import types

from test_personal_command_runtime_postgres import pg_runtime as pg_runtime

OWNER, BY, GROUP, CHANNEL = 101, 202, 303, 404
PEER_GROUP, PEER_CHANNEL = types.PeerChat(GROUP), types.PeerChannel(CHANNEL)
NAMESPACE = "synthetic-work"
AUTH = "Bearer synthetic-only"
SECRET = "whsec_" + base64.b64encode(b"test signing secret" * 2).decode()
URL = "https://work.example/mcp/events"
TEXT = "Synthetic RU event"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def message(mid, peer=PEER_GROUP, *, outgoing=False, text=TEXT, date=None, edited=None):
    sender = (
        None if isinstance(peer, types.PeerChannel) else types.PeerUser(OWNER if outgoing else BY)
    )
    return types.Message(
        id=mid,
        peer_id=peer,
        date=date or utc_now(),
        message=text,
        from_id=sender,
        post=isinstance(peer, types.PeerChannel),
        out=outgoing,
        edit_date=edited,
    )


class FakeTelegram(TelethonRuntimeClient):
    def __init__(self, history):
        self.history = history
        self.connected = False
        self.connections = 0
        self.sends = 0
        self.handler = None
        self.restored_positions = []
        self.read_started = asyncio.Event()
        self.finish_read = asyncio.Event()
        self.finish_read.set()

    def bind_update_state(self, positions, channels, save):
        self.restored_positions = positions
        self.channels = channels
        self.save_position = save

    def listen(self, handler):
        self.handler = handler

    async def connect(self):
        self.connections += 1
        self.connected = True

    async def is_user_authorized(self):
        return True

    async def owner_id(self):
        return OWNER

    def is_connected(self):
        return self.connected

    async def disconnect(self):
        self.connected = False

    async def resolve_event_target(self, target, *, owner_id, by_id, bot_id, grant, group_peer_id):
        peer_id, peer_type = utils.resolve_id(target.peer_id)
        peer = (
            types.InputPeerChat(peer_id)
            if peer_type is types.PeerChat
            else types.InputPeerChannel(peer_id, 123)
        )
        return ResolvedHistory(
            target,
            peer,
            owner_id,
            by_id,
            bot_id,
            share_text=peer_type is types.PeerChat,
            channel_grant=grant,
        )

    async def event_history(self, dialog, *, after, limit, latest=False):
        valid = [
            row
            for row in self.history
            if utils.get_peer_id(row.peer_id) == dialog.target.peer_id and row.id > after
        ]
        return sorted(valid, key=lambda row: row.id, reverse=latest)[:limit]

    async def read_saved(self, query, *, owner_id):
        self.read_started.set()
        await self.finish_read.wait()
        return owner_id, query.query

    async def send_saved_message(self, *args, **kwargs):
        self.sends += 1
        raise AssertionError("incoming events must never send to Telegram")


class Harness:
    def __init__(self, runtime, history, key=None, channel_grant=None):
        self.runtime = runtime
        self.key = key or Fernet.generate_key()
        self.client = FakeTelegram(history)
        self.store = EventStore(runtime.store, self.key)
        self.worker = RuCloudWorker(
            store=runtime.store,
            cipher=runtime.cipher,
            session_generation=1,
            expected_provider_user_id=OWNER,
            client_factory=lambda session: self.client,
            enabled=True,
            lease_ttl=timedelta(seconds=10),
            heartbeat_seconds=1,
            startup_timeout=4,
        )
        self.worker.shared_mode = True
        self.stop = asyncio.Event()
        self.tokens = RxTokens(b"\x19" * 32, OWNER, NAMESPACE)
        self.allowed = True

        async def grant(bearer):
            return bearer == AUTH and self.allowed

        self.events = RuEvents(
            worker=self.worker,
            store=self.store,
            tokens=lambda _: self.tokens,
            namespace=NAMESPACE,
            by_id=BY,
            bot_id=None,
            group_peer_id=-GROUP,
            channel_grant=channel_grant,
            grant_is_active=grant,
        )

    async def start(self):
        self.task = asyncio.create_task(
            self.worker.run_shared(self.stop, self.events.configure, self.events.follow)
        )
        async with asyncio.timeout(4):
            while self.worker._shared is None:
                if self.task.done():
                    await self.task
                await asyncio.sleep(0.01)

    async def close(self):
        self.stop.set()
        await asyncio.wait_for(self.task, 4)

    def params(self, *, peer=PEER_GROUP, kinds=None):
        channel = isinstance(peer, types.PeerChannel)
        entry = CatalogEntry(
            kind="channel" if channel else "group",
            folder="main",
            label=None if channel else CONTROL_GROUP_TITLE,
        )
        card = make_dialog_card(
            utils.get_peer_id(peer),
            entry,
            self.tokens,
            int(utc_now().timestamp()),
            access_hash=123 if channel else None,
        )
        return {
            "name": EVENT_NAME,
            "arguments": {
                "peer_ref": card.peer_ref,
                "kinds": kinds or ["text"],
                "detail": "text",
            },
            "delivery": {"mode": "webhook", "url": URL, "secret": SECRET},
        }

    async def subscribe(self, params=None):
        return await self.events.handle(
            "events/subscribe",
            params or self.params(),
            NAMESPACE,
            AUTH,
        )

    async def unsubscribe(self, params):
        return await self.events.handle(
            "events/unsubscribe",
            {**params, "delivery": {"mode": "webhook", "url": URL}},
            NAMESPACE,
            AUTH,
        )

    async def rows(self):
        async with self.runtime.sessions() as session:
            query = select(DeliveryRow).order_by(DeliveryRow.message_id)
            return (await session.scalars(query)).all()


async def eventually(check):
    async with asyncio.timeout(4):
        while not await check():
            await asyncio.sleep(0.02)


@pytest.mark.anyio
async def test_t12_position_recovery_shared_history_competing_lease(
    pg_runtime,
    monkeypatch,
):
    async def verify(*args):
        return None

    received = []

    async def callback(*args):
        received.append(json.loads(args[3]))
        return 202, b"", None

    monkeypatch.setattr(ru_events, "verify_callback", verify)
    monkeypatch.setattr(ru_events, "post_callback", callback)
    old = utc_now() - timedelta(minutes=10)
    history = [message(1, date=old), message(2, PEER_CHANNEL, date=old)]
    grant = ChannelGrant(
        channel_id=CHANNEL,
        expires_at=utc_now() + timedelta(hours=1),
        post_hashes={6: sha256(TEXT.encode()).hexdigest()},
    )
    first = Harness(pg_runtime, history, channel_grant=grant)
    await first.start()
    try:
        assert (await first.subscribe())["result"]["id"].startswith("sub_")
        assert (await first.subscribe(first.params(peer=PEER_CHANNEL)))["result"]["id"].startswith(
            "sub_"
        )
        with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
            await pg_runtime.store.acquire_owner(now=utc_now(), ttl=timedelta(seconds=10))
        first.client.finish_read.clear()
        read = asyncio.create_task(first.worker.read_once(SavedSearch(query="same client")))
        await first.client.read_started.wait()
        incoming = message(3)
        history.append(incoming)
        for row in (
            incoming,
            incoming,
            message(1, date=old),
            message(4, outgoing=True),
            message(50, types.PeerChat(999)),
        ):
            await first.client.handler(row)
        first.client.finish_read.set()
        assert await read == (OWNER, "same client")
        assert first.client.connections == 1
        await eventually(lambda: count_is(first, 1))
        edited = message(3, text="edited", edited=utc_now())
        history[-1] = edited
        state = types.updates.State(100, 0, utc_now(), 1, 0)
        await first.client.save_position(0, state)
        await first.client.save_position(CHANNEL, state)
    finally:
        await first.close()

    history.extend([message(5), message(6, PEER_CHANNEL)])
    second = Harness(pg_runtime, history, first.key, channel_grant=grant)
    await second.start()
    try:
        await eventually(lambda: delivered_is(second, 3))
        assert [item.message_id for item in await second.rows()] == [3, 5, 6]
        assert {entity for entity, _ in second.client.restored_positions} == {0, CHANNEL}
        assert second.client.connections == 1
        assert first.client.sends == second.client.sends == 0
        assert {payload["data"]["text"] for payload in received} == {TEXT}
    finally:
        await second.close()


async def count_is(harness, count):
    return len(await harness.rows()) == count


async def delivered_is(harness, count):
    return sum(row.state == "delivered" for row in await harness.rows()) == count


@pytest.mark.anyio
async def test_t13_signed_retry_restart_unsubscribe_and_revoke(pg_runtime, monkeypatch):
    verifications = []
    delivered = []
    status = 503

    async def verify(url, sub, key):
        verifications.append((url, sub, key))

    async def callback(url, sub, event_id, body, keys):
        assert url == URL
        headers = signed_headers(sub, event_id, body, keys)
        assert headers["webhook-id"] == json.loads(body)["eventId"]
        assert headers["X-MCP-Subscription-Id"] == sub
        assert headers["webhook-signature"].startswith("v1,")
        delivered.append((event_id, body))
        return status, b"", None

    monkeypatch.setattr(ru_events, "verify_callback", verify)
    monkeypatch.setattr(ru_events, "post_callback", callback)
    monkeypatch.setattr("app.personal_telegram.ru_event_store.RETRY_DELAYS", (0, 0, 0))
    first = Harness(pg_runtime, [])
    await first.start()
    try:
        params = first.params()
        sub = await first.subscribe(params)
        refreshed = await first.subscribe(params)
        assert sub["result"]["id"] == refreshed["result"]["id"]
        assert len(verifications) == 1
        # Pause the first failure after it is durable, simulating a restart before retry.
        monkeypatch.setattr("app.personal_telegram.ru_event_store.RETRY_DELAYS", (3600,))
        await first.client.handler(message(10))
        await eventually(lambda: attempted_once(first))
    finally:
        await first.close()

    status = 200
    async with pg_runtime.sessions.begin() as session:
        row = await session.get(DeliveryRow, (sub["result"]["id"], 10))
        row.next_attempt_at = utc_now()
    restarted = Harness(pg_runtime, [], first.key)
    await restarted.start()
    try:
        await eventually(lambda: delivered_is(restarted, 1))
        assert len(delivered) == 2
        assert delivered[0] == delivered[1]
        assert await restarted.unsubscribe(params) == {"result": {}}
        assert await restarted.unsubscribe(params) == {"result": {}}
        await restarted.client.handler(message(11))
        assert (await restarted.subscribe(params))["result"]["id"] == sub["result"]["id"]
        restarted.allowed = False
        await restarted.client.handler(message(12))
        await eventually(lambda: revoked(restarted))
        assert [row.message_id for row in await restarted.rows()] == [10, 12]
        assert len(delivered) == 2
        assert restarted.client.sends == 0
    finally:
        await restarted.close()


async def attempted_once(harness):
    rows = await harness.rows()
    return bool(rows and rows[0].attempts == 1 and rows[0].state == "pending")


async def revoked(harness):
    return any(row.state == "revoked" for row in await harness.rows())


@pytest.mark.anyio
async def test_webhook_dns_check_blocks_nonpublic_addresses(monkeypatch):
    loop = asyncio.get_running_loop()

    async def mixed(*args, **kwargs):
        return [
            (None, None, None, None, ("8.8.8.8", 443)),
            (None, None, None, None, ("127.0.0.1", 443)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", mixed)
    with pytest.raises(ru_event_webhook.CallbackError, match="non_public_address"):
        await ru_event_webhook.post_callback(URL, "sub", "evt", b"{}", (b"a" * 32,))
    with pytest.raises(ru_event_webhook.CallbackError, match="invalid_url"):
        callback_address("https://work.example@127.0.0.1/callback")


@pytest.mark.anyio
async def test_mcp_event_capability_is_opt_in_and_dispatches_on_main_endpoint(monkeypatch):
    from app.api import mcp_routes
    from app.api.personal_product_mcp import MCP_RESOURCE
    from app.core.config import Settings

    config = Settings.model_validate(
        {
            "GATE_ENV": "production",
            "GATE_MCP_ENABLED": True,
            "MCP_AUTH_MODE": "oauth",
            "MCP_AUTHORIZATION_SERVER": "https://issuer.example/",
            "MCP_PUBLIC_RESOURCE_URL": MCP_RESOURCE,
            "MCP_OAUTH_JWKS_URL": "https://issuer.example/jwks.json",
            "GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN": "b" * 43,
        }
    )

    async def answer(settings, request_id, method, params, authorization):
        assert request_id == 8 and method == "events/list" and params is None
        assert settings.gate_personal_ru_events_enabled and authorization == AUTH
        return {"result": {"events": [ru_events.event_definition()]}}

    monkeypatch.setattr(mcp_routes, "event_mcp_call", answer)
    payload = {"jsonrpc": "2.0", "id": 8, "method": "initialize"}
    default = await mcp_routes.mcp_endpoint(payload, settings=config, authorization=AUTH)
    assert "events" not in default["result"]["capabilities"]
    payload["method"] = "events/list"
    response = await mcp_routes.mcp_endpoint(payload, settings=config, authorization=AUTH)
    assert response["error"]["code"] == -32601
    enabled = config.model_copy(update={"gate_personal_ru_events_enabled": True})
    response = await mcp_routes.mcp_endpoint(payload, settings=enabled, authorization=AUTH)
    assert response["result"]["events"][0]["name"] == EVENT_NAME
    payload["method"] = "initialize"
    response = await mcp_routes.mcp_endpoint(payload, settings=enabled, authorization=AUTH)
    assert response["result"]["capabilities"]["events"] == {}


@pytest.mark.anyio
@pytest.mark.parametrize("status,expected", [(410, "gone"), (413, "too_large")])
async def test_t13_terminal_webhook_status_is_never_retried(
    pg_runtime, monkeypatch, status, expected
):
    attempts = 0

    async def verify(*args):
        return None

    async def callback(*args):
        nonlocal attempts
        attempts += 1
        return status, b"", None

    monkeypatch.setattr(ru_events, "verify_callback", verify)
    monkeypatch.setattr(ru_events, "post_callback", callback)
    harness = Harness(pg_runtime, [])
    await harness.start()
    try:
        assert "result" in await harness.subscribe()
        await harness.client.handler(message(9))

        async def terminal():
            return any(row.state == expected for row in await harness.rows())

        await eventually(terminal)
        assert (
            await harness.store.deliver_one(
                authorized=harness.events.authorized,
                post=callback,
            )
            is False
        )
        assert attempts == 1
    finally:
        await harness.close()
