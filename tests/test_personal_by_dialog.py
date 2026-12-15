"""Exercise owner text dialogs without a real account or Telegram send."""

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import owner_media_bridge
from app.personal_telegram.by_bridge import ByBridge, GroupBridge
from app.personal_telegram.by_contract import (
    BY_EXECUTE,
    BY_INPUTS,
    BY_RESULT,
    DIRECTION,
    ByExecute,
    ByRead,
    BySend,
)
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
    GROUP_EXECUTE,
    GROUP_INPUTS,
    GROUP_RESULT,
    GroupExecute,
    GroupRead,
    GroupResult,
    GroupSend,
)
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.owner_dialog_history import read_owner_history
from app.personal_telegram.owner_media_contract import (
    OWNER_MEDIA_CHUNK,
    OWNER_MEDIA_EXECUTE,
    OWNER_MEDIA_FIND,
    OWNER_MEDIA_INPUTS,
    OWNER_MEDIA_OPEN,
    OWNER_MEDIA_PREPARE,
    OWNER_MEDIA_RESULT,
    OwnerMediaExecute,
    OwnerMediaFind,
    OwnerMediaOpen,
    OwnerMediaSend,
)
from app.personal_telegram.rx_contract import RX_EXECUTE, RX_RESULT
from app.personal_telegram.rx_operations import (
    DialogJournalScope,
    RxOperations,
    RxTokens,
    canonical,
)
from app.personal_telegram.rx_telegram import MediaDeliveryUnknown, Upload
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
@pytest.mark.parametrize("execute, result, prefix, target, payload", [
    (RX_EXECUTE, RX_RESULT, "rx", {}, {
        "direction": "ru_to_rx", "payload": {"kind": "text", "text": "fixture"},
    }),
    (BY_EXECUTE, BY_RESULT, "by", {"peer_id": BY}, {"text": "fixture"}),
    (GROUP_EXECUTE, GROUP_RESULT, "group", {"peer_id": GROUP}, {"text": "fixture"}),
    (OWNER_MEDIA_EXECUTE, OWNER_MEDIA_RESULT, "media", {"peer_id": GROUP}, {
        "payload": {"kind": "document"},
        "files": [{
            "file_id": "file_fixture", "download_url": "https://files.oaiusercontent.com/fixture",
        }],
    }),
])
async def test_mcp_keeps_legacy_unknown_receipt(
    monkeypatch, execute, result, prefix, target, payload,
):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("b" * 43),
    )
    assert product.product_available(settings)
    assert not BY_INPUTS.keys() & {tool["name"] for tool in product.product_tools(settings)}
    enabled = settings.model_copy(update={
        "gate_personal_by_tools_enabled": True,
        "gate_personal_group_tools_enabled": True,
        "gate_personal_owner_media_tools_enabled": True,
    })
    assert BY_INPUTS.keys() <= {tool["name"] for tool in product.product_tools(enabled)}

    operation_id = prefix + "_" + "a" * 32
    error_prefix = "owner_media" if prefix == "media" else prefix
    receipt = {
        "state": "unknown", "operation_id": operation_id,
        "error": f"{error_prefix}_delivery_unknown", **target,
    }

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
            assert url.endswith(f"/gate-m/personal/{prefix}")
            if kwargs["json"]["tool"] == execute:
                raise product.httpx.ReadTimeout("synthetic response loss")
            assert kwargs["json"]["tool"] == result
            assert kwargs["json"]["arguments"] == {**target, "operation_id": operation_id}
            return product.httpx.Response(
                200, json=receipt, request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    lost = await product.dialog_product_call(
        enabled, 1, execute, {**target, **payload, "approval": "x" * 64}, "Bearer fixture",
    )
    assert lost["result"]["structuredContent"] == {
        "state": "unknown", "error": "ru_receipt_unconfirmed", "result_tool": result,
        "result_arguments": target,
    }
    envelope = await product.dialog_product_call(
        enabled, 1, result, {**target, "operation_id": operation_id}, "Bearer fixture",
    )
    assert envelope["result"]["structuredContent"] == receipt
    assert "Исход уточняется" in envelope["result"]["content"][0]["text"]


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


@pytest.mark.anyio
async def test_owner_media_sha_send_repeat_and_original_download(journal, monkeypatch):
    data = b"Owner-only attachment fixture\n"
    sha256 = hashlib.sha256(data).hexdigest()
    received = types.Document(
        92, 1, b"fixture", NOW, "text/plain", len(data), 1,
        [types.DocumentAttributeFilename("fixture.txt")],
    )

    class MediaClient(GroupTelegram):
        async def upload_file(self, original, *, file_name):
            assert original == data and file_name == "fixture.txt"
            return types.InputFile(1, 1, file_name, "")

        async def __call__(self, request):
            if not isinstance(request, functions.messages.SendMediaRequest):
                return await super().__call__(request)
            assert request.peer.chat_id == -GROUP
            self.sends.append(request)
            message = self.message(61, OWNER, request.message)
            message.media = types.MessageMediaDocument(document=received)
            self.messages[61] = message
            return types.UpdateShortSentMessage(id=61, pts=1, pts_count=1, date=NOW)

        def iter_download(self, location, **kwargs):
            assert location.id == 92 and kwargs["offset"] == 0

            class Content:
                async def __aiter__(self):
                    yield data

                async def close(self):
                    pass

            return Content()

    client = MediaClient()
    journal = RxOperations(
        journal.store, RxTokens(b"m" * 32, GROUP, "work"), b"media-signing", "work",
        DialogJournalScope(
            "owner_dialog_media", f"chat:{GROUP}", "media_", {"ru_to_group_media": 30},
        ),
    )

    async def with_dialog(action):
        dialog = TelegramOwnerGroup(client, OWNER, GROUP, BY)
        await dialog.resolve()
        return await action(dialog)

    async def read_work(_query, hosts):
        assert hosts == ("files.oaiusercontent.com",)
        return [Upload("fixture.txt", "text/plain", sha256, data)]

    monkeypatch.setattr(owner_media_bridge, "download_work_files", read_work)
    bridge = owner_media_bridge.OwnerMediaBridge(
        GROUP, journal, with_dialog, ("files.oaiusercontent.com",),
    )
    query = OwnerMediaSend(
        peer_id=GROUP, payload={"kind": "document", "text": "fixture caption"},
        files=[{"file_id": "file_fixture", "download_url": "https://files.oaiusercontent.com/f?s=1"}],
    )
    preview = await bridge.call(OWNER_MEDIA_PREPARE, query)
    assert preview["files"][0]["sha256"] == sha256
    execute = OwnerMediaExecute(**query.model_dump(), approval=preview["approval"])

    async def changed_work(_query, _hosts):
        other = b"different"
        return [Upload("fixture.txt", "text/plain", hashlib.sha256(other).hexdigest(), other)]

    monkeypatch.setattr(owner_media_bridge, "download_work_files", changed_work)
    with pytest.raises(CommandRuntimeError, match="owner_media_approval_changed"):
        await bridge.call(OWNER_MEDIA_EXECUTE, execute)
    assert not client.sends

    async def refreshed_work(_query, _hosts):
        return [Upload("work.bin", "application/octet-stream", sha256, data)]

    # Work may re-issue the signed URL, file ID and optional transport metadata.
    refreshed = OwnerMediaExecute(
        peer_id=GROUP, payload=query.payload, approval=preview["approval"],
        files=[{
            "file_id": "file_refreshed", "download_url": "https://files.oaiusercontent.com/f?s=2",
        }],
    )
    monkeypatch.setattr(owner_media_bridge, "download_work_files", refreshed_work)
    with pytest.raises(CommandRuntimeError, match="owner_media_approval_changed"):
        await bridge.call(OWNER_MEDIA_EXECUTE, refreshed.model_copy(
            update={"payload": query.payload.model_copy(update={"text": "changed caption"})},
        ))
    assert not client.sends
    receipt = await bridge.call(OWNER_MEDIA_EXECUTE, refreshed)
    assert receipt["state"] == "succeeded" and receipt["telegram_message_ids"] == [61]
    assert receipt["files"] == preview["files"]
    assert await bridge.call(OWNER_MEDIA_EXECUTE, execute) == receipt
    assert len(client.sends) == 1 and client.sends[0].message == "fixture caption"

    client.messages[62] = client.message(62, BY, "BY original")
    client.messages[62].media = types.MessageMediaDocument(document=received)
    link = await bridge.call(OWNER_MEDIA_FIND, OwnerMediaFind(peer_id=GROUP, message_id=62))
    args = OwnerMediaOpen(peer_id=GROUP, message_id=62, attachment_ref=link["attachment_ref"])
    result = await bridge.call(OWNER_MEDIA_OPEN, args)
    assert result["peer_id"] == GROUP and result["filename"] == "fixture.txt"
    block = await bridge.call(OWNER_MEDIA_CHUNK, args)
    assert hashlib.sha256(base64.b64decode(block["base64"])).hexdigest() == sha256

    reference = journal.tokens.decode(link["attachment_ref"])
    expired = journal.tokens.cipher.encrypt_at_time(
        canonical([journal.tokens.audience, reference]), int(NOW.timestamp()) - 3601,
    ).decode()
    with pytest.raises(CommandRuntimeError, match="invalid_or_expired"):
        await bridge.call(OWNER_MEDIA_OPEN, args.model_copy(update={"attachment_ref": expired}))
    with pytest.raises(CommandRuntimeError, match="owner_media_peer_mismatch"):
        await bridge.call(OWNER_MEDIA_OPEN, args.model_copy(update={"peer_id": BY}))
    aged_card = args.model_copy(update={"attachment_ref": expired})
    assert await bridge.call(OWNER_MEDIA_CHUNK, aged_card) == block
    for wrong_tokens in (
        RxTokens(b"m" * 32, BY, "work"),
        RxTokens(b"m" * 32, GROUP, "other-client"),
        RxTokens(b"n" * 32, GROUP, "work"),
    ):
        wrong_card = args.model_copy(update={"attachment_ref": wrong_tokens.encode(reference)})
        with pytest.raises(CommandRuntimeError, match="invalid_or_expired"):
            await bridge.call(OWNER_MEDIA_CHUNK, wrong_card)
    with pytest.raises(CommandRuntimeError, match="rx_attachment_invalid"):
        await bridge.call(OWNER_MEDIA_CHUNK, aged_card.model_copy(update={"message_id": 61}))
    no_media_id = journal.tokens.encode({k: v for k, v in reference.items() if k != "media_id"})
    unpinned_card = args.model_copy(update={"attachment_ref": no_media_id})
    with pytest.raises(CommandRuntimeError, match="rx_attachment_invalid"):
        await bridge.call(OWNER_MEDIA_CHUNK, unpinned_card)
    received.id = 93
    with pytest.raises(CommandRuntimeError, match="rx_attachment_unavailable"):
        await bridge.call(OWNER_MEDIA_CHUNK, aged_card)
    received.id = 92
    client.messages[62].noforwards = True
    with pytest.raises(CommandRuntimeError, match="rx_attachment_protected"):
        await bridge.call(OWNER_MEDIA_OPEN, args)
    with pytest.raises(CommandRuntimeError, match="rx_attachment_protected"):
        await bridge.call(OWNER_MEDIA_CHUNK, aged_card)
    client.messages[62].noforwards = False
    received.id = 93
    with pytest.raises(CommandRuntimeError, match="rx_attachment_unavailable"):
        await bridge.call(OWNER_MEDIA_OPEN, args)


@pytest.mark.anyio
async def test_owner_media_keeps_partial_album_receipt_and_stops_replay(journal, monkeypatch):
    data = b"fixture"
    item = Upload("fixture.jpg", "image/jpeg", hashlib.sha256(data).hexdigest(), data)
    client = GroupTelegram()
    journal = RxOperations(
        journal.store, RxTokens(b"m" * 32, GROUP, "work"), b"media-signing", "work",
        DialogJournalScope(
            "owner_dialog_media", f"chat:{GROUP}", "media_", {"ru_to_group_media": 30},
        ),
    )

    async def with_dialog(action):
        dialog = TelegramOwnerGroup(client, OWNER, GROUP, BY)
        await dialog.resolve()
        return await action(dialog)

    async def read_work(_query, _hosts):
        return [item, item]

    sends = []

    async def lose_one(*args):
        sends.append(args)
        raise MediaDeliveryUnknown([117])

    monkeypatch.setattr(owner_media_bridge, "download_work_files", read_work)
    monkeypatch.setattr(owner_media_bridge.OwnerMediaTransport, "send", lose_one)
    bridge = owner_media_bridge.OwnerMediaBridge(GROUP, journal, with_dialog, ())
    file = {"file_id": "file_fixture", "download_url": "https://files.oaiusercontent.com/f?s=1"}
    query = OwnerMediaSend(
        peer_id=GROUP, payload={"kind": "album", "items": [{"kind": "photo"}, {"kind": "photo"}]},
        files=[file, {**file, "file_id": "file_second"}],
    )
    preview = await bridge.call(OWNER_MEDIA_PREPARE, query)
    execute = OwnerMediaExecute(**query.model_dump(), approval=preview["approval"])
    receipt = await bridge.call(OWNER_MEDIA_EXECUTE, execute)
    assert receipt["state"] == "unknown" and receipt["telegram_acknowledged_ids"] == [117]
    assert await bridge.call(OWNER_MEDIA_EXECUTE, execute) == receipt
    assert len(sends) == 1


def test_owner_media_catalog_and_viewer_bind_the_dialog_and_file():
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("b" * 43),
    )
    assert not OWNER_MEDIA_INPUTS.keys() & {t["name"] for t in product.product_tools(settings)}
    enabled = settings.model_copy(update={"gate_personal_owner_media_tools_enabled": True})
    tools = {t["name"]: t for t in product.product_tools(enabled)}
    assert OWNER_MEDIA_INPUTS.keys() <= tools.keys()
    assert tools[OWNER_MEDIA_PREPARE]["_meta"]["openai/fileParams"] == ["files"]
    assert tools[OWNER_MEDIA_OPEN]["_meta"]["ui"]["resourceUri"] == product.OWNER_MEDIA_UI_URI
    assert tools[OWNER_MEDIA_CHUNK]["_meta"]["ui"]["visibility"] == ["app"]
    html = product.saved_media_html(owner=True)
    assert OWNER_MEDIA_CHUNK in html
    assert "peer_id: file.peer_id" in html
    assert "structuredContent.peer_id !== file.peer_id" in html


@pytest.mark.anyio
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("tail", [0, 9, 10, 50, 240])
async def test_reply_coverage_across_outgoing_pages(journal, group, tail):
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
    query = (GroupRead if group else ByRead)(peer_id=peer, after_id=100)
    client.messages = {
        i: types.Message(
            id=i, peer_id=types.PeerChat(-GROUP) if group else types.PeerUser(BY),
            date=NOW, message="test", out=i != 101,
            from_id=types.PeerUser(BY if i == 101 else OWNER),
        ) for i in range(100, 102 + tail)
    }
    page_result = await bridge.call(query)
    while page_result["state"] == "partial":
        cursor = page_result["next_cursor"]
        assert cursor
        page_result = await bridge.call(query.model_copy(update={"cursor": cursor}))
    assert [row["message_id"] for row in page_result["messages"]] == [101]
    del client.messages[101]
    page_result = await bridge.call(query)
    while page_result["state"] == "partial":
        cursor = page_result["next_cursor"]
        page_result = await bridge.call(query.model_copy(update={"cursor": cursor}))
    assert page_result["state"] == "awaiting_reply"
    assert page_result["next_cursor"] is None


@pytest.mark.anyio
async def test_reply_snapshot_concurrent_arrival_multiple_answers_and_cursor_scope(journal):
    client = Telegram()
    dialog = TelegramBy(client, OWNER, BY, "ConfiguredBy")
    await dialog.resolve()
    for i in range(51, 170):
        client.messages[i] = types.Message(
            id=i, peer_id=types.PeerUser(BY), date=NOW, message="sent", out=True,
        )
    query = ByRead(peer_id=BY, after_id=50, limit=1)
    first = await dialog.read(query, journal.tokens)
    continuation = ByRead(peer_id=BY, after_id=50, cursor=first["next_cursor"])
    with pytest.raises(CommandRuntimeError, match="reply_cursor_invalid"):
        await dialog.read(continuation.model_copy(update={"after_id": 51}), journal.tokens)
    for i in (170, 171):
        client.messages[i] = types.Message(id=i, peer_id=types.PeerUser(BY), date=NOW, message="ok")
    raced = await dialog.read(continuation, journal.tokens)
    assert raced["state"] == "partial" and raced["restart_after_id"] == 50
    latest = await dialog.read(query, journal.tokens)
    assert latest["messages"][0]["message_id"] == 171
    older = await dialog.read(query.model_copy(update={"cursor": latest["next_cursor"]}),
                              journal.tokens)
    assert older["messages"][0]["message_id"] == 170


@pytest.mark.anyio
async def test_maximum_utf8_search_cursor_round_trips(journal):
    from datetime import timedelta

    client = Telegram()
    dialog = TelegramBy(client, OWNER, BY, "ConfiguredBy")
    await dialog.resolve()
    term = "🟠" * 200
    for i in [51, 52]:
        client.messages[i] = types.Message(id=i, peer_id=types.PeerUser(BY), date=NOW, message=term)
    query = ByRead(
        peer_id=BY, search=term, sender_id=BY, limit=1, kind="text",
        start_at=NOW - timedelta(days=1), end_at=NOW + timedelta(days=1),
    )
    first = await read_owner_history(dialog, query, journal.tokens)
    continuation = ByRead(**{**query.model_dump(), "cursor": first["next_cursor"]})
    second = await read_owner_history(dialog, continuation, journal.tokens)
    assert second["messages"][0]["message_id"] == 51
