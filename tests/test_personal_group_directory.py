"""Synthetic Telegram responses for the owner-only stage 3 read tools."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.api import personal_product_mcp as product
from app.api.mcp_routes import mcp_endpoint
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    CONTROL_GROUP_TITLE,
    CatalogEntry,
    DialogQuery,
    make_dialog_card,
    read_dialog_catalog,
)
from app.personal_telegram.group_directory import (
    COMMON_GROUPS_TOOL,
    GROUP_DIRECTORY_PATH,
    MEMBERS_TOOL,
    GroupLookup,
    read_group_directory,
)
from app.personal_telegram.rx_operations import RxTokens
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from telethon import utils
from telethon.errors import ChatAdminRequiredError
from telethon.tl import functions, types

RU, BY, OTHER = 101, 102, 103
GROUP = 201
CHANNEL = 301
ACCESS_HASH = 909
NOW = datetime(2026, 11, 1, tzinfo=UTC)
TOKENS = RxTokens(b"q" * 32, RU, "stage3-fixture")


class Telegram:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, type) and issubclass(response, Exception):
            raise response(request)
        return response


def peer_ref(kind, peer_id, access_hash=None, *, tokens=TOKENS):
    return make_dialog_card(
        peer_id, CatalogEntry(kind=kind, folder="main", label=None), tokens,
        int(datetime.now(UTC).timestamp()), access_hash=access_hash,
    ).peer_ref


def chat(chat_id=GROUP, title=CONTROL_GROUP_TITLE, **kwargs):
    return types.Chat(chat_id, title, types.ChatPhotoEmpty(), 2, NOW, 1, **kwargs)


def basic(*participants, hidden=False, **kwargs):
    roster = (
        types.ChatParticipantsForbidden(GROUP) if hidden
        else types.ChatParticipants(GROUP, list(participants), 1)
    )
    return types.messages.ChatFull(
        types.ChatFull(GROUP, "private group description", roster, types.PeerNotifySettings()),
        [chat(**kwargs)], [types.User(OTHER, first_name="private real-person name")],
    )


def supergroup(**kwargs):
    full = types.ChannelFull(
        CHANNEL, "private description", 0, 0, 0, types.PhotoEmpty(0),
        types.PeerNotifySettings(), [], 0, can_view_participants=True, **kwargs,
    )
    channel = types.Channel(
        CHANNEL, "private name", types.ChatPhotoEmpty(), NOW,
        megagroup=True, access_hash=ACCESS_HASH,
    )
    return types.messages.ChatFull(full, [channel], [])


async def read(telegram, tool=MEMBERS_TOOL, **args):
    return await read_group_directory(
        telegram, tool, GroupLookup(**args), TOKENS, owner_id=RU, by_id=BY,
        group_peer_id=-GROUP,
    )


@pytest.mark.anyio
async def test_basic_group_has_stable_pages_and_hides_non_enrolled_people():
    response = basic(
        types.ChatParticipantAdmin(OTHER, RU, NOW),
        types.ChatParticipantCreator(BY),
        types.ChatParticipant(RU, BY, NOW),
    )
    telegram = Telegram(response, response, response)
    first = await read(telegram, peer_ref=peer_ref("group", -GROUP), page_size=1)
    second = await read(telegram, cursor=first.next_cursor, page_size=1)
    third = await read(telegram, cursor=second.next_cursor)
    assert (first.coverage, second.coverage, third.coverage) == ("more", "more", "complete")
    assert [(page.items[0].account, page.items[0].role) for page in (first, second, third)] == [
        ("RU", "member"), ("BY", "creator"), (None, None),
    ]
    assert "real-person" not in third.model_dump_json()
    assert all(
        isinstance(req, functions.messages.GetFullChatRequest) and req.chat_id == GROUP
        for req in telegram.requests
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response", "state"),
    [(basic(), "empty"), (basic(hidden=True), "participants_hidden"),
     (basic(left=True), "access_denied")],
)
async def test_empty_hidden_and_no_access_are_distinct(response, state):
    page = await read(Telegram(response), peer_ref=peer_ref("group", -GROUP))
    assert (page.state, page.items, page.next_cursor) == (state, [], None)


@pytest.mark.anyio
async def test_basic_change_stops_continuation_and_migration_returns_exact_new_ref():
    first = basic(types.ChatParticipantCreator(BY), types.ChatParticipant(RU, BY, NOW))
    changed = basic(types.ChatParticipantCreator(BY), types.ChatParticipant(OTHER, BY, NOW))
    migrated = basic(migrated_to=types.InputChannel(CHANNEL, ACCESS_HASH), deactivated=True)
    telegram = Telegram(first, changed, migrated)
    ref = peer_ref("group", -GROUP)
    start = await read(telegram, peer_ref=ref, page_size=1)
    result = await read(telegram, cursor=start.next_cursor)
    assert (result.coverage, result.items, result.next_cursor) == ("telegram_changed", [], None)
    replacement = await read(telegram, peer_ref=ref)
    assert replacement.state == "group_migrated"
    assert replacement.items[0].kind == "supergroup"
    assert TOKENS.decode(replacement.items[0].peer_ref)["access_hash"] == ACCESS_HASH


@pytest.mark.anyio
async def test_supergroup_pages_use_channel_method_and_exact_access_hash():
    participants = [types.ChannelParticipant(user_id, NOW) for user_id in (RU, BY)]
    telegram = Telegram(
        supergroup(), types.channels.ChannelParticipants(2, participants[:1], [], []),
        supergroup(), types.channels.ChannelParticipants(2, participants[1:], [], []),
    )
    ref = peer_ref("supergroup", utils.get_peer_id(types.PeerChannel(CHANNEL)), ACCESS_HASH)
    first = await read(telegram, peer_ref=ref, page_size=2)
    second = await read(telegram, cursor=first.next_cursor, page_size=2)
    assert [first.items[0].account, second.items[0].account] == ["RU", "BY"]
    assert second.coverage == "complete" and second.next_cursor is None
    assert [first.directory_rpc_count, second.directory_rpc_count] == [2, 2]
    assert all(
        request.channel.channel_id == CHANNEL and request.channel.access_hash == ACCESS_HASH
        for request in telegram.requests
    )
    assert [request.offset for request in telegram.requests[1::2]] == [0, 1]


@pytest.mark.anyio
async def test_supergroup_hidden_and_provider_permission_failure():
    ref = peer_ref("supergroup", utils.get_peer_id(types.PeerChannel(CHANNEL)), ACCESS_HASH)
    hidden = Telegram(supergroup(participants_hidden=True))
    page = await read(hidden, peer_ref=ref)
    assert (page.state, page.directory_rpc_count, len(hidden.requests)) == (
        "participants_hidden", 1, 1,
    )
    denied = await read(Telegram(supergroup(), ChatAdminRequiredError), peer_ref=ref)
    assert (denied.state, denied.directory_rpc_count) == ("access_denied", 2)


@pytest.mark.anyio
async def test_empty_supergroup_batch_with_remaining_members_is_explicitly_partial():
    ref = peer_ref("supergroup", utils.get_peer_id(types.PeerChannel(CHANNEL)), ACCESS_HASH)
    telegram = Telegram(supergroup(), types.channels.ChannelParticipants(5, [], [], []))
    page = await read(telegram, peer_ref=ref)
    assert (page.state, page.coverage, page.next_cursor) == ("ok", "provider_limited", None)


@pytest.mark.anyio
async def test_common_groups_page_uses_exact_catalog_person_and_redacted_group_targets():
    user = types.User(BY, access_hash=ACCESS_HASH, first_name="private contact name")
    peer = types.PeerUser(BY)
    catalog = Telegram(types.messages.Dialogs(
        [types.Dialog(peer, 1, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings())],
        [], [], [user],
    ))
    discovery = await read_dialog_catalog(
        catalog, DialogQuery(kind="person"), TOKENS, owner_id=RU, by_id=BY, bot_id=None,
    )
    ref = discovery.items[0].peer_ref
    telegram = Telegram(
        types.messages.ChatsSlice(2, [chat(GROUP), chat(200, title="private title")]),
        basic(types.ChatParticipantCreator(BY), types.ChatParticipant(RU, BY, NOW)),
        types.messages.Chats([chat(200, title="private title")]),
    )
    first = await read(telegram, COMMON_GROUPS_TOOL, peer_ref=ref, page_size=1)
    second = await read(telegram, COMMON_GROUPS_TOOL, cursor=first.next_cursor, page_size=1)
    assert [first.items[0].label, second.items[0].label] == [CONTROL_GROUP_TITLE, None]
    assert first.items[0].folder is None
    assert "private title" not in second.model_dump_json()
    assert second.coverage == "complete" and second.next_cursor is None
    common_requests = telegram.requests[::2]
    assert [request.max_id for request in common_requests] == [0, GROUP]
    assert isinstance(telegram.requests[1], functions.messages.GetFullChatRequest)
    assert [first.directory_rpc_count, second.directory_rpc_count] == [2, 1]
    assert all(
        isinstance(request, functions.messages.GetCommonChatsRequest)
        and request.user_id.user_id == BY and request.user_id.access_hash == ACCESS_HASH
        for request in common_requests
    )
    empty = await read(Telegram(types.messages.Chats([])), COMMON_GROUPS_TOOL, peer_ref=ref)
    assert (empty.state, empty.items) == ("empty", [])


@pytest.mark.anyio
@pytest.mark.parametrize("complete", [True, False])
async def test_common_groups_projects_unordered_pages_without_unsafe_continuation(complete):
    rows = [chat(GROUP - 1, title="private title"), chat(GROUP)]
    result = types.messages.Chats(rows) if complete else types.messages.ChatsSlice(3, rows)
    telegram = Telegram(
        result,
        basic(types.ChatParticipantCreator(BY), types.ChatParticipant(RU, BY, NOW)),
    )
    page = await read(
        telegram, COMMON_GROUPS_TOOL, peer_ref=peer_ref("person", BY, ACCESS_HASH), page_size=2,
    )
    assert [item.label for item in page.items] == [None, CONTROL_GROUP_TITLE]
    assert page.coverage == ("complete" if complete else "telegram_changed")
    assert page.next_cursor is None
    assert page.directory_rpc_count == 2
    assert "private title" not in page.model_dump_json()


@pytest.mark.anyio
async def test_common_group_title_is_disclosed_only_for_verified_owner_membership():
    telegram = Telegram(
        types.messages.Chats([chat(GROUP)]),
        basic(types.ChatParticipantCreator(BY), types.ChatParticipant(OTHER, BY, NOW)),
    )
    page = await read(
        telegram, COMMON_GROUPS_TOOL, peer_ref=peer_ref("person", BY, ACCESS_HASH),
    )
    assert len(page.items) == 1 and page.items[0].label is None
    assert CONTROL_GROUP_TITLE not in page.model_dump_json()


@pytest.mark.anyio
async def test_wrong_peer_type_cross_tool_and_cross_owner_cursors_fail_before_rpc():
    prepared = Telegram(basic(types.ChatParticipantCreator(BY), types.ChatParticipant(RU, BY, NOW)))
    first = await read(prepared, peer_ref=peer_ref("group", -GROUP), page_size=1)
    other_tokens = RxTokens(b"q" * 32, RU, "other-workspace")
    unauthorized = peer_ref("person", BY, ACCESS_HASH, tokens=other_tokens)
    telegram = Telegram()
    for tool, args, error in [
        (COMMON_GROUPS_TOOL, {"cursor": first.next_cursor},
         "group_directory_cursor_invalid_or_expired"),
        (MEMBERS_TOOL, {"peer_ref": peer_ref("person", BY, ACCESS_HASH)},
         "group_directory_wrong_target_kind"),
        (COMMON_GROUPS_TOOL, {"peer_ref": unauthorized}, "dialog_peer_ref_invalid_or_expired"),
        (COMMON_GROUPS_TOOL, {"peer_ref": peer_ref("person", BY)},
         "group_directory_reselect_target"),
    ]:
        with pytest.raises(CommandRuntimeError, match=error):
            await read(telegram, tool, **args)
    assert telegram.requests == []


@pytest.mark.anyio
async def test_mcp_discovery_bridge_contract_and_scope(monkeypatch):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        MCP_AUTHORIZATION_SERVER="https://auth.example.test",
        MCP_OAUTH_JWKS_URL="https://auth.example.test/.well-known/jwks.json",
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("f" * 43),
    )
    tools = {tool["name"]: tool for tool in product.product_tools(settings)}
    disabled = {
        tool["name"] for tool in product.product_tools(
            settings.model_copy(update={"gate_personal_dialog_catalog_enabled": False}),
        )
    }
    for name in (MEMBERS_TOOL, COMMON_GROUPS_TOOL):
        assert tools[name]["annotations"]["readOnlyHint"] is True
        assert name not in disabled
    calls = []
    owner = SimpleNamespace(workspace_id="mark-personal", account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID])
    reply = await read(Telegram(basic()), peer_ref=peer_ref("group", -GROUP))

    async def authorize(**kwargs):
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace(access_scope=owner)

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def post(self, url, **kwargs):
            calls.append((url, kwargs["json"]))
            return product.httpx.Response(
                200, json=reply.model_dump(mode="json"), request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    target = peer_ref("group", -GROUP)
    async def call(request_id):
        return await mcp_endpoint(
            {"id": request_id, "method": "tools/call", "params": {
                "name": MEMBERS_TOOL, "arguments": {"peer_ref": target},
            }},
            settings=settings, authorization="Bearer fixture",
        )

    result = await call(1)
    page = result["result"]["structuredContent"]
    Draft202012Validator(tools[MEMBERS_TOOL]["outputSchema"]).validate(page)
    assert page["state"] == "empty"
    assert calls[0][0] == product.BRIDGE_ORIGIN + GROUP_DIRECTORY_PATH
    assert calls[0][1]["arguments"]["peer_ref"] == target

    owner.account_ids = []
    denied = await call(2)
    assert denied["result"]["structuredContent"]["error"] == "ru_scope_denied"
    assert len(calls) == 1
