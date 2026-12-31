"""Stage 2 reads on real Telethon TL shapes without provider calls."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from app.api import mcp_routes
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import product_bridge
from app.personal_telegram.cloud_worker import RuCloudWorker, TelethonRuntimeClient
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    BY_LABEL,
    CONTROL_GROUP_TITLE,
    DIALOGS_TOOL,
    SAVED_LABEL,
)
from app.personal_telegram.group_directory import COMMON_GROUPS_TOOL
from app.personal_telegram.ru_group_attachment import ATTACHMENT_TOOL
from app.personal_telegram.ru_history import (
    HISTORY_TOOL,
    INBOX_TOOL,
    HistoryQuery,
    InboxQuery,
    read_ru_history,
    read_ru_inbox,
)
from app.personal_telegram.rx_operations import RxTokens
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from pydantic import SecretStr, ValidationError
from telethon import utils
from telethon.errors import ChannelPrivateError, ChatIdInvalidError
from telethon.tl import functions, types

OWNER, BY, BOT, GROUP = 101, 102, 103, 200
NOW = datetime(2026, 11, 30, tzinfo=UTC)


def tokens(audience="owner"):
    return RxTokens(b"k" * 32, OWNER, audience)


def target(peer, kind, label=None, *, old_ref=False):
    data = {
        "purpose": "ru-dialog-peer-v1",
        "peer": utils.get_peer_id(peer),
        "entry": {"kind": kind, "folder": "main", "label": label},
        "as_of": int(datetime.now(UTC).timestamp()),
    }
    if not old_ref:
        data["access_hash"] = 987654321
    return tokens().encode(data)


def message(message_id, peer, *, sender=None, date=NOW, text="Stage 2 control", **kw):
    return types.Message(
        message_id, peer, date=date, from_id=sender, message=text, **kw,
    )


class FakeTelegram:
    def __init__(self, *rows):
        self.rows = list(rows)
        self.calls = []
        self.exact_override = None
        self.only_owners = True

    async def __call__(self, request):
        self.calls.append(request)
        if isinstance(request, functions.messages.GetFullChatRequest):
            assert request.chat_id == GROUP
            members = [
                types.ChatParticipantCreator(BY),
                types.ChatParticipant(OWNER if self.only_owners else 400, BY, NOW),
            ]
            return types.messages.ChatFull(
                types.ChatFull(
                    GROUP, "", types.ChatParticipants(GROUP, members, 1),
                    types.PeerNotifySettings(),
                ),
                [types.Chat(GROUP, CONTROL_GROUP_TITLE, types.ChatPhotoEmpty(), 2, NOW, 1)], [],
            )
        assert isinstance(request, functions.messages.GetHistoryRequest)
        peer = self.peer_id(request.peer)
        rows = sorted(
            [r for r in self.rows if utils.get_peer_id(r.peer_id) == peer],
            key=lambda r: r.id, reverse=True,
        )
        if request.add_offset < 0:
            eligible = [r for r in rows if r.id >= request.offset_id]
            page = eligible[-request.limit:]
        else:
            eligible = [r for r in rows if not request.offset_id or r.id < request.offset_id]
            page = eligible[:request.limit]
        if request.offset_date is not None:
            eligible = [r for r in eligible if r.date < request.offset_date]
            page = eligible[:request.limit]
        if len(eligible) > len(page):
            return types.messages.MessagesSlice(len(rows), page, [], [], [])
        return types.messages.Messages(page, [], [], [])

    @staticmethod
    def peer_id(peer):
        return OWNER if isinstance(peer, types.InputPeerSelf) else utils.get_peer_id(peer)

    async def get_messages(self, peer, *, ids):
        self.calls.append((peer, ids))
        if self.exact_override is not None:
            return self.exact_override
        return next(
            (r for r in self.rows if r.id == ids and utils.get_peer_id(r.peer_id)
             == self.peer_id(peer)),
            None,
        )


async def read(telegram, **arguments):
    return await read_ru_history(
        telegram, HistoryQuery(**arguments), tokens(), owner_id=OWNER, by_id=BY, bot_id=BOT,
        group_peer_id=-GROUP,
    )


async def inbox(telegram, **arguments):
    return await read_ru_inbox(
        telegram, InboxQuery(**arguments), tokens(), owner_id=OWNER, by_id=BY, bot_id=BOT,
        group_peer_id=-GROUP,
    )


def test_inbox_defaults_to_local_day_and_requires_a_fixed_selection():
    now = datetime(2026, 11, 29, 22, tzinfo=UTC)
    assert InboxQuery(peer_ref="ref").history_query(now).from_at == (
        datetime(2026, 11, 29, 21, tzinfo=UTC)
    )
    assert InboxQuery(peer_ref="ref", timezone="Asia/Tokyo").history_query(now).from_at == (
        datetime(2026, 11, 29, 15, tzinfo=UTC)
    )
    for arguments in ({}, {"cursor": "x", "count": 5}, {"peer_ref": "x", "timezone": "invalid"}):
        with pytest.raises(ValidationError):
            InboxQuery(**arguments)


@pytest.mark.anyio
async def test_inbox_snapshot_and_fresh_boundary_only_include_selected_incoming():
    group, by, unselected = types.PeerChat(GROUP), types.PeerUser(BY), types.PeerUser(800)
    selected = [target(group, "group", CONTROL_GROUP_TITLE), target(by, "person", BY_LABEL)]
    telegram = FakeTelegram(
        message(3, group, sender=by),
        message(4, group, sender=by),
        message(5, by, out=True),
        message(6, unselected, sender=unselected),
        message(7, by, sender=by, date=NOW - timedelta(seconds=1)),
    )
    first = await inbox(
        telegram, peer_refs=selected, from_at=NOW - timedelta(hours=1),
        until=NOW + timedelta(hours=1), page_size=1,
    )
    assert first.state == "partial" and first.coverage == "more"
    assert [item.message_id for item in first.items] == [4]
    assert first.items[0].peer_ref == selected[0]
    assert first.items[0].text == "Stage 2 control"
    telegram.rows.append(message(8, group, sender=by))
    second = await inbox(telegram, cursor=first.next_cursor, page_size=10)
    assert [item.message_id for item in second.items] == [3, 7]
    assert [item.peer_ref for item in second.items] == selected
    assert second.snapshot_at == first.snapshot_at
    assert (second.from_at, second.until) == (first.from_at, first.until)
    assert second.state == "ok" and second.matched == 3 and second.next_cursor is None
    fresh = await inbox(
        telegram, peer_refs=selected, after_message_ref=first.items[0].message_ref,
    )
    assert [item.message_id for item in fresh.items] == [8]
    assert fresh.from_at == NOW and fresh.state == "ok"
    assert fresh.after_message_ref == first.items[0].message_ref
    assert fresh.snapshot_at >= first.snapshot_at
    with pytest.raises(CommandRuntimeError, match="inbox_boundary_outside_selection"):
        await inbox(
            telegram, peer_ref=selected[1], after_message_ref=first.items[0].message_ref,
        )
    with pytest.raises(CommandRuntimeError, match="history_cursor_invalid_or_expired"):
        await read(telegram, cursor=first.next_cursor)


@pytest.mark.anyio
async def test_inbox_distinguishes_empty_partial_and_no_access_with_channel_link():
    channel = types.PeerChannel(300)
    denied = types.PeerChannel(400)
    channel_ref, denied_ref = (target(peer, "channel") for peer in (channel, denied))

    class RestrictedTelegram(FakeTelegram):
        async def __call__(self, request):
            if self.peer_id(request.peer) == utils.get_peer_id(denied):
                self.calls.append(request)
                raise ChannelPrivateError(request)
            return await super().__call__(request)

    telegram = RestrictedTelegram(message(9, channel, post=True, text="Private channel text"))
    window = {"from_at": NOW - timedelta(hours=1), "until": NOW + timedelta(hours=1)}
    result = await inbox(telegram, peer_refs=[denied_ref, channel_ref], **window)
    assert result.state == "partial" and result.next_cursor is None
    assert [source.coverage for source in result.sources] == ["no_access", "complete"]
    assert result.sources[0].reason == "history_dialog_unavailable"
    assert result.history_rpc_count == len(telegram.calls) == 3
    assert result.items[0].link == "https://t.me/c/300/9" and result.items[0].text is None
    assert result.items[0].peer_ref == channel_ref
    no_access = await inbox(telegram, peer_ref=denied_ref, **window)
    assert no_access.state == "no_access" and not no_access.items
    empty = await inbox(
        telegram, peer_ref=channel_ref, from_at=NOW + timedelta(minutes=1),
        until=NOW + timedelta(hours=1),
    )
    assert empty.state == "empty" and empty.coverage == "complete"


@pytest.mark.anyio
async def test_inbox_count_limit_is_explicit():
    peer = types.PeerUser(BY)
    telegram = FakeTelegram(message(1, peer), message(2, peer))
    result = await inbox(
        telegram, peer_ref=target(peer, "person"), from_at=NOW - timedelta(hours=1),
        until=NOW + timedelta(hours=1), count=1,
    )
    assert result.state == "partial" and result.coverage == "count_limit"
    assert result.next_cursor is None and result.sources[0].coverage == "partial"


@pytest.mark.anyio
@pytest.mark.parametrize("order", ["newest_first", "oldest_first"])
async def test_new_message_does_not_move_snapshot_or_duplicate_same_second(order):
    peer = types.PeerUser(BY)
    telegram = FakeTelegram(*(
        message(i, peer, sender=types.PeerUser(OWNER if i % 2 else BY), out=i % 2 == 1)
        for i in range(1, 6)
    ))
    first = await read(telegram, peer_ref=target(peer, "person", BY_LABEL),
                       page_size=2, order=order, count=5)
    telegram.rows.append(message(6, peer, sender=peer, date=NOW + timedelta(seconds=1)))
    second = await read(telegram, cursor=first.next_cursor)
    third = await read(telegram, cursor=second.next_cursor)
    expected = list(range(1, 6))
    if order == "newest_first":
        expected.reverse()
    assert [i.message_id for p in (first, second, third) for i in p.items] == expected
    assert [len(first.items), len(second.items), len(third.items)] == [2, 2, 1]
    assert [first.history_rpc_count, second.history_rpc_count, third.history_rpc_count] == [2, 1, 1]
    assert third.scanned == 5 and third.next_cursor is None
    for page in (first, second, third):
        for item in page.items:
            assert (item.author, item.direction) == (
                ("ru", "outgoing") if item.message_id % 2 else ("by", "incoming")
            )


@pytest.mark.anyio
async def test_owned_group_author_date_search_reply_exact_and_membership():
    peer = types.PeerChat(GROUP)
    rows = [
        message(1, peer, sender=types.PeerUser(BY), date=NOW - timedelta(seconds=1)),
        message(2, peer, sender=types.PeerUser(BY), date=NOW),
        message(3, peer, sender=types.PeerUser(OWNER), out=True),
        message(
            4, peer, sender=types.PeerUser(BY), text="Stage 2 media",
            media=types.MessageMediaPhoto(), reply_to=types.MessageReplyHeader(reply_to_msg_id=3),
        ),
        message(5, peer, sender=types.PeerUser(BY), date=NOW + timedelta(days=1)),
    ]
    telegram = FakeTelegram(*rows)
    page = await read(
        telegram, peer_ref=target(peer, "group", CONTROL_GROUP_TITLE, old_ref=True),
        **{"from": NOW}, until=NOW + timedelta(days=1), text="stage 2",
        author="by", direction="incoming",
    )
    assert [i.message_id for i in page.items] == [4, 2]
    assert page.history_rpc_count == 3
    assert page.items[0].kind == "photo" and page.items[0].caption == "Stage 2 media"
    assert page.items[0].text is None
    reply = await read(telegram, message_ref=page.items[0].reply_to)
    assert reply.items[0].message_id == 3 and reply.items[0].direction == "outgoing"
    assert reply.history_rpc_count == 2
    telegram.exact_override = message(3, types.PeerUser(BY))
    with pytest.raises(CommandRuntimeError, match="history_message_not_found"):
        await read(telegram, message_ref=page.items[0].reply_to)
    telegram.only_owners = False
    with pytest.raises(CommandRuntimeError, match="group_membership_changed"):
        await read(telegram, message_ref=page.items[0].message_ref)


@pytest.mark.anyio
@pytest.mark.parametrize("kind,peer", [
    ("person", types.PeerUser(606)),
    ("bot", types.PeerUser(BOT)),
    ("group", types.PeerChat(606)),
    ("supergroup", types.PeerChannel(606)),
    ("channel", types.PeerChannel(606)),
])
async def test_non_enrolled_peers_never_expose_payload(kind, peer):
    telegram = FakeTelegram(
        message(2, peer, sender=types.PeerUser(616), text="private-fixture-payload",
                post_author="private-fixture-signature"),
        message(1, peer, sender=types.PeerUser(616), text="protected-fixture", noforwards=True),
    )
    ref = target(peer, kind)
    page = await read(telegram, peer_ref=ref)
    assert [i.message_id for i in page.items] == [2, 1]
    assert all(word not in page.model_dump_json() for word in (
        "private-fixture-payload", "private-fixture-signature", "protected-fixture",
    ))
    assert page.items[1].protected and page.items[1].link is None
    if kind in {"supergroup", "channel"}:
        assert page.items[0].link == "https://t.me/c/606/2"
    with pytest.raises(CommandRuntimeError, match="history_search_requires_control_dialog"):
        await read(telegram, peer_ref=ref, text="private-fixture")
    assert len(telegram.calls) == 2


@pytest.mark.anyio
async def test_exact_author_filter_preserves_anonymity_and_chat_binding():
    peer = types.PeerChannel(606)
    ref = target(peer, "supergroup")
    telegram = FakeTelegram(
        message(3, peer, sender=types.PeerUser(607)),
        message(2, peer, sender=types.PeerUser(608)),
        message(1, peer, sender=types.PeerUser(607)),
    )
    page = await read(telegram, peer_ref=ref, page_size=1)
    author_ref = page.items[0].author_ref
    assert author_ref and page.items[0].author == "other"
    matched = await read(telegram, peer_ref=ref, author_ref=author_ref)
    assert [item.message_id for item in matched.items] == [3, 1]
    with pytest.raises(CommandRuntimeError, match="history_author_ref_invalid_or_expired"):
        await read(
            telegram, peer_ref=target(types.PeerChannel(609), "channel"), author_ref=author_ref,
        )


@pytest.mark.anyio
async def test_saved_forwards_and_other_saved_subdialogs_are_redacted():
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(
        message(1, peer, out=True),
        message(2, peer, out=True, saved_peer_id=types.PeerUser(BY), text="other chat"),
        message(
            3, peer, out=True, text="forward source",
            fwd_from=types.MessageFwdHeader(NOW, from_id=types.PeerChannel(241)),
        ),
        types.MessageService(4, peer, NOW, types.MessageActionEmpty(), out=True),
    )
    page = await read(telegram, peer_ref=target(peer, "saved", SAVED_LABEL))
    assert [(i.message_id, i.kind, i.text) for i in page.items] == [
        (4, "service", None), (3, "text", None), (2, "text", None),
        (1, "text", "Stage 2 control"),
    ]
    assert page.items[1].forwarded_from == "channel"


@pytest.mark.anyio
@pytest.mark.parametrize("own_saved_peer", [False, True])
async def test_self_saved_message_without_out_flag_is_searchable_as_outgoing(own_saved_peer):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(
        message(
            4, peer, out=False, text="Hello World", saved_peer_id=peer if own_saved_peer else None,
        ),
        message(3, peer, out=False, text="Hello World", saved_peer_id=types.PeerUser(BY)),
    )
    page = await read(
        telegram, peer_ref=target(peer, "saved"), text="Hello World",
        direction="outgoing", author="ru",
    )
    assert [(item.message_id, item.direction, item.author, item.text) for item in page.items] == [
        (4, "outgoing", "ru", "Hello World"),
    ]


@pytest.mark.anyio
async def test_multiple_peers_merge_stable_ties_and_cursor_rejects_other_owner():
    saved, by = types.PeerUser(OWNER), types.PeerUser(BY)
    telegram = FakeTelegram(
        message(4, saved, out=True, date=NOW + timedelta(seconds=1)),
        message(4, by, sender=by),
        message(1, by, sender=by),
        message(2, saved, out=True),
    )
    page = await read(
        telegram, peer_refs=[target(saved, "saved", SAVED_LABEL), target(by, "person", BY_LABEL)],
        count=3, page_size=1,
    )
    next_page = await read(telegram, cursor=page.next_cursor, page_size=2)
    assert [(i.chat.kind, i.message_id) for i in page.items + next_page.items] == [
        ("saved", 4), ("person", 4), ("person", 1),
    ]
    assert next_page.next_cursor is None
    with pytest.raises(CommandRuntimeError, match="history_cursor_invalid_or_expired"):
        await read_ru_history(
            telegram, HistoryQuery(cursor=page.next_cursor), tokens("other"),
            owner_id=OWNER, by_id=BY, bot_id=BOT,
        )
    with pytest.raises(ValidationError):
        HistoryQuery(cursor=page.next_cursor, direction="incoming")


@pytest.mark.anyio
@pytest.mark.parametrize("order,expected", [("newest_first", [12, 11]), ("oldest_first", [11, 12])])
async def test_dated_window_reaches_old_rows_and_keeps_subsecond_upper_bound(order, expected):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(
        message(i, peer, out=True, date=NOW + timedelta(seconds=i))
        for i in range(1, 501)
    ))
    query = {"from": NOW + timedelta(seconds=10, microseconds=1)}
    page = await read(
        telegram, peer_ref=target(peer, "saved"), order=order, **query,
        until=NOW + timedelta(seconds=12, microseconds=1),
    )
    assert [item.message_id for item in page.items] == expected
    assert page.coverage == "complete" and page.scanned == 2


@pytest.mark.anyio
async def test_empty_provider_row_does_not_hide_newer_item_of_another_stream():
    saved, by = types.PeerUser(OWNER), types.PeerUser(BY)
    telegram = FakeTelegram(
        types.MessageEmpty(10, saved),
        message(9, saved, out=True, date=NOW + timedelta(seconds=2)),
        message(7, by, sender=by, date=NOW + timedelta(seconds=1)),
    )
    first = await read(
        telegram, peer_refs=[target(saved, "saved"), target(by, "person")], page_size=1,
    )
    second = await read(telegram, cursor=first.next_cursor)
    assert [item.message_id for item in first.items + second.items] == [9, 7]
    assert second.scanned == 3


@pytest.mark.anyio
async def test_sparse_matches_show_partial_and_advance():
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(
        message(i, peer, out=True, text="find" if i == 1 else "")
        for i in range(1, 53)
    ))
    first = await read(telegram, peer_ref=target(peer, "saved", SAVED_LABEL), text="find")
    assert first.scanned == 50 and first.state == "partial" and not first.items
    second = await read(telegram, cursor=first.next_cursor)
    assert [i.message_id for i in second.items] == [1]
    assert second.scanned == 52 and second.coverage == "complete"


@pytest.mark.anyio
@pytest.mark.parametrize("tool", [HISTORY_TOOL, INBOX_TOOL])
async def test_gate_advertises_owner_read_scope_and_forwards_only_cursor(monkeypatch, tool):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("f" * 43),
    )
    enabled = {tool["name"]: tool for tool in product.product_tools(settings)}
    for name in (DIALOGS_TOOL, HISTORY_TOOL):
        definition = enabled[name]
        flag = definition["inputSchema"]["properties"]["owner_view"]
        assert flag["type"] == "boolean" and flag["default"] is False
        assert "owner_view=true" in definition["description"]
        assert definition["annotations"]["readOnlyHint"]
    assert enabled[tool]["annotations"]["readOnlyHint"]
    validator = Draft202012Validator(enabled[tool]["outputSchema"])
    reply = {
        "state": "empty", "coverage": "complete", "items": [], "next_cursor": None,
        "scanned": 0, "history_rpc_count": 1, "applied": {},
    }
    if tool == INBOX_TOOL:
        del reply["applied"]
        reply.update({
            "sources": [
                {"chat": {"kind": "person", "folder": "main", "label": None},
                 "peer_ref": "ref", "coverage": "complete"},
            ],
            "from_at": NOW.isoformat(),
            "until": (NOW + timedelta(hours=1)).isoformat(),
            "snapshot_at": (NOW + timedelta(hours=1)).isoformat(),
            "timezone": "Europe/Moscow",
            "matched": 0,
        })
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
            calls.append((url, kwargs["json"]))
            return product.httpx.Response(
                200, json=reply, request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    result = await product.dialog_product_call(
        settings, 1, tool, {"cursor": "opaque"}, "Bearer fixture",
    )
    validator.validate(result["result"]["structuredContent"])
    assert calls == [(product.BRIDGE_ORIGIN + "/gate-m/personal/ru-messages",
                      {"tool": tool, "arguments": {"cursor": "opaque"}})]
    assert scopes == [product.PRODUCT_OWNER_SCOPE]
    owner.account_ids.clear()
    result = await product.dialog_product_call(
        settings, 2, tool, {"cursor": "opaque"}, "Bearer fixture",
    )
    assert result["result"]["structuredContent"]["error"] == "ru_scope_denied"
    assert len(calls) == 1


@pytest.mark.anyio
async def test_count_thirty_and_hard_scan_limit():
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(message(i, peer, out=True) for i in range(1, 501)))
    page = await read(
        telegram, peer_ref=target(peer, "saved"), count=30, page_size=20,
    )
    second = await read(telegram, cursor=page.next_cursor)
    assert [i.message_id for i in page.items + second.items] == list(range(500, 470, -1))
    assert second.next_cursor is None
    partial = await read(telegram, peer_ref=target(peer, "saved"), text="missing")
    for _ in range(7):
        assert partial.next_cursor and not partial.items
        partial = await read(telegram, cursor=partial.next_cursor)
    assert partial.scanned == 400 and partial.coverage == "scan_limit"
    assert partial.state == "partial" and partial.next_cursor is None


@pytest.mark.anyio
@pytest.mark.parametrize("tool", [HISTORY_TOOL, INBOX_TOOL])
async def test_ru_bridge_uses_owner_bound_reference_and_checks_both_credentials(monkeypatch, tool):
    from app.personal_telegram.ru_history import HISTORY_PATH

    calls = []
    peer = types.PeerUser(OWNER if tool == HISTORY_TOOL else BY)
    telegram = FakeTelegram(message(9, peer, out=tool == HISTORY_TOOL))

    async def authorize(**kwargs):
        calls.append("oauth")
        assert kwargs["authorization"] == "Bearer fixture"
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace()

    async def check_binding():
        calls.append("binding")

    async def read_once(query, codec, *, by_id, bot_id, group_peer_id):
        read_command = read_ru_inbox if isinstance(query, InboxQuery) else read_ru_history
        return await read_command(
            telegram, query, codec, owner_id=OWNER, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id,
        )

    journal = SimpleNamespace(
        for_client=lambda _principal: calls.append("client"),
        store=SimpleNamespace(_principal=lambda *_: "owner"),
        check_binding=check_binding,
        _read_worker=lambda *_: SimpleNamespace(read_ru_history_once=read_once),
    )
    config = SimpleNamespace(
        bridge_token=SecretStr("q" * 43),
        ru_history_enabled=True,
        oauth_settings=lambda: None,
        oauth_owner_subject=None,
        key=lambda purpose: base64.urlsafe_b64encode(b"k" * 32)
        if purpose == "dialog-catalog" else b"",
        expected_provider_owner=OWNER,
        by_peer_id=BY,
        group_peer_id=-GROUP,
        rx_bot_id=BOT,
    )
    monkeypatch.setattr(product_bridge, "authenticate_mcp_oauth", authorize)
    app = FastAPI()
    app.include_router(product_bridge.router)
    app.state.personal_product = product_bridge.ProductRuntime(
        journal, config, asyncio.Event(), {},
    )
    args = {"tool": tool, "arguments": {
        "peer_ref": target(peer, "saved" if tool == HISTORY_TOOL else "person"),
    }}
    if tool == INBOX_TOOL:
        args["arguments"].update({
            "from": (NOW - timedelta(minutes=1)).isoformat(),
            "until": (NOW + timedelta(minutes=1)).isoformat(),
        })
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://ru") as client:
        denied = await client.post(HISTORY_PATH, json=args)
        assert denied.status_code == 403 and not calls
        result = await client.post(HISTORY_PATH, json=args, headers={
            product.BRIDGE_HEADER: "q" * 43, "Authorization": "Bearer fixture",
        })
    assert result.status_code == 200
    assert result.json()["items"][0]["message_id"] == 9
    assert calls == ["oauth", "client", "binding"]


class CatalogTelegram(FakeTelegram):
    def __init__(self, mode):
        self.other_group = GROUP + 1
        by = types.PeerUser(BY)
        super().__init__(*(
            message(msg, types.PeerChat(chat), sender=by, text=f"synthetic-{chat}-{msg}")
            for chat in (GROUP, self.other_group) for msg in (1, 2)
        ))
        self.only_owners = mode != "changed"
        self.mode = mode
        self.title = "Renamed synthetic group" if mode == "renamed" else CONTROL_GROUP_TITLE

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetFullChatRequest):
            if request.chat_id == self.other_group:
                self.calls.append(request)
                members = [types.ChatParticipantCreator(BY), types.ChatParticipant(OWNER, BY, NOW)]
                return types.messages.ChatFull(
                    types.ChatFull(
                        self.other_group, "", types.ChatParticipants(self.other_group, members, 1),
                        types.PeerNotifySettings(),
                    ),
                    [types.Chat(
                        self.other_group, CONTROL_GROUP_TITLE, types.ChatPhotoEmpty(), 2, NOW, 1,
                    )], [],
                )
            if self.mode == "unavailable":
                self.calls.append(request)
                raise ChatIdInvalidError(request)
            response = await super().__call__(request)
            response.chats[0].title = self.title
            if self.mode == "migrated":
                response.chats[0].migrated_to = types.InputChannel(GROUP, 987654321)
            return response
        if isinstance(request, (functions.messages.GetDialogsRequest,
                                functions.messages.GetCommonChatsRequest)):
            self.calls.append(request)
            chats = [
                types.Chat(chat_id, title, types.ChatPhotoEmpty(), 2, NOW, 1)
                for chat_id, title in ((self.other_group, CONTROL_GROUP_TITLE), (GROUP, self.title))
            ]
            if isinstance(request, functions.messages.GetCommonChatsRequest):
                return types.messages.Chats(chats)
            dialogs = [
                types.Dialog(types.PeerChat(chat.id), 2, 0, 0, 0, 0, 0, 0,
                             types.PeerNotifySettings())
                for chat in chats
            ]
            return types.messages.Dialogs(dialogs, [], chats, [])
        return await super().__call__(request)


class OwnerViewTelegram(FakeTelegram):
    def __init__(self):
        self.bot = types.PeerUser(301)
        self.person = types.PeerUser(302)
        self.group = types.PeerChat(303)
        self.supergroup = types.PeerChannel(304)
        self.protected = True
        self.left = False
        super().__init__(
            message(4, self.bot, sender=self.bot, text="synthetic bot reply"),
            message(3, self.bot, sender=types.PeerUser(OWNER), text="synthetic outgoing", out=True),
            message(5, self.person, sender=self.person, text="synthetic direct message"),
            message(6, self.group, sender=self.person, text="synthetic group text"),
            message(7, self.supergroup, sender=self.person, text="synthetic supergroup text"),
            message(8, self.supergroup, sender=self.person, text="synthetic once", ttl_period=20),
        )

    async def get_input_entity(self, selector):
        assert selector == self.supergroup
        return types.InputPeerChannel(304, 987654321)

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetDialogsRequest):
            self.calls.append(request)
            rows = [next(row for row in self.rows if row.peer_id == peer)
                    for peer in (self.bot, self.person, self.group, self.supergroup)]
            dialogs = [
                types.Dialog(row.peer_id, row.id, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings())
                for row in rows
            ]
            return types.messages.Dialogs(dialogs, rows, [
                types.Chat(303, "Synthetic group", types.ChatPhotoEmpty(), 2, NOW, 1),
                types.Channel(304, "Synthetic supergroup", types.ChatPhotoEmpty(), NOW,
                              megagroup=True, access_hash=987654321),
            ], [
                types.User(301, bot=True, first_name="Synthetic bot", access_hash=987654321),
                types.User(302, first_name="Synthetic person", access_hash=987654321),
            ])
        if isinstance(request, functions.users.GetFullUserRequest):
            self.calls.append(request)
            return SimpleNamespace(full_user=types.UserFull(
                request.id.user_id, types.PeerSettings(), types.PeerNotifySettings(), 0,
                noforwards_peer_enabled=self.protected and request.id.user_id == 302,
            ))
        if isinstance(request, functions.messages.GetChatsRequest):
            self.calls.append(request)
            return types.messages.Chats([
                types.Chat(303, "Synthetic group", types.ChatPhotoEmpty(), 2, NOW, 1),
            ])
        if isinstance(request, functions.channels.GetChannelsRequest):
            self.calls.append(request)
            return types.messages.Chats([
                types.Channel(304, "Synthetic supergroup", types.ChatPhotoEmpty(), NOW,
                              megagroup=True, noforwards=self.protected, access_hash=987654321,
                              left=self.left),
            ])
        return await super().__call__(request)


@pytest.fixture
def group_mcp(monkeypatch):
    def configure(telegram, group_peer_id, *, legacy_worker=False):
        class SyntheticRuntime(TelethonRuntimeClient):
            def __init__(self):
                self._client = telegram

        class SyntheticWorker(RuCloudWorker):
            def __init__(self):
                self.expected_owner = OWNER

            async def _run_read(self, operation, *, passthrough=()):
                return await operation(SyntheticRuntime())

        settings = Settings(
            GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
            MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
            MCP_AUTHORIZATION_SERVER="https://auth.example.test",
            MCP_OAUTH_JWKS_URL="https://auth.example.test/.well-known/jwks.json",
            GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("q" * 43),
        )
        owner = SimpleNamespace(
            workspace_id="mark-personal", account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID],
        )

        async def authenticate(**kwargs):
            assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
            assert kwargs["authorization"] == "Bearer fixture"
            return SimpleNamespace(access_scope=owner)

        async def check_binding():
            pass

        journal = SimpleNamespace(
            for_client=lambda _: None, store=SimpleNamespace(_principal=lambda *_: "owner"),
            check_binding=check_binding, _read_worker=lambda *_: SyntheticWorker(),
        )
        config = SimpleNamespace(
            bridge_token=settings.gate_personal_product_bridge_token,
            dialog_catalog_enabled=True, ru_history_enabled=True,
            oauth_settings=lambda: None, oauth_owner_subject=None,
            key=lambda purpose: base64.urlsafe_b64encode(b"k" * 32)
            if purpose == "dialog-catalog" else b"",
            expected_provider_owner=OWNER, by_peer_id=BY, rx_bot_id=BOT,
            group_peer_id=group_peer_id,
        )
        app = FastAPI()
        app.include_router(product_bridge.router)
        app.state.personal_product = product_bridge.ProductRuntime(
            journal, config, asyncio.Event(), {},
        )
        async_client = httpx.AsyncClient
        transport = httpx.ASGITransport(app=app)

        async def bridge_response(response):
            stop = response.headers.get("X-Gate-History-Stop")
            if stop is not None:
                # A pre-change Gate must still be able to validate the bridge body.
                await response.aread()
                assert response.json()["coverage"] == "complete"
            if legacy_worker:
                response.headers.pop("X-Gate-History-Stop", None)

        monkeypatch.setattr(product, "authenticate_mcp_oauth", authenticate)
        monkeypatch.setattr(product_bridge, "authenticate_mcp_oauth", authenticate)
        monkeypatch.setattr(
            product.httpx, "AsyncClient",
            lambda **kw: async_client(
                transport=transport, event_hooks={"response": [bridge_response]}, **kw,
            ),
        )
        schemas = {
            tool["name"]: tool["outputSchema"] for tool in product.product_tools(settings)
            if tool["name"] in {DIALOGS_TOOL, COMMON_GROUPS_TOOL, HISTORY_TOOL, INBOX_TOOL,
                                ATTACHMENT_TOOL}
        }

        gate = FastAPI()
        gate.include_router(mcp_routes.router)
        gate.dependency_overrides[mcp_routes.get_settings] = lambda: settings
        gate.dependency_overrides[mcp_routes.get_db_session] = lambda: None
        gate.dependency_overrides[mcp_routes.get_telegram_client] = lambda: None

        async def call(tool, *, with_summary=False, **arguments):
            async with async_client(
                transport=httpx.ASGITransport(app=gate), base_url="https://gate.example.test",
            ) as client:
                response = await client.post(
                    "/mcp",
                    headers={"Authorization": "Bearer fixture"},
                    json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": tool, "arguments": arguments},
                    },
                )
            response.raise_for_status()
            output = response.json()["result"]
            result = output["structuredContent"]
            Draft202012Validator(schemas[tool]).validate(result)
            return (result, output["content"][0]["text"]) if with_summary else result

        return call

    return configure


@pytest.mark.anyio
async def test_mcp_group_attachment_uses_history_worker_for_unenrolled_supergroup(group_mcp):
    telegram = OwnerViewTelegram()
    telegram.protected = False
    telegram.rows.append(message(
        45, telegram.supergroup, media=types.MessageMediaDocument(
            document=types.Document(
                122, 774, b"file-reference", NOW, "application/pdf", 150_000_000, 2,
                [types.DocumentAttributeFilename("synthetic.pdf")],
            )
        )
    ))
    call = group_mcp(telegram, -GROUP)
    catalog = await call(DIALOGS_TOOL, kind="supergroup")
    selector = {"peer_ref": catalog["items"][0]["peer_ref"], "message_id": 45}
    media = await call(ATTACHMENT_TOOL, **selector)
    assert "error" not in media, media
    assert media["filename"] == "synthetic.pdf"
    assert media["size"] == 150_000_000
    assert media["download_url"].endswith("/mcp/personal/ru-group-attachment")
    telegram.protected = True
    assert (await call(ATTACHMENT_TOOL, **selector))["error"] == "group_attachment_protected_chat"


@pytest.mark.anyio
@pytest.mark.parametrize("top_id", [40, None], ids=["provider-topic", "discussion-root"])
async def test_exact_owner_card_opens_thread_while_protection_and_access_still_apply(
    group_mcp, top_id,
):
    telegram = OwnerViewTelegram()
    telegram.rows.append(message(
        45, telegram.supergroup, text="synthetic protected caption",
        media=types.MessageMediaDocument(),
        noforwards=True, post_author="synthetic protected signature", grouped_id=137,
        reply_to=types.MessageReplyHeader(reply_to_msg_id=40, reply_to_top_id=top_id),
    ))
    thread_path_link = "https://t.me/c/304/41/45?single" if top_id else (
        "https://t.me/c/304/45?single&thread=40"
    )
    open_link = "https://t.me/c/304/45?single&thread=40"
    call = group_mcp(telegram, None)

    invalid = await call(HISTORY_TOOL, message_link=thread_path_link)
    assert invalid["error"] == "invalid_arguments"
    exact, summary = await call(
        HISTORY_TOOL, message_link=thread_path_link, owner_view=True, with_summary=True,
    )
    assert exact["scanned"] == 1
    assert len(exact["items"]) == 1
    card = exact["items"][0]
    assert card["message_id"] == 45 and card["link"] == open_link
    assert card["protected"]
    assert card["text"] is card["caption"] is card["signature"] is None
    assert "Откройте точное сообщение в Telegram." in summary
    assert "защищ" in summary and "MTProto" in summary
    assert "synthetic protected" not in repr(exact)

    ref = card["message_ref"]
    for chat_protected, message_protected, suffix in [
        (True, True, "chat_and_message"), (True, False, "chat"), (False, True, "message"),
    ]:
        telegram.protected = chat_protected
        telegram.rows[-1].noforwards = message_protected
        blocked = await call(ATTACHMENT_TOOL, message_ref=ref)
        assert blocked["error"] == f"group_attachment_protected_{suffix}"
        assert "attachment_ref" not in blocked

    telegram.left = True
    denied = await call(HISTORY_TOOL, message_link=open_link, owner_view=True)
    assert denied["error"] == "history_dialog_unavailable"
    assert "items" not in denied
    denied = await call(ATTACHMENT_TOOL, message_ref=ref)
    assert denied["error"] == "group_attachment_access_denied"
    assert "attachment_ref" not in denied


@pytest.mark.anyio
async def test_mcp_person_requires_explicit_owner_view_even_after_catalog_selection(group_mcp):
    telegram = OwnerViewTelegram()
    telegram.protected = False
    outgoing = "проверка " + "я" * 4087
    telegram.rows.append(message(
        9, telegram.person, sender=types.PeerUser(OWNER), text=outgoing, out=True,
    ))
    call = group_mcp(telegram, None)
    catalog, note = await call(
        DIALOGS_TOOL, kind="person", query="Synthetic person", folder="main",
        owner_view=True, with_summary=True,
    )
    assert "MTProto" in note
    ref = catalog["items"][0]["peer_ref"]
    default, note = await call(HISTORY_TOOL, peer_ref=ref, with_summary=True)
    assert len(default["items"]) == 2 and all(m["text"] is None for m in default["items"])
    assert "MTProto" in note and "только метаданные" in note and "owner_view" in note
    selected = default["items"][0]["message_ref"]
    hidden, note = await call(HISTORY_TOOL, message_ref=selected, with_summary=True)
    assert hidden["items"][0]["text"] is None and "прочитано" not in note
    assert "owner_view" in note and "метаданные" in note
    blocked, note = await call(HISTORY_TOOL, peer_ref=ref, text="direct", with_summary=True)
    assert blocked["error"] == "history_search_requires_control_dialog"
    assert "owner_view" in note and "MTProto" in note

    first, note = await call(
        HISTORY_TOOL, peer_ref=ref, owner_view=True, page_size=1, with_summary=True,
    )
    assert first["items"][0]["text"] == outgoing
    assert first["items"][0]["direction"] == "outgoing"
    assert "MTProto" in note and outgoing not in note
    second, note = await call(HISTORY_TOOL, cursor=first["next_cursor"], with_summary=True)
    assert second["items"][0]["text"] == "synthetic direct message"
    assert second["items"][0]["direction"] == "incoming"
    assert "owner_view" not in note
    found = await call(HISTORY_TOOL, peer_ref=ref, text="direct", owner_view=True)
    assert [m["message_id"] for m in found["items"]] == [5]
    exact, note = await call(
        HISTORY_TOOL, message_ref=selected, owner_view=True, with_summary=True,
    )
    assert [m["text"] for m in exact["items"]] == [outgoing]
    assert "MTProto" in note and outgoing not in note

    telegram.protected = True
    again, note = await call(
        HISTORY_TOOL, message_ref=selected, owner_view=True, with_summary=True,
    )
    assert again["items"][0]["text"] is None
    assert "защищ" in note and "owner_view" not in note and "прочитано" not in note
    denied, note = await call(
        HISTORY_TOOL, peer_ref=ref, owner_view=True, text="direct", with_summary=True,
    )
    assert denied["error"] == "history_search_requires_control_dialog"
    assert "огранич" in note and "owner_view" not in note


@pytest.mark.anyio
async def test_mcp_caption_visibility_is_separate_from_attachment_access(group_mcp):
    telegram = OwnerViewTelegram()
    telegram.protected = False
    for mid, caption in [(9, ""), (10, "synthetic caption")]:
        telegram.rows.append(message(
            mid, telegram.supergroup, text=caption, media=types.MessageMediaDocument(
                document=types.Document(
                    mid, 774, b"file-reference", NOW, "application/pdf", 1500, 2,
                    [types.DocumentAttributeFilename("synthetic.pdf")],
                )
            ),
        ))
    call = group_mcp(telegram, None)
    first, note = await call(
        HISTORY_TOOL, peer_ref=target(telegram.supergroup, "supergroup"),
        kind="document", owner_view=True, with_summary=True, page_size=1,
    )
    assert first["items"][0]["caption"] == "synthetic caption"
    assert "метаданные" not in note and "synthetic" not in note
    last, note = await call(HISTORY_TOOL, cursor=first["next_cursor"], with_summary=True)
    assert last["items"][0]["caption"] is None
    assert "Доступ к файлу проверяется отдельно" in note and "owner_view" not in note


@pytest.mark.anyio
async def test_mcp_mixed_history_explains_redactions_without_copying_content(group_mcp):
    telegram = OwnerViewTelegram()
    telegram.protected = False
    telegram.rows.append(message(
        9, telegram.supergroup, text="private forward", fwd_from=types.MessageFwdHeader(NOW),
    ))
    call = group_mcp(telegram, None)
    ref = target(telegram.supergroup, "supergroup")
    page, note = await call(HISTORY_TOOL, peer_ref=ref, owner_view=True, with_summary=True)
    assert [i["text"] for i in page["items"]] == [None, None, "synthetic supergroup text"]
    assert "переслан" in note and "временн" in note and "owner_view" not in note
    assert "private forward" not in repr(page) + note and "synthetic" not in note
    assert "только метаданные" not in note


@pytest.mark.anyio
async def test_mcp_owner_history_preserves_default_and_protected_content(group_mcp):
    telegram = OwnerViewTelegram()
    call = group_mcp(telegram, None)

    catalog = await call(DIALOGS_TOOL, folder="main", owner_view=True)
    refs = {item["kind"]: item["peer_ref"] for item in catalog["items"]}
    bot = refs["bot"]
    assert catalog["items"][0]["display_name"] == "Synthetic bot"
    assert catalog["items"][0]["latest_is_outgoing"] is False
    outgoing = await call(HISTORY_TOOL, peer_ref=bot, direction="outgoing", count=1)
    assert outgoing["items"][0]["message_id"] == 3
    default = await call(HISTORY_TOOL, peer_ref=bot)
    assert [m["text"] for m in default["items"]] == [None, None]
    history = await call(HISTORY_TOOL, peer_ref=bot, owner_view=True, page_size=1)
    assert history["items"][0]["text"] == "synthetic bot reply"
    assert history["items"][0]["author"] == "bot"
    assert history["items"][0]["direction"] == "incoming"
    remaining = await call(HISTORY_TOOL, cursor=history["next_cursor"])
    assert remaining["items"][0]["text"] == "synthetic outgoing"
    assert remaining["items"][0]["direction"] == "outgoing"
    exact = await call(
        HISTORY_TOOL, message_ref=history["items"][0]["message_ref"], owner_view=True,
    )
    assert exact["items"][0]["text"] == "synthetic bot reply"

    ordinary = await call(HISTORY_TOOL, peer_ref=refs["group"], owner_view=True)
    assert ordinary["items"][0]["text"] == "synthetic group text"
    web_link = "https://web.telegram.org/k/#-303?message=6"
    assert ordinary["items"][0]["link"] == web_link
    exact = await call(HISTORY_TOOL, message_link=web_link, owner_view=True)
    assert exact["items"][0]["message_id"] == 6
    for kind in ("person", "supergroup"):
        page = await call(HISTORY_TOOL, peer_ref=refs[kind], owner_view=True)
        assert all(m["text"] is None and m["protected"] for m in page["items"])

    telegram.protected = False
    person = await call(HISTORY_TOOL, peer_ref=refs["person"], owner_view=True)
    assert person["items"][0]["text"] == "synthetic direct message"
    group = await call(
        HISTORY_TOOL, peer_ref=refs["supergroup"], owner_view=True,
    )
    assert group["items"][0]["protected"] and group["items"][0]["text"] is None
    assert group["items"][0]["link"] is None
    assert group["items"][1]["text"] == "synthetic supergroup text"


@pytest.mark.anyio
@pytest.mark.parametrize("mode,error", [
    ("before", None),
    ("renamed", None),
    ("lookalike", None),
    ("changed", "group_membership_changed"),
    ("unavailable", "history_dialog_unavailable"),
    ("migrated", "group_peer_migrated"),
    ("missing", None),
    ("legacy", None),
])
async def test_mcp_group_text_scope_and_public_projections(group_mcp, mode, error):
    telegram = CatalogTelegram(mode)
    call = group_mcp(telegram, None if mode == "missing" else -GROUP)
    chat_id = telegram.other_group if mode == "lookalike" else GROUP
    chat_index = int(chat_id == GROUP)
    permitted = mode in {"before", "renamed", "legacy"}
    label = CONTROL_GROUP_TITLE if permitted else None
    catalog = await call(DIALOGS_TOOL, folder="main", query=CONTROL_GROUP_TITLE)
    assert len(catalog["items"]) == 2
    assert catalog["items"][0]["label"] is None
    assert catalog["items"][chat_index]["label"] == label
    directory = await call(COMMON_GROUPS_TOOL, peer_ref=target(types.PeerUser(BY), "person"))
    assert directory["items"][chat_index]["label"] == label
    assert directory["items"][0]["label"] is None

    peer_ref = catalog["items"][chat_index]["peer_ref"]
    if mode in {"legacy", "lookalike", "missing", "changed", "unavailable", "migrated"}:
        # A signed v1 reference minted before the exact-peer policy takes effect.
        peer_ref = target(types.PeerChat(chat_id), "group", CONTROL_GROUP_TITLE, old_ref=True)
    selected = await call(DIALOGS_TOOL, peer_ref=peer_ref)
    assert selected["items"] == [{
        "peer_ref": peer_ref, "kind": "group", "folder": "main", "label": label,
    }]

    original_message_ref = tokens().encode({
        "purpose": "ru-history-message-v1", "id": 2,
        "target": [-chat_id, {"kind": "group", "folder": "main", "label": CONTROL_GROUP_TITLE},
                   None],
    })
    first_message_read = len(telegram.calls)
    history = await call(HISTORY_TOOL, peer_ref=peer_ref)
    exact = await call(HISTORY_TOOL, message_ref=original_message_ref)
    incoming = await call(INBOX_TOOL, peer_ref=peer_ref, **{
        "from": (NOW - timedelta(minutes=1)).isoformat(),
        "until": (NOW + timedelta(minutes=1)).isoformat(),
    })
    assert incoming["sources"][0]["chat"]["label"] == label
    assert all(
        req.chat_id == GROUP for req in telegram.calls
        if isinstance(req, functions.messages.GetFullChatRequest)
    )
    if error:
        assert history["error"] == exact["error"] == error
        assert incoming["state"] == "no_access" and not incoming["items"]
        assert incoming["sources"][0]["reason"] == error
        assert all(isinstance(req, functions.messages.GetFullChatRequest)
                   for req in telegram.calls[first_message_read:])
        return

    for page, ids in ((history, [2, 1]), (exact, [2]), (incoming, [2, 1])):
        assert [item["message_id"] for item in page["items"]] == ids
        assert all(item["chat"]["label"] == label for item in page["items"])
        assert [item["text"] for item in page["items"]] == [
            f"synthetic-{chat_id}-{msg}" if permitted else None for msg in ids
        ]
    if not permitted:
        assert not any(isinstance(req, functions.messages.GetFullChatRequest)
                       for req in telegram.calls[first_message_read:])


@pytest.mark.anyio
async def test_mcp_cursor_rechecks_group_membership_between_pages(group_mcp):
    telegram = CatalogTelegram("before")
    call = group_mcp(telegram, -GROUP)
    catalog = await call(DIALOGS_TOOL, folder="main", page_size=1)
    assert catalog["items"][0]["label"] is None and catalog["next_cursor"]
    assert catalog["catalog_rpc_count"] == 1
    ref = target(types.PeerChat(GROUP), "group", CONTROL_GROUP_TITLE, old_ref=True)
    history = await call(HISTORY_TOOL, peer_ref=ref, page_size=1)
    incoming = await call(INBOX_TOOL, peer_ref=ref, page_size=1, **{
        "from": (NOW - timedelta(minutes=1)).isoformat(),
        "until": (NOW + timedelta(minutes=1)).isoformat(),
    })
    assert all(page["items"][0]["text"] for page in (history, incoming))

    telegram.only_owners = False
    continued = await call(DIALOGS_TOOL, cursor=catalog["next_cursor"])
    assert continued["items"][0]["label"] is None and continued["catalog_rpc_count"] == 1
    denied = await call(HISTORY_TOOL, cursor=history["next_cursor"])
    assert denied["error"] == "group_membership_changed"
    denied = await call(INBOX_TOOL, cursor=incoming["next_cursor"])
    assert denied["state"] == "no_access" and not denied["items"]
    assert denied["sources"][0]["chat"]["label"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_worker", [False, True])
async def test_mcp_history_count_and_verified_range(group_mcp, legacy_worker):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(
        message(i, peer, date=NOW + timedelta(minutes=i), out=True) for i in range(1, 5)
    ))
    call = group_mcp(telegram, None, legacy_worker=legacy_worker)
    ref = target(peer, "saved")
    one, summary = await call(HISTORY_TOOL, with_summary=True, peer_ref=ref, count=1)
    assert [item["message_id"] for item in one["items"]] == [4]
    assert one["state"] == "ok"
    assert one["coverage"] == ("unverified" if legacy_worker else "count_limit")
    assert one["next_cursor"] is None
    assert "Выдано запрошенное число сообщений — 1." in summary

    bounded, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=ref, count=5,
        **{"from": (NOW + timedelta(minutes=2)).isoformat(),
           "until": (NOW + timedelta(minutes=4)).isoformat()},
    )
    assert [item["message_id"] for item in bounded["items"]] == [3, 2]
    assert bounded["state"] == "ok" and bounded["coverage"] == "complete"
    assert bounded["next_cursor"] is None
    assert "Выбранный диапазон проверен полностью." in summary

    tied, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=ref, count=2,
        **{"from": (NOW + timedelta(minutes=2)).isoformat(),
           "until": (NOW + timedelta(minutes=4)).isoformat()},
    )
    assert [item["message_id"] for item in tied["items"]] == [3, 2]
    assert tied["coverage"] == ("unverified" if legacy_worker else "complete")
    assert tied["next_cursor"] is None

    empty, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=ref, text="no such fixture",
    )
    assert empty["state"] == "empty" and empty["coverage"] == "complete"
    assert not empty["items"] and empty["next_cursor"] is None
    assert "В выбранном диапазоне совпадений нет." in summary

    telegram.calls.clear()
    exact, summary = await call(
        HISTORY_TOOL, with_summary=True, message_ref=one["items"][0]["message_ref"],
    )
    assert exact["coverage"] == "complete" and exact["applied"] == {}
    assert exact["next_cursor"] is None
    original, = one["items"]
    selected, = exact["items"]
    for field in ("message_id", "chat", "sent_at", "author", "text"):
        assert selected[field] == original[field]
    assert "Точное сообщение найдено." in summary and "MTProto" in summary
    assert len(telegram.calls) == 1 and telegram.calls[0][1] == 4


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_worker", [False, True])
async def test_mcp_history_continues_pre_change_cursor(group_mcp, legacy_worker):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(message(i, peer, out=True) for i in range(1, 6)))
    call = group_mcp(telegram, None, legacy_worker=legacy_worker)
    # The pre-change v1 cursor stores the original limit and the number already emitted.
    cursor = tokens().encode({
        "purpose": "ru-history-page-v1", "at": int(datetime.now(UTC).timestamp()),
        "targets": [[OWNER, {"kind": "saved", "folder": "main", "label": None}, None]],
        "positions": [[4, 4, False]], "scanned": 1, "emitted": 1, "size": 1,
        "filter": {"order": "newest_first", "count": 3},
    })
    continued, summary = await call(HISTORY_TOOL, with_summary=True, cursor=cursor)
    assert [item["message_id"] for item in continued["items"]] == [3]
    assert continued["coverage"] == "more" and continued["next_cursor"]
    assert "Доступно продолжение" in summary
    last, summary = await call(
        HISTORY_TOOL, with_summary=True, cursor=continued["next_cursor"],
    )
    assert [item["message_id"] for item in last["items"]] == [2]
    assert last["state"] == "ok" and last["next_cursor"] is None
    assert last["coverage"] == ("unverified" if legacy_worker else "count_limit")
    assert "Выбранный диапазон проверен полностью." not in summary
    if not legacy_worker:
        assert "Выдано запрошенное число сообщений — 3." in summary


@pytest.mark.anyio
async def test_mcp_history_reports_scan_limit_without_claiming_an_empty_range(group_mcp):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(message(i, peer, out=True) for i in range(1, 402)))
    call = group_mcp(telegram, None)
    page, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=target(peer, "saved"), text="missing",
    )
    for _ in range(7):
        assert page["coverage"] == "more" and page["next_cursor"]
        page, summary = await call(HISTORY_TOOL, with_summary=True, cursor=page["next_cursor"])
    assert page["state"] == "partial" and page["coverage"] == "scan_limit"
    assert page["scanned"] == 400 and not page["items"] and page["next_cursor"] is None
    assert "Достигнут технический предел проверки" in summary


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_worker", [False, True])
async def test_mcp_history_empty_continuation_does_not_discard_earlier_matches(
    group_mcp, legacy_worker,
):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(
        message(2, peer, out=True, text="needle"),
        message(1, peer, out=True, text="haystack"),
    )
    call = group_mcp(telegram, None, legacy_worker=legacy_worker)
    first = await call(
        HISTORY_TOOL, peer_ref=target(peer, "saved"), text="needle", page_size=1,
    )
    assert [item["message_id"] for item in first["items"]] == [2]
    assert first["next_cursor"]
    last, summary = await call(HISTORY_TOOL, with_summary=True, cursor=first["next_cursor"])
    assert last["state"] == "empty" and last["coverage"] == "complete"
    assert not last["items"] and last["next_cursor"] is None
    assert "В оставшейся части диапазона совпадений нет." in summary


@pytest.mark.anyio
@pytest.mark.parametrize("matched_at", [401, 801, 1201])
async def test_resumable_search_preserves_visibility_and_window(group_mcp, matched_at):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(
        message(i, peer, out=True, text="needle" if i in (1, matched_at) else "other",
                noforwards=i == matched_at)
        for i in range(1, matched_at + 1)
    ))
    call = group_mcp(telegram, None)
    page, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=target(peer, "saved"), text="needle",
        owner_view=True, continue_scan=True,
    )
    for total in range(50, matched_at, 50):
        assert page["scanned_total"] == total and page["text_coverage"] == "limited"
        assert not page["items"] and "совпадений нет" not in summary
        if total % 400 == 0:
            assert page["coverage"] == "scan_limit" and page["next_cursor"] is None
            cursor = page["resume_cursor"]
            assert "resume_cursor" in summary
            with pytest.raises(CommandRuntimeError, match="history_cursor_invalid"):
                await inbox(telegram, cursor=cursor)
            with pytest.raises(ValidationError):
                await read(telegram, cursor=cursor, continue_scan=True)
        else:
            assert "resume_cursor" not in page
            cursor = page["next_cursor"]
        page, summary = await call(HISTORY_TOOL, with_summary=True, cursor=cursor, page_size=2)
    assert page["coverage"] == "complete" and page["text_coverage"] == "limited"
    assert page["scanned_total"] == matched_at and page["scanned"] == 1
    assert [r["message_id"] for r in page["items"]] == [1]
    assert "скрыта" in summary


@pytest.mark.anyio
@pytest.mark.parametrize(("text", "hidden", "direction", "expected"), [
    ("hidden-only", True, "outgoing", "limited"),
    ("hidden-only", True, "incoming", "full"),
    ("a" * 4096 + "hidden-only", False, "outgoing", "limited"),
    ("other", False, "outgoing", "full"),
])
async def test_visibility_uses_only_projected_eligible_text(
    group_mcp, text, hidden, direction, expected,
):
    peer = types.PeerUser(OWNER)
    call = group_mcp(FakeTelegram(message(1, peer, out=True, text=text, noforwards=hidden)), None)
    page, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=target(peer, "saved"), text="hidden-only",
        owner_view=True, direction=direction,
    )
    assert page["text_coverage"] == expected and not page["items"]
    assert ("совпадений нет" in summary) == (expected == "full")


@pytest.mark.anyio
async def test_inbox_resume_keeps_count_and_source():
    peer = types.PeerUser(BY)
    telegram = FakeTelegram(*(message(i, peer, out=i > 2) for i in range(1, 403)))
    page = await inbox(
        telegram, peer_ref=target(peer, "person"), continue_scan=True, count=1,
        from_at=NOW - timedelta(seconds=1), until=NOW + timedelta(seconds=1),
    )
    start = page.snapshot_at
    for _ in range(7):
        page = await inbox(telegram, cursor=page.next_cursor)
    assert page.resume_cursor and not page.next_cursor
    last = await inbox(telegram, cursor=page.resume_cursor)
    assert last.scanned_total == 401 and last.snapshot_at == start
    assert last.coverage == "count_limit" and last.matched == 1
    assert not last.next_cursor and not last.resume_cursor


def test_window_compatibility_and_defaults():
    from app.personal_telegram.mtproto_contract import search_arguments

    for op in ("dialogs", "messages", "inbox"):
        assert search_arguments(op, {}, None) == {}
        assert search_arguments(op, {}, "2") == {"continue_scan": True}
        for payload in ({"cursor": "cursor"}, {"continue_scan": False}):
            assert search_arguments(op, payload, "2") == payload
    for op, payload in (("messages", {"message_ref": "x"}), ("dialogs", {"peer_ref": "x"}),
                        ("saved", {})):
        assert search_arguments(op, payload, "2") == payload


@pytest.mark.anyio
async def test_search_evidence_hidden_match_indistinguishable_across_windows(group_mcp):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(
        message(i, peer, out=True, text="other", noforwards=i == 401)
        for i in range(1, 402)
    ))
    call = group_mcp(telegram, None)
    reference = target(peer, "saved")
    observations = []
    for hidden in ("needle", "absent"):
        telegram.rows[-1].message = hidden
        page, summary = await call(
            HISTORY_TOOL, with_summary=True, peer_ref=reference, text="needle",
            owner_view=True, continue_scan=True,
        )
        chain = []
        for total in (*range(50, 401, 50), 401):
            assert not page["items"] and page["text_coverage"] == "limited"
            assert page["scanned_total"] == total
            assert "совпадений нет" not in summary and "скрыта" in summary
            # The opaque capabilities are freshly encrypted on each call.
            cursor = page.pop("resume_cursor", None) or page.pop("next_cursor", None)
            assert bool(cursor) == (total != 401)
            chain.append((page, summary))
            if cursor:
                page, summary = await call(HISTORY_TOOL, with_summary=True, cursor=cursor)
        assert page["coverage"] == "complete"
        observations.append(chain)
    assert observations[0] == observations[1]
    assert len(telegram.calls) == 20


@pytest.mark.anyio
async def test_search_evidence_empty_caption_is_visible_without_downloading(group_mcp):
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(message(
        1, peer, out=True, text="", media=types.MessageMediaPhoto(photo=types.PhotoEmpty(1)),
    ))
    call = group_mcp(telegram, None)
    ref = target(peer, "saved")
    page, summary = await call(
        HISTORY_TOOL, with_summary=True, peer_ref=ref, text="needle", owner_view=True,
    )
    assert page["text_coverage"] == "full" and "совпадений нет" in summary
    unfiltered = await call(HISTORY_TOOL, peer_ref=ref, owner_view=True)
    assert unfiltered["text_coverage"] == "not_requested"
    assert [item["message_id"] for item in unfiltered["items"]] == [1]
    assert len(telegram.calls) == 4


@pytest.mark.anyio
@pytest.mark.parametrize("streams", [1, 2, 3])
@pytest.mark.parametrize("order", ["oldest_first", "newest_first"])
async def test_search_evidence_merge_with_gaps_and_insertions(streams, order):
    saved, by, group = types.PeerUser(OWNER), types.PeerUser(BY), types.PeerChat(GROUP)
    peers = [saved, by, group][:streams]
    refs = [
        target(saved, "saved", SAVED_LABEL), target(by, "person", BY_LABEL),
        target(group, "group", CONTROL_GROUP_TITLE),
    ][:streams]
    selection = {"peer_refs": refs} if streams > 1 else {"peer_ref": refs[0]}
    n = 408 // streams
    telegram = FakeTelegram(*(
        message(i, peer, sender=by, date=NOW + timedelta(seconds=i // 3),
                text="needle" if i in (1, 2, n // 2, n - 1, n) else "other")
        for peer in peers for i in range(1, n + 1)
    ))
    page = await read(
        telegram, **selection, text="needle", order=order, continue_scan=True, page_size=1,
    )
    telegram.rows = [row for row in telegram.rows if not (
        row.peer_id == saved and row.id == n // 2
    )]
    expected = sorted(
        ((row.date, utils.get_peer_id(row.peer_id), row.id)
         for row in telegram.rows if row.message == "needle"),
        reverse=order == "newest_first",
    )
    telegram.rows.append(message(
        n + 1, saved, sender=by, date=NOW + timedelta(seconds=n), text="needle",
    ))
    kinds = {"saved": OWNER, "person": BY, "group": -GROUP}
    found = []
    resumes = 0
    calls = 0
    for _ in range(40):
        calls += page.history_rpc_count
        found.extend((i.sent_at, kinds[i.chat.kind], i.message_id) for i in page.items)
        if page.resume_cursor:
            resumes += 1
            assert page.scanned_total == 400
        cursor = page.next_cursor or page.resume_cursor
        if not cursor:
            break
        page = await read(telegram, cursor=cursor, page_size=2)
    assert page.coverage == "complete" and page.scanned_total == 407
    assert resumes == 1 and calls == len(telegram.calls)
    assert found == expected and len(found) == len(set(found))


@pytest.mark.anyio
@pytest.mark.parametrize("order", ["oldest_first", "newest_first"])
async def test_search_evidence_moscow_midnight_and_exact_reopen(group_mcp, order):
    peer = types.PeerUser(OWNER)
    midnight = datetime.fromisoformat("2026-11-30T00:00:00+03:00")
    second = timedelta(seconds=1)
    telegram = FakeTelegram(*(
        message(i, peer, out=True, date=(midnight + delta * second).astimezone(UTC),
                text="needle", edit_date=midnight + second if i == 3 else None)
        for i, delta in [(1, -2), (2, -1), (3, 0), (5, 0), (6, 1)]
    ))
    call = group_mcp(telegram, None)
    page = await call(
        HISTORY_TOOL, peer_ref=target(peer, "saved"), text="needle", order=order,
        **{"from": (midnight - second).isoformat(), "until": (midnight + second).isoformat()},
    )
    expected = [2, 3, 5] if order == "oldest_first" else [5, 3, 2]
    assert [item["message_id"] for item in page["items"]] == expected
    assert page["coverage"] == "complete" and page["text_coverage"] == "full"
    edited = page["items"][1]
    assert datetime.fromisoformat(edited["sent_at"]) == midnight
    assert datetime.fromisoformat(edited["edited_at"]) == midnight + second
    reopened = await call(HISTORY_TOOL, message_ref=edited["message_ref"])
    assert [item["message_id"] for item in reopened["items"]] == [3]
    assert len(telegram.calls) == (4 if order == "oldest_first" else 3)
    assert telegram.calls[-1][1] == 3


@pytest.mark.anyio
@pytest.mark.parametrize(("size", "resumes", "rpc"), [(400, 0, 9), (401, 1, 10), (801, 2, 18)])
async def test_search_evidence_earliest_unicode_once_per_snapshot(size, resumes, rpc):
    phrase = "Я𝄞" * 80
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(*(
        message(i, peer, out=True, text=phrase if i == 1 else "other")
        for i in range(1, size + 1)
    ))
    page = await read(telegram, peer_ref=target(peer, "saved"), text=phrase, continue_scan=True)
    found = []
    windows = 0
    for _ in range(18):
        found.extend(item.message_id for item in page.items)
        cursor = page.resume_cursor or page.next_cursor
        if not cursor:
            break
        assert phrase not in cursor
        if page.resume_cursor:
            windows += 1
        page = await read(telegram, cursor=cursor)
    assert page.coverage == "complete" and page.scanned_total == size
    assert found == [1] and windows == resumes and len(telegram.calls) == rpc


@pytest.mark.anyio
async def test_search_evidence_expired_damaged_and_nonprogressing_cursor():
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(message(1, peer, out=True), message(2, peer, out=True))
    page = await read(telegram, peer_ref=target(peer, "saved"), continue_scan=True, page_size=1)
    cursor = page.next_cursor
    expired = tokens().decode(cursor)
    expired["at"] = 0
    for bad in (tokens().encode(expired), "!" + cursor[1:]):
        with pytest.raises(CommandRuntimeError, match="history_cursor_invalid_or_expired"):
            await read(telegram, cursor=bad)
    assert len(telegram.calls) == 2

    async def stalled(request):
        assert request.offset_id == 2
        return types.messages.MessagesSlice(2, [message(2, peer, out=True)], [], [], [])

    with pytest.raises(CommandRuntimeError, match="history_provider_order_invalid"):
        await read(stalled, cursor=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize("inclusive", [True, False])
@pytest.mark.parametrize("order", ["oldest_first", "newest_first"])
@pytest.mark.parametrize("fraction", [0, 1])
async def test_history_inclusive_second_survives_provider_offset_and_pagination(
    inclusive, order, fraction,
):
    class DateSource(FakeTelegram):
        async def __call__(self, request):
            if inclusive and getattr(request, "offset_date", None):
                request.offset_date += timedelta(microseconds=1)
            return await super().__call__(request)

    saved = types.PeerUser(OWNER)
    source = DateSource(*(
        message(i, saved, out=True, date=NOW + timedelta(seconds=second))
        for i, second in enumerate([-1, 0, 0, 1, 61], start=1)
    ))
    start = NOW + timedelta(microseconds=fraction)
    page = await read(
        source, peer_ref=target(saved, "saved"), order=order, page_size=1,
        **{"from": start}, until=NOW + timedelta(seconds=61),
    )
    seen = []
    calls = 0
    for _ in range(8):
        seen.extend(item.message_id for item in page.items)
        calls += page.history_rpc_count
        if not page.next_cursor:
            break
        page = await read(source, cursor=page.next_cursor)
    expected = [4] if fraction else [2, 3, 4]
    assert seen == (expected if order == "oldest_first" else expected[::-1])
    assert page.coverage == "complete" and not page.next_cursor
    assert calls == len(source.calls)


@pytest.mark.anyio
async def test_history_unstable_date_anchor_never_claims_complete():
    class IgnoredDate(FakeTelegram):
        async def __call__(self, request):
            if getattr(request, "offset_date", None):
                request.offset_date = None
            return await super().__call__(request)

    saved = types.PeerUser(OWNER)
    source = IgnoredDate(message(1, saved, out=True, date=NOW))
    with pytest.raises(CommandRuntimeError, match="history_provider_order_invalid"):
        await read(
            source, peer_ref=target(saved, "saved"), order="oldest_first", **{"from": NOW},
        )
    assert len(source.calls) == 3
