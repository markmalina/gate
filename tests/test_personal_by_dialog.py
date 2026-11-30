"""Exercise the owner BY route without a real account or Telegram send."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.by_bridge import ByBridge
from app.personal_telegram.by_contract import BY_INPUTS, DIRECTION, ByExecute, ByRead, BySend
from app.personal_telegram.by_telegram import TelegramBy
from app.personal_telegram.command_scope import CommandRuntimeError, RuCommandScope
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    PersonalRuntimeBase,
    RuntimeBindingRow,
    SqlCommandStore,
)
from app.personal_telegram.rx_contract import RX_RESULT
from app.personal_telegram.rx_operations import DialogJournalScope, RxOperations, RxTokens
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl import functions, types

OWNER, BY = 101, 202
NOW = datetime.now(UTC)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Telegram:
    def __init__(self, *, lose_readback=False):
        self.lose_readback = lose_readback
        self.sends = []
        self.messages = {
            50: types.Message(
                id=50, peer_id=types.PeerUser(BY), from_id=types.PeerUser(BY),
                date=NOW, message="Control from BY",
            ),
            49: types.Message(id=49, peer_id=types.PeerUser(303), date=NOW, message="Foreign"),
        }

    async def __call__(self, request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            assert request.username == "ConfiguredBy"
            return SimpleNamespace(
                users=[types.User(id=BY, access_hash=123)], peer=types.PeerUser(BY),
            )
        assert isinstance(request, functions.messages.SendMessageRequest)
        assert request.peer.user_id == BY
        self.sends.append(request)
        self.messages[51] = types.Message(
            id=51, peer_id=types.PeerUser(BY), from_id=types.PeerUser(OWNER), date=NOW,
            message=request.message, out=True,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=request.reply_to.reply_to_msg_id),
        )
        return types.UpdateShortSentMessage(id=51, pts=1, pts_count=1, date=NOW)

    async def get_messages(self, peer, *, ids=None, min_id=0, limit=10):
        assert peer.user_id == BY
        if ids is not None:
            if ids == 51 and self.lose_readback:
                raise TimeoutError
            return self.messages.get(ids)
        return [msg for msg in self.messages.values() if msg.id > min_id][:limit]


@pytest.fixture
async def journal():
    binding = uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(PersonalRuntimeBase.metadata.create_all)
        db = async_sessionmaker(engine, expire_on_commit=False)
        scope = RuCommandScope("mark-personal", TELEGRAM_MARK_RU_ACCOUNT_ID, binding, "test")
        async with db.begin() as session:
            session.add(RuntimeBindingRow(
                id=binding, workspace=scope.workspace, account_id=str(scope.account_id),
                owner_subject=scope.owner_subject, session_generation=1, ciphertext=b"opaque",
                revision=1, key_version="v1", custody_state="prepared",
            ))
        store = SqlCommandStore(
            db, scope=scope, payload_cipher=CommandPayloadCipher(Fernet.generate_key()),
        )
        yield RxOperations(
            store, RxTokens(b"k" * 32, BY, "work"), b"signing", "work",
            DialogJournalScope("by_owner_text", f"user:{BY}", "by_", {DIRECTION: 1}),
        )
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("lose_readback", [False, True])
async def test_by_exact_peer_reply_and_durable_replay(journal, lose_readback):
    client = Telegram(lose_readback=lose_readback)

    async def with_telegram(action):
        dialog = TelegramBy(client, OWNER, BY, "ConfiguredBy")
        await dialog.resolve()
        return await action(dialog)

    bridge = ByBridge(BY, journal, with_telegram)
    proposal = BySend(peer_id=BY, text="RU control", reply_to=50)
    with pytest.raises(CommandRuntimeError, match="by_peer_mismatch"):
        await bridge.call(proposal.model_copy(update={"peer_id": 303}))
    with pytest.raises(CommandRuntimeError, match="by_message_not_found"):
        await bridge.call(proposal.model_copy(update={"reply_to": 49}))
    with pytest.raises(CommandRuntimeError, match="by_peer_mismatch"):
        await TelegramBy(client, OWNER, 303, "ConfiguredBy").resolve()

    preview = await bridge.call(proposal)
    execute = ByExecute(**proposal.model_dump(), approval=preview["approval"])
    with pytest.raises(CommandRuntimeError, match="by_approval_payload_changed"):
        await bridge.call(execute.model_copy(update={"text": "Changed"}))
    receipt = await bridge.call(execute)
    assert receipt["operation_id"] == preview["operation_id"]
    assert receipt["peer_id"] == BY and receipt["direction"] == DIRECTION
    assert await bridge.call(execute) == receipt
    assert len(client.sends) == 1
    if lose_readback:
        assert receipt["state"] == "unknown" and receipt["error"] == "by_delivery_unknown"
        next_preview = await bridge.call(proposal)
        with pytest.raises(CommandRuntimeError, match="rx_delivery_reconciliation_required"):
            await bridge.call(execute.model_copy(update={"approval": next_preview["approval"]}))
        assert len(client.sends) == 1
    else:
        assert receipt["state"] == "succeeded" and receipt["telegram_message_ids"] == [51]
        assert receipt["telegram_sent_at"] == NOW.isoformat() and receipt["reply_to"] == 50
        client.messages[52] = types.Message(
            id=52, peer_id=types.PeerUser(BY), date=NOW, message="BY reply",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=51),
        )
        answer = await bridge.call(ByRead(peer_id=BY, after_id=51))
        assert answer["messages"][0]["reply_to"] == 51
        assert answer["messages"][0]["sender_id"] == BY
        assert answer["messages"][0]["direction"] == "by_to_ru"


@pytest.mark.anyio
async def test_mcp_keeps_unknown_receipt_and_disables_by_by_default(monkeypatch):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("b" * 43),
    )
    assert product.product_available(settings)
    assert not BY_INPUTS.keys() & {tool["name"] for tool in product.product_tools(settings)}
    enabled = settings.model_copy(update={"gate_personal_by_tools_enabled": True})
    assert BY_INPUTS.keys() <= {tool["name"] for tool in product.product_tools(enabled)}

    operation_id = "rx_" + "a" * 32
    receipt = {"state": "unknown", "operation_id": operation_id, "error": "rx_delivery_unknown"}

    async def authorize(**kwargs):
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace(access_scope=SimpleNamespace(
            workspace_id="mark-personal", account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID],
        ))

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def post(self, url, **kwargs):
            assert url.endswith("/gate-m/personal/rx")
            return product.httpx.Response(
                200, json=receipt, request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    envelope = await product.dialog_product_call(
        settings, 1, RX_RESULT, {"operation_id": operation_id}, "Bearer fixture",
    )
    assert envelope["result"]["structuredContent"] == receipt
