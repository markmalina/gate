"""Exercise owner text dialogs without a real account or Telegram send."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.by_bridge import ByBridge, GroupBridge
from app.personal_telegram.by_contract import BY_INPUTS, DIRECTION, ByExecute, ByRead, BySend
from app.personal_telegram.by_telegram import TelegramBy
from app.personal_telegram.command_scope import CommandRuntimeError, RuCommandScope
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    PersonalRuntimeBase,
    RuntimeBindingRow,
    SqlCommandStore,
)
from app.personal_telegram.group_contract import (
    GROUP_DIRECTION,
    GROUP_INPUTS,
    GroupExecute,
    GroupRead,
    GroupResult,
    GroupSend,
)
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.owner_dialog_history import read_owner_history
from app.personal_telegram.rx_contract import RX_RESULT
from app.personal_telegram.rx_operations import DialogJournalScope, RxOperations, RxTokens
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl import functions, types

OWNER, BY = 101, 202
NOW = datetime.now(UTC)
GROUP = -303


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

    async def get_messages(self, peer, *, ids=None, min_id=0, limit=10, offset_id=0, search=None):
        assert peer.user_id == BY
        if ids is not None:
            if ids == 51 and self.lose_readback:
                raise TimeoutError
            return self.messages.get(ids)
        return page(self.messages, min_id, limit, offset_id, search)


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


class GroupTelegram:
    def __init__(self):
        self.chat = types.Chat(-GROUP, "Fixture", types.ChatPhotoEmpty(), 2, NOW, 1)
        self.participants = [
            types.ChatParticipantCreator(BY), types.ChatParticipant(OWNER, BY, NOW),
        ]
        self.messages = {
            60: self.message(60, BY, "BY group record"),
            59: types.Message(id=59, peer_id=types.PeerChat(404), date=NOW, message="Foreign"),
        }
        self.sends = []

    def message(self, key, sender, value, reply_to=None):
        reply = types.MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None
        return types.Message(
            id=key, peer_id=types.PeerChat(-GROUP), from_id=types.PeerUser(sender),
            date=NOW, message=value, out=sender == OWNER, reply_to=reply,
        )

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetFullChatRequest):
            assert request.chat_id == -GROUP
            return SimpleNamespace(chats=[self.chat], full_chat=types.ChatFull(
                -GROUP, "", types.ChatParticipants(-GROUP, self.participants, 1),
                types.PeerNotifySettings(),
            ))
        assert isinstance(request, functions.messages.SendMessageRequest)
        assert request.peer.chat_id == -GROUP
        self.sends.append(request)
        key = 60 + len(self.sends)
        reply = request.reply_to.reply_to_msg_id if request.reply_to else None
        self.messages[key] = self.message(key, OWNER, request.message, reply)
        return types.UpdateShortSentMessage(id=key, pts=1, pts_count=1, date=NOW)

    async def get_messages(self, peer, *, ids=None, min_id=0, limit=10, offset_id=0, search=None):
        assert peer.chat_id == -GROUP
        if ids is not None:
            return self.messages.get(ids)
        return page(self.messages, min_id, limit, offset_id, search)


def page(messages, min_id, limit, offset_id, search):
    return [
        messages[i] for i in sorted(messages, reverse=True)
        if i > min_id and (not offset_id or i < offset_id)
        and (not search or search.casefold() in messages[i].message.casefold())
    ][:limit]


@pytest.mark.anyio
async def test_group_post_read_reply_and_repeat_with_one_journal(journal):
    client = GroupTelegram()

    async def with_group(action):
        group = TelegramOwnerGroup(client, OWNER, GROUP, BY)
        await group.resolve()
        return await action(group)

    group_journal = RxOperations(
        journal.store, RxTokens(b"g" * 32, GROUP, "work"), b"group-signing", "work",
        DialogJournalScope("group_owner_text", f"chat:{GROUP}", "group_", {GROUP_DIRECTION: 2}),
    )
    bridge = GroupBridge(GROUP, group_journal, with_group)
    recent = await bridge.call(GroupRead(peer_id=GROUP))
    assert [(m["message_id"], m["sender_id"]) for m in recent["messages"]] == [(60, BY)]
    assert recent["messages"][0]["direction"] == "by_in_group"
    with pytest.raises(CommandRuntimeError, match="group_peer_mismatch"):
        await bridge.call(GroupSend(peer_id=-404, text="Other group"))
    with pytest.raises(CommandRuntimeError, match="group_message_not_found"):
        await bridge.call(GroupSend(peer_id=GROUP, text="Other message", reply_to=59))

    for text, reply_to in (("RU post", None), ("RU reply", 60)):
        proposal = GroupSend(peer_id=GROUP, text=text, reply_to=reply_to)
        preview = await bridge.call(proposal)
        assert preview["to"] == "private_group"
        op = GroupExecute(**proposal.model_dump(), approval=preview["approval"])
        receipt = await bridge.call(op)
        assert receipt["operation_id"] == preview["operation_id"]
        assert receipt["state"] == "succeeded" and receipt["reply_to"] == reply_to
        assert await bridge.call(op) == receipt
        assert await bridge.call(GroupResult(
            peer_id=GROUP, operation_id=receipt["operation_id"],
        )) == receipt
    assert [call.message for call in client.sends] == ["RU post", "RU reply"]
    assert client.sends[1].reply_to.reply_to_msg_id == 60


@pytest.mark.anyio
async def test_group_membership_permissions_and_migration_fail_closed():
    client = GroupTelegram()
    group = TelegramOwnerGroup(client, OWNER, GROUP, BY)
    client.chat.default_banned_rights = types.ChatBannedRights(None, send_plain=True)
    await group.resolve()
    with pytest.raises(CommandRuntimeError, match="group_write_forbidden"):
        await group.send(GroupSend(peer_id=GROUP, text="Denied"), 1)
    client.participants.append(types.ChatParticipant(404, BY, NOW))
    with pytest.raises(CommandRuntimeError, match="group_membership_changed"):
        await group.resolve()
    client.chat.left = True
    with pytest.raises(CommandRuntimeError, match="group_membership_unavailable"):
        await group.resolve()
    client.chat.migrated_to = types.InputChannel(404, 1)
    with pytest.raises(CommandRuntimeError, match="group_peer_migrated"):
        await group.resolve()
    with pytest.raises(CommandRuntimeError, match="group_peer_type_unsupported"):
        await TelegramOwnerGroup(client, OWNER, -1000000000404, BY).resolve()
    assert client.sends == []


def test_group_catalog_is_disabled_by_default_and_owner_scoped():
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("b" * 43),
    )
    assert not GROUP_INPUTS.keys() & {tool["name"] for tool in product.product_tools(settings)}
    enabled = settings.model_copy(update={"gate_personal_group_tools_enabled": True})
    group_tools = [tool for tool in product.product_tools(enabled) if tool["name"] in GROUP_INPUTS]
    assert len(group_tools) == 4
    assert all(
        tool["securitySchemes"] == [{"type": "oauth2", "scopes": [product.PRODUCT_OWNER_SCOPE]}]
        for tool in group_tools
    )


@pytest.mark.anyio
@pytest.mark.parametrize("group", [False, True])
async def test_dialog_history_pages_search_and_peer_bound_cursor(group):
    peer = GROUP if group else BY
    client = GroupTelegram() if group else Telegram()
    dialog = (
        TelegramOwnerGroup(client, OWNER, peer, BY) if group
        else TelegramBy(client, OWNER, peer, "ConfiguredBy")
    )
    await dialog.resolve()

    def message(i, sender, body):
        return types.Message(
            id=i, peer_id=types.PeerChat(-GROUP) if group else types.PeerUser(BY),
            date=NOW, message=body, from_id=types.PeerUser(sender), out=sender == OWNER,
        )

    client.messages = {
        11: message(11, BY, "oldest"), 12: message(12, OWNER, "control in scope"),
        13: message(13, BY, "control reply"), 14: message(14, OWNER, "most recent before"),
    }
    model = GroupRead if group else ByRead
    tokens = RxTokens(b"h" * 32, peer, "work")
    first = await read_owner_history(dialog, model(peer_id=peer, limit=2), tokens)
    assert first["snapshot_id"] == 14
    assert [m["message_id"] for m in first["messages"]] == [14, 13]
    client.messages[15] = message(15, BY, "new record")
    second = await read_owner_history(
        dialog, model(peer_id=peer, limit=2, cursor=first["next_cursor"]), tokens,
    )
    assert [m["message_id"] for m in second["messages"]] == [12, 11]
    assert second["snapshot_id"] == 14 and second["next_cursor"] is None

    matches = await read_owner_history(dialog, model(
        peer_id=peer, search="control", sender_id=BY, kind="text",
        start_at=NOW - timedelta(seconds=1), end_at=NOW + timedelta(seconds=1),
    ), tokens)
    assert [m["message_id"] for m in matches["messages"]] == [13]
    empty = await read_owner_history(dialog, model(peer_id=peer, search="absent"), tokens)
    assert empty["state"] == "empty" and empty["messages"] == []
    with pytest.raises(CommandRuntimeError, match="dialog_history_cursor_invalid_or_expired"):
        await read_owner_history(dialog, model(
            peer_id=peer, search="different", cursor=first["next_cursor"],
        ), tokens)
    with pytest.raises(CommandRuntimeError, match="dialog_history_cursor_invalid_or_expired"):
        await read_owner_history(dialog, model(peer_id=peer, cursor=first["next_cursor"]),
                                 RxTokens(b"h" * 32, 404, "work"))
    with pytest.raises(CommandRuntimeError, match="dialog_history_cursor_invalid_or_expired"):
        await read_owner_history(dialog, model(peer_id=peer, cursor="expired"), tokens)


@pytest.mark.anyio
async def test_filtered_group_history_distinguishes_partial_and_unavailable(journal):
    client = GroupTelegram()
    client.messages = {i: client.message(i, OWNER, str(i)) for i in range(1, 44)}
    client.messages[1] = client.message(1, BY, "older match")

    async def with_group(action):
        group = TelegramOwnerGroup(client, OWNER, GROUP, BY)
        await group.resolve()
        return await action(group)

    bridge = GroupBridge(GROUP, journal, with_group)
    query = GroupRead(peer_id=GROUP, sender_id=BY)
    first = await bridge.call(query)
    assert first["state"] == "partial" and first["messages"] == [] and first["next_cursor"]
    next_page = await bridge.call(query.model_copy(update={"cursor": first["next_cursor"]}))
    assert [m["message_id"] for m in next_page["messages"]] == [1]
    client.chat.left = True
    unavailable = await bridge.call(query)
    assert unavailable["state"] == "unavailable" and unavailable["messages"] == []
