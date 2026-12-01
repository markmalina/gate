"""Provider-free exact dialog catalog and owner-scope checks."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    CONTROL_GROUP_TITLE,
    DIALOGS_TOOL,
    DialogQuery,
    read_dialog_catalog,
)
from app.personal_telegram.rx_operations import RxTokens
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from telethon.tl import functions, types

OWNER, BY, BOT = 101, 102, 103
NOW = datetime(2026, 11, 1, tzinfo=UTC)


def row(peer, top, **kwargs):
    return types.Dialog(peer, top, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings(), **kwargs)


def group(group_id, title=CONTROL_GROUP_TITLE):
    return types.Chat(group_id, title, types.ChatPhotoEmpty(), 2, NOW, 1)


def channel(channel_id, *, megagroup=False):
    return types.Channel(
        channel_id, "Synthetic name", types.ChatPhotoEmpty(), NOW,
        megagroup=megagroup, broadcast=not megagroup, access_hash=987654321,
    )


def msg(dialog):
    return types.Message(
        dialog.top_message, dialog.peer, date=NOW, message="private preview",
    )


class Telegram:
    def __init__(self, *pages, valid_group=True):
        self.pages = iter(pages)
        self.requests = []
        self.valid_group = valid_group

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.messages.GetFullChatRequest):
            participants = [
                types.ChatParticipantCreator(BY),
                types.ChatParticipant(OWNER if self.valid_group else 999, BY, NOW),
            ]
            return SimpleNamespace(
                chats=[group(request.chat_id)],
                full_chat=types.ChatFull(
                    request.chat_id, "private",
                    types.ChatParticipants(request.chat_id, participants, 1),
                    types.PeerNotifySettings(),
                ),
            )
        assert isinstance(request, functions.messages.GetDialogsRequest)
        return next(self.pages)


def tokens(audience="owner"):
    return RxTokens(b"q" * 32, OWNER, audience)


async def read(telegram, **args):
    return await read_dialog_catalog(
        telegram, DialogQuery(**args), tokens(), owner_id=OWNER, by_id=BY, bot_id=BOT,
        group_peer_id=-201,
    )


@pytest.mark.anyio
async def test_types_archive_and_redaction():
    dialogs = [
        row(types.PeerUser(OWNER), 1), row(types.PeerUser(BY), 2),
        row(types.PeerUser(BOT), 3), row(types.PeerChat(201), 4),
        row(types.PeerChannel(201), 4),
    ]
    users = [
        types.User(OWNER, is_self=True),
        types.User(BY, first_name="private name"),
        types.User(BOT, bot=True),
    ]
    archive = [row(types.PeerChannel(202), 4)]
    telegram = Telegram(
        types.messages.Dialogs(dialogs, list(map(msg, dialogs)), [group(201), channel(201)], users),
        types.messages.Dialogs(
            archive, list(map(msg, archive)), [channel(202, megagroup=True)], [],
        ),
    )
    first = await read(telegram)
    assert [item.kind for item in first.items] == ["saved", "person", "bot", "group", "channel"]
    assert first.items[3].label == CONTROL_GROUP_TITLE
    assert first.items[4].label is None
    assert first.catalog_rpc_count == 2
    assert first.items[3].peer_ref != first.items[4].peer_ref
    assert "private" not in first.model_dump_json()
    second = await read(telegram, cursor=first.next_cursor)
    assert [(item.kind, item.folder) for item in second.items] == [("supergroup", "archive")]
    assert second.as_of == first.as_of
    assert second.coverage == "complete"
    assert [request.folder_id for request in telegram.requests[::2]] == [0, 1]


@pytest.mark.anyio
async def test_voice_search_selection_and_cursor_binding():
    dialogs = [row(types.PeerChat(201), 1), row(types.PeerChat(202), 2)]
    telegram = Telegram(types.messages.Dialogs(
        dialogs, list(map(msg, dialogs)), [group(201), group(202)], [],
    ))
    first = await read(telegram, query="gate 924-ru И by", kind="group", page_size=1)
    assert first.items[0].label == CONTROL_GROUP_TITLE
    assert first.next_cursor
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid_or_expired"):
        await read(telegram, cursor=first.next_cursor, folder="archive")
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid_or_expired"):
        await read_dialog_catalog(
            telegram, DialogQuery(cursor=first.next_cursor), tokens("foreign"),
            owner_id=OWNER, by_id=BY, bot_id=BOT,
        )
    second = await read(telegram, cursor=first.next_cursor)
    assert second.items[0].label is None
    assert len(telegram.requests) == 2
    selected = await read(telegram, peer_ref=first.items[0].peer_ref)
    assert selected.state == "selected"
    assert selected.items == first.items
    assert selected.catalog_rpc_count == 1 and len(telegram.requests) == 3


@pytest.mark.anyio
async def test_same_title_with_wrong_membership_stays_redacted():
    dialog = row(types.PeerChat(201), 2)
    telegram = Telegram(types.messages.Dialogs([dialog], [msg(dialog)], [group(201)], []),
                        valid_group=False)
    page = await read(telegram, query=CONTROL_GROUP_TITLE, folder="main")
    assert page.items[0].label is None
    assert CONTROL_GROUP_TITLE not in page.model_dump_json()


@pytest.mark.anyio
async def test_provider_offset_pinned_and_old_dialog(monkeypatch):
    monkeypatch.setattr("app.personal_telegram.dialog_catalog.SCAN_SIZE", 2)
    pinned, anchor = row(types.PeerChat(201), 1, pinned=True), row(types.PeerChannel(202), 3)
    old = row(types.PeerChat(203), 2)
    telegram = Telegram(
        types.messages.DialogsSlice(3, [pinned, anchor], [msg(pinned), msg(anchor)],
                                     [group(201, "Pinned"), channel(202)], []),
        types.messages.Dialogs([old], [msg(old)], [group(203, "Old synthetic dialog")], []),
    )
    first = await read(telegram, query="old", folder="main")
    assert not first.items and first.next_cursor
    second = await read(telegram, cursor=first.next_cursor)
    assert second.items[0].kind == "group"
    assert second.scanned == 3
    assert "Old synthetic dialog" not in second.model_dump_json()
    request = telegram.requests[1]
    assert request.offset_id == 3
    assert isinstance(request.offset_peer, types.InputPeerChannel)
    assert request.offset_peer.channel_id == 202
    assert request.exclude_pinned


@pytest.mark.anyio
async def test_product_discovery_and_owner_only_bridge(monkeypatch):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("f" * 43),
    )
    enabled = {tool["name"]: tool for tool in product.product_tools(settings)}
    assert enabled[DIALOGS_TOOL]["annotations"]["readOnlyHint"]
    assert DIALOGS_TOOL not in {
        tool["name"] for tool in product.product_tools(
            settings.model_copy(update={"gate_personal_dialog_catalog_enabled": False}),
        )
    }
    reply = {
        "state": "ok", "as_of": NOW.isoformat(), "coverage": "complete", "items": [],
        "next_cursor": None, "scanned": 2, "catalog_rpc_count": 1,
    }
    calls, scopes = [], []
    owner = SimpleNamespace(workspace_id="mark-personal", account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID])

    async def authorize(**kwargs):
        scopes.append(kwargs["required_scope"])
        return SimpleNamespace(access_scope=owner)

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def post(self, url, **kwargs):
            calls.append((url, kwargs["json"]["arguments"]))
            return product.httpx.Response(
                200, json=reply, request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    result = await product.dialog_product_call(settings, 1, DIALOGS_TOOL, {}, "Bearer fixture")
    page = result["result"]["structuredContent"]
    Draft202012Validator(enabled[DIALOGS_TOOL]["outputSchema"]).validate(page)
    assert page["scanned"] == 2
    assert scopes == [product.PRODUCT_OWNER_SCOPE]
    bridge = product.BRIDGE_ORIGIN + "/gate-m/personal/ru-dialogs"
    assert calls == [(bridge, {})]

    # The worker distinguishes omitted filters from an explicit change to
    # the signed snapshot. The Gate transport must preserve that distinction.
    cursor = tokens().encode({"purpose": "ru-dialog-page-v1"})
    await product.dialog_product_call(
        settings, 2, DIALOGS_TOOL, {"cursor": cursor}, "Bearer fixture",
    )
    await product.dialog_product_call(
        settings, 3, DIALOGS_TOOL, {"cursor": cursor, "folder": "all"}, "Bearer fixture",
    )
    assert calls[-2:] == [
        (bridge, {"cursor": cursor}),
        (bridge, {"cursor": cursor, "folder": "all"}),
    ]

    owner.workspace_id = "foreign"
    result = await product.dialog_product_call(settings, 4, DIALOGS_TOOL, {}, "Bearer fixture")
    assert result["result"]["structuredContent"]["error"] == "ru_scope_denied"
    assert len(calls) == 3
