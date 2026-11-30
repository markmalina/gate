"""Stage 2 reads on real Telethon TL shapes without provider calls."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import BY_LABEL, CONTROL_GROUP_TITLE, SAVED_LABEL
from app.personal_telegram.ru_history import HISTORY_TOOL, HistoryQuery, read_ru_history
from app.personal_telegram.rx_operations import RxTokens
from jsonschema import Draft202012Validator
from pydantic import SecretStr, ValidationError
from telethon import utils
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
    )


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
async def test_gate_advertises_owner_read_scope_and_forwards_only_cursor(monkeypatch):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("f" * 43),
    )
    enabled = {tool["name"]: tool for tool in product.product_tools(settings)}
    assert enabled[HISTORY_TOOL]["annotations"]["readOnlyHint"]
    validator = Draft202012Validator(enabled[HISTORY_TOOL]["outputSchema"])
    reply = {
        "state": "empty", "coverage": "complete", "items": [], "next_cursor": None,
        "scanned": 0, "history_rpc_count": 1, "applied": {},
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
            calls.append((url, kwargs["json"]))
            return product.httpx.Response(
                200, json=reply, request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    result = await product.dialog_product_call(
        settings, 1, HISTORY_TOOL, {"cursor": "opaque"}, "Bearer fixture",
    )
    validator.validate(result["result"]["structuredContent"])
    assert calls == [(product.BRIDGE_ORIGIN + "/gate-m/personal/ru-messages",
                      {"tool": HISTORY_TOOL, "arguments": {"cursor": "opaque"}})]
    assert scopes == [product.PRODUCT_OWNER_SCOPE]
    owner.account_ids.clear()
    result = await product.dialog_product_call(
        settings, 2, HISTORY_TOOL, {"cursor": "opaque"}, "Bearer fixture",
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
async def test_ru_bridge_uses_same_owner_bound_reference_and_checks_both_credentials(monkeypatch):
    import asyncio
    import base64

    import httpx
    from app.personal_telegram import product_bridge
    from app.personal_telegram.ru_history import HISTORY_PATH
    from fastapi import FastAPI

    calls = []
    peer = types.PeerUser(OWNER)
    telegram = FakeTelegram(message(9, peer, out=True))

    async def authorize(**kwargs):
        calls.append("oauth")
        assert kwargs["authorization"] == "Bearer fixture"
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace()

    async def check_binding():
        calls.append("binding")

    async def read_once(query, codec, *, by_id, bot_id):
        return await read_ru_history(
            telegram, query, codec, owner_id=OWNER, by_id=by_id, bot_id=bot_id,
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
        rx_bot_id=BOT,
    )
    monkeypatch.setattr(product_bridge, "authenticate_mcp_oauth", authorize)
    app = FastAPI()
    app.include_router(product_bridge.router)
    app.state.personal_product = product_bridge.ProductRuntime(
        journal, config, asyncio.Event(), {},
    )
    args = {"tool": HISTORY_TOOL, "arguments": {"peer_ref": target(peer, "saved")}}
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
