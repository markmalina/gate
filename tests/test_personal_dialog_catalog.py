"""Provider-free exact dialog catalog and owner-scope checks."""

from datetime import UTC, datetime
from random import Random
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
    _continuation,
    _save_unmatched,
    _seal,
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
async def test_owner_catalog_returns_names_and_latest_direction_across_folders():
    first = [
        row(types.PeerUser(301), 20), row(types.PeerUser(302), 19),
        row(types.PeerChat(303), 18), row(types.PeerChannel(304), 17),
    ]
    archive = [row(types.PeerUser(305), 16)]
    messages = [msg(entry) for entry in first]
    messages[0].out = True
    telegram = Telegram(
        types.messages.Dialogs(first, messages, [
            group(303, "Synthetic group"), channel(304, megagroup=True),
        ], [
            types.User(301, bot=True, first_name="Synthetic bot", username="SyntheticBot"),
            types.User(302, first_name="Synthetic person", phone="123456"),
        ]),
        types.messages.Dialogs(
            archive, list(map(msg, archive)), [],
            [types.User(305, bot=True, first_name="Archived bot")],
        ),
    )
    page = await read(telegram, owner_view=True)
    items = page.model_dump()["items"]
    assert [item["display_name"] for item in items] == [
        "Synthetic bot", "Synthetic person", "Synthetic group", "Synthetic name",
    ]
    assert items[0]["username"] == "SyntheticBot"
    assert items[0]["latest_is_outgoing"] is True
    assert items[1]["latest_is_outgoing"] is False
    assert items[0]["last_activity_at"] == NOW
    assert "private preview" not in page.model_dump_json()
    assert "123456" not in page.model_dump_json()
    assert page.catalog_rpc_count == 1
    archived = await read(telegram, cursor=page.next_cursor)
    assert archived.coverage == "complete"
    assert archived.items[0].folder == "archive"
    assert archived.model_dump()["items"][0]["display_name"] == "Archived bot"
    reference = items[0]["peer_ref"]
    selected = await read(telegram, peer_ref=reference, owner_view=True)
    assert selected.model_dump()["items"][0] == items[0]
    redacted = await read(telegram, peer_ref=reference)
    assert "display_name" not in redacted.model_dump()["items"][0]


@pytest.mark.anyio
async def test_owner_catalog_keeps_the_400_dialog_budget_and_bounded_cursors():
    pages = []
    for offset in range(0, 400, 50):
        users = [
            types.User(
                100_000_000_000 + i, bot=True,
                first_name='"' * 40 + '😀' * 24,
                username=f"synthetic_{i:03d}_test_bot", access_hash=987654321,
            )
            for i in range(offset, offset + 50)
        ]
        dialogs = [row(types.PeerUser(user.id), 1000 - i) for i, user in enumerate(users, offset)]
        pages.append(types.messages.DialogsSlice(405, dialogs, list(map(msg, dialogs)), [], users))
    telegram = Telegram(*pages)
    page = await read(telegram, kind="bot", owner_view=True, page_size=1)
    displayed = len(page.items)
    while page.next_cursor is not None:
        assert len(page.next_cursor) <= 32000
        page = await read(telegram, cursor=page.next_cursor, page_size=20)
        displayed += len(page.items)
    assert displayed == page.scanned == 400
    assert page.coverage == "scan_limit"
    assert [request.limit for request in telegram.requests] == [50] * 8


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

    reply.update(coverage="more", next_cursor=cursor, scanned_total=102)
    result = await product.dialog_product_call(
        settings, 4, DIALOGS_TOOL, {"cursor": cursor}, "Bearer fixture",
    )
    summary = result["result"]["content"][0]["text"]
    assert "На этой странице результатов нет." in summary and "102" in summary

    owner.workspace_id = "foreign"
    result = await product.dialog_product_call(settings, 5, DIALOGS_TOOL, {}, "Bearer fixture")
    assert result["result"]["structuredContent"]["error"] == "ru_scope_denied"
    assert len(calls) == 4


def catalog_segment(offset, size, total, match, *, final=False):
    users = [
        types.User(20000 + i, bot=True, first_name="needle" if i == match else "other",
                   access_hash=10000 + i)
        for i in range(offset, offset + size)
    ]
    rows = [row(types.PeerUser(user.id), 9000 - i) for i, user in enumerate(users, offset)]
    args = (rows, list(map(msg, rows)), [], users)
    return types.messages.Dialogs(*args) if final else types.messages.DialogsSlice(total, *args)


@pytest.mark.anyio
@pytest.mark.parametrize("archive", [True, False])
async def test_resume_across_dialog_window(archive):
    total = 400 if archive else 405
    telegram = Telegram(*(
        catalog_segment(i, 50, total, -1, final=archive and i == 350)
        for i in range(0, 400, 50)
    ), catalog_segment(400, 1 if archive else 5, total, 400 if archive else 404, final=True))
    page = await read(telegram, continue_scan=True, query="needle",
                      folder="all" if archive else "main", owner_view=True)
    for _ in range(7):
        assert not page.items and page.next_cursor
        page = await read(telegram, cursor=page.next_cursor)
    assert page.scanned_total == 400 and page.coverage == "scan_limit"
    assert page.resume_cursor and not page.next_cursor
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid"):
        await read(telegram, cursor=page.resume_cursor, owner_view=False)
    result = await read(telegram, cursor=page.resume_cursor)
    assert len(result.items) == 1 and result.coverage == "complete"
    assert result.scanned_total == (401 if archive else 405)
    assert telegram.requests[-1].folder_id == int(archive)
    assert telegram.requests[-1].offset_id == (0 if archive else 8601)


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
async def test_short_dialog_slice_repeated_anchor_is_not_complete(extended):
    segment = catalog_segment(0, 3, 5, -1)
    telegram = Telegram(segment, segment)
    page = await read(telegram, continue_scan=extended, folder="main")
    assert page.next_cursor and page.coverage == "more"
    page = await read(telegram, cursor=page.next_cursor)
    assert page.coverage == "telegram_changed" and not page.items and not page.next_cursor


@pytest.mark.anyio
@pytest.mark.parametrize("sliced", [False, True])
async def test_extra_pinned_rows_use_last_consumed_anchor(sliced):
    first = catalog_segment(0, 53, 53, 52, final=not sliced)
    for dialog in first.dialogs[:3]:
        dialog.pinned = True
    second = catalog_segment(50, 3, 53, 52, final=True)
    telegram = Telegram(first, second)
    page = await read(telegram, continue_scan=True, query="needle", folder="main", owner_view=True)
    assert page.coverage == "more" and page.next_cursor and page.scanned_total == 50
    result = await read(telegram, cursor=page.next_cursor)
    assert len(result.items) == 1 and result.coverage == "complete"
    assert result.scanned_total == 53 and telegram.requests[-1].offset_id == 8951
    assert telegram.requests[-1].exclude_pinned


@pytest.mark.anyio
async def test_oversize_with_pins_outside_the_window_is_explicitly_partial():
    first = catalog_segment(0, 51, 51, 50)
    first.dialogs[-1].pinned = True
    page = await read(Telegram(first), continue_scan=True, folder="main", query="needle")
    assert page.coverage == "telegram_changed" and not page.next_cursor


@pytest.mark.anyio
@pytest.mark.parametrize("size", [399, 400, 401, 405, 800, 801, 1000])
@pytest.mark.parametrize("page_size", [1, 10, 20])
async def test_large_catalog_windows_exactly_once(size, page_size):
    pages = []
    pos = 0
    while pos < size:
        batch = min(50 if pos < 400 else 20, size - pos)
        pages.append(catalog_segment(pos, batch, size, size - 1, final=pos + batch == size))
        pos += batch
    pages.append(catalog_segment(size, 1, 1, size, final=True))
    telegram = Telegram(*pages)
    page = await read(telegram, folder="all", query="needle", owner_view=True,
                      continue_scan=True, page_size=page_size)
    found = []
    total = 0
    while True:
        assert page.catalog_rpc_count <= 1 and total <= page.scanned_total <= total + 50
        total = page.scanned_total
        assert not (page.resume_cursor and page.next_cursor)
        found.extend(item.folder for item in page.items)
        cursor = page.resume_cursor or page.next_cursor
        if not cursor:
            break
        assert len(cursor) <= 32000
        page = await read(telegram, cursor=cursor, page_size=page_size)
    assert page.coverage == "complete" and total == size + 1
    assert found == ["main", "archive"] and len(telegram.requests) == len(pages)


@pytest.mark.anyio
@pytest.mark.parametrize("anomaly", ["missing", "moved", "wrong_folder", "unpinned", "none"])
async def test_catalog_cross_folder_identity_and_mutation(anomaly):
    main = catalog_segment(0, 0, 0, -1, final=True)
    if anomaly in ("moved", "unpinned"):
        main = catalog_segment(0, 1, 1, 0, final=True)
        main.dialogs[0].pinned = anomaly == "unpinned"
    archive = catalog_segment(0, 3, 3, 0, final=True)
    for user in archive.users:
        user.first_name = "needle"
    for entry in archive.dialogs:
        entry.folder_id = 1
    if anomaly == "missing":
        archive.users.pop(0)
    if anomaly == "wrong_folder":
        archive.dialogs[0].folder_id = 0
    telegram = Telegram(main, archive)
    page = await read(telegram, folder="all", query="needle", owner_view=True,
                      continue_scan=True, page_size=1)
    result = []
    calls = []
    while True:
        calls.append(page.catalog_rpc_count)
        for card in page.items:
            result.append((tokens().decode(card.peer_ref)["peer"], card.folder))
        if not page.next_cursor:
            break
        assert len(calls) < 5
        page = await read(telegram, cursor=page.next_cursor, page_size=1)
    first = [] if anomaly in ("missing", "wrong_folder") else [
        (20000, "archive" if anomaly == "none" else "main"),
    ]
    assert result == first + [(20001, "archive"), (20002, "archive")]
    assert calls == ([1, 1, 0, 0] if anomaly == "none" else [1, 1, 0])
    assert page.coverage == ("complete" if anomaly == "none" else "telegram_changed")
    assert [r.folder_id for r in telegram.requests] == [0, 1]
    assert all(isinstance(r, functions.messages.GetDialogsRequest) for r in telegram.requests)


@pytest.mark.anyio
@pytest.mark.parametrize("final_slice", [True, False])
async def test_disappearing_dialog_after_resume_cannot_claim_complete(final_slice):
    telegram = Telegram(*(
        catalog_segment(i, 50, 402, -1) for i in range(0, 400, 50)
    ), catalog_segment(400, 1, 401, 400, final=not final_slice))
    page = await read(telegram, folder="main", query="needle", continue_scan=True)
    for _ in range(7):
        assert page.next_cursor and not page.items
        page = await read(telegram, cursor=page.next_cursor)
    assert page.resume_cursor and page.scanned_total == 400
    result = await read(telegram, cursor=page.resume_cursor)
    assert len(result.items) == 1 and result.scanned_total == 401
    assert not result.resume_cursor and not result.next_cursor
    assert len(telegram.requests) == 9
    assert result.coverage == "telegram_changed"


@pytest.mark.anyio
async def test_archive_twins_after_main_window_have_independent_references():
    archive = catalog_segment(400, 2, 2, 400, final=True)
    archive.users[1].first_name = "needle"
    telegram = Telegram(*(
        catalog_segment(i, 50, 400, -1, final=i == 350) for i in range(0, 400, 50)
    ), archive)
    page = await read(telegram, folder="all", query="needle", continue_scan=True,
                      owner_view=True, page_size=1)
    for _ in range(7):
        assert page.next_cursor and not page.items
        page = await read(telegram, cursor=page.next_cursor)
    assert page.scanned_total == 400 and page.resume_cursor
    first = await read(telegram, cursor=page.resume_cursor, page_size=1)
    assert first.next_cursor and first.coverage == "more" and first.catalog_rpc_count == 1
    second = await read(telegram, cursor=first.next_cursor, page_size=1)
    assert second.coverage == "complete" and second.catalog_rpc_count == 0
    assert second.scanned_total == 402 and not second.next_cursor
    assert [r.folder_id for r in telegram.requests] == [0] * 8 + [1]
    assert all(isinstance(r, functions.messages.GetDialogsRequest) for r in telegram.requests)
    assert [(item.folder, tokens().decode(item.peer_ref)["peer"])
            for item in first.items + second.items] == [("archive", 20400), ("archive", 20401)]


@pytest.mark.anyio
async def test_catalog_bounds_only_when_unseen_rows_remain_in_current_folder():
    telegram = Telegram(
        catalog_segment(0, 3, 5, -1), catalog_segment(3, 2, 5, -1, final=True),
        catalog_segment(5, 2, 2, -1, final=True),
    )
    page = await read(telegram, folder="all", continue_scan=True, page_size=3)
    assert tokens().decode(page.next_cursor)["folder_expected"] == 5
    main = await read(telegram, cursor=page.next_cursor, page_size=1)
    transition = tokens().decode(main.next_cursor)
    assert transition["folder"] == "archive" and "folder_expected" not in transition
    pending = await read(telegram, cursor=main.next_cursor, page_size=1)
    archive = await read(telegram, cursor=pending.next_cursor, page_size=1)
    assert archive.items[0].folder == "archive"
    assert "folder_expected" not in tokens().decode(archive.next_cursor)
    last = await read(telegram, cursor=archive.next_cursor, page_size=1)
    assert last.coverage == "complete" and last.scanned_total == 7
    assert len(telegram.requests) == 3


@pytest.mark.anyio
@pytest.mark.parametrize("repeat_filters", [False, True])
async def test_legacy_short_slices_finish_each_folder_before_switching(repeat_filters):
    telegram = Telegram(
        catalog_segment(0, 2, 3, 0), catalog_segment(2, 1, 3, 2),
        catalog_segment(3, 1, 2, -1), catalog_segment(4, 1, 2, 4, final=True),
    )
    filters = dict(query="needle", folder="all", kind="bot", owner_view=True)
    page = await read(telegram, **filters)
    found = []
    for _ in range(4):
        found.extend((c.folder, tokens().decode(c.peer_ref)["peer"]) for c in page.items)
        assert not page.resume_cursor and page.scanned_total is None
        if not page.next_cursor:
            break
        with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid"):
            await read(telegram, cursor=page.next_cursor, query="other")
        page = await read(telegram, cursor=page.next_cursor, **(filters if repeat_filters else {}))
    assert page.coverage == "complete" and page.scanned == 5 and not page.next_cursor
    assert found == [("main", 20000), ("main", 20002), ("archive", 20004)]
    assert [(r.folder_id, r.offset_id) for r in telegram.requests] == [
        (0, 0), (0, 8999), (1, 0), (1, 8997),
    ]


@pytest.mark.anyio
async def test_legacy_short_slice_shrink_and_missing_anchor_are_not_complete():
    first = catalog_segment(0, 2, 4, -1)
    telegram = Telegram(first, catalog_segment(2, 1, 3, 2, final=True))
    page = await read(telegram, query="needle", folder="main")
    assert page.next_cursor
    last = await read(telegram, cursor=page.next_cursor)
    assert last.coverage == "telegram_changed" and len(last.items) == 1 and not last.next_cursor
    first.messages.clear()
    stopped = await read(Telegram(first), query="needle", folder="main")
    assert stopped.coverage == "telegram_changed" and not stopped.next_cursor


@pytest.mark.anyio
@pytest.mark.parametrize("folder", ["main", "archive", "all"])
async def test_pre_change_v1_cursor_respects_existing_offset_and_unknown_archive_count(folder):
    main = [catalog_segment(0, 1, 1, -1, final=True)] if folder == "all" else []
    start = len(main)
    telegram = Telegram(
        *main, catalog_segment(start, 50, 51, -1), catalog_segment(start + 50, 1, 51, start + 50),
    )
    page = await read(telegram, query="needle", folder=folder)
    if main:
        page = await read(telegram, cursor=page.next_cursor)
    old = tokens().decode(page.next_cursor)
    old.update(folder_count=0)
    old.pop("folder_expected", None)
    last = await read(telegram, cursor=tokens().encode(old))
    assert len(last.items) == 1 and not last.next_cursor
    assert last.coverage == ("telegram_changed" if main else "complete")
    assert telegram.requests[-1].offset_id == 9000 - start - 49
    assert len(telegram.requests) == start + 2


@pytest.mark.anyio
@pytest.mark.parametrize("changed_at", [None, 0, 350])
@pytest.mark.parametrize("folder", ["all", "main"])
async def test_legacy_window_preserves_anomaly_before_or_at_limit(changed_at, folder):
    total = 400 if folder == "all" else 401
    segments = [
        catalog_segment(i, 50, total, -1, final=folder == "all" and i == 350)
        for i in range(0, 400, 50)
    ]
    if changed_at is not None:
        segments[changed_at // 50].users.pop(0)
    telegram = Telegram(*segments)
    page = await read(telegram, folder=folder, query="absent")
    for _ in range(7):
        assert page.next_cursor
        page = await read(telegram, cursor=page.next_cursor)
    assert page.scanned == 400 and not page.next_cursor and not page.resume_cursor
    assert page.coverage == ("scan_limit" if changed_at is None else "telegram_changed")
    assert len(telegram.requests) == 8


@pytest.mark.anyio
@pytest.mark.parametrize("cause", [None, "archive_overlap", "missing_entity", "folder_conflict"])
@pytest.mark.parametrize("sliced", [False, True])
async def test_combined_catalog_reports_only_first_anomaly_code(caplog, cause, sliced):
    main = [
        catalog_segment(i, min(50 if i < 400 else 20, 529 - i), 529, 0, final=i == 520)
        for i in [*range(0, 400, 50), *range(400, 529, 20)]
    ]
    archive = catalog_segment(529, 2, 2, 530, final=not sliced)
    if cause == "archive_overlap":
        archive.dialogs[0] = main[0].dialogs[0]
        archive.messages[0] = main[0].messages[0]
        archive.users[0] = main[0].users[0]
    elif cause == "missing_entity":
        archive.users.pop(0)
    elif cause == "folder_conflict":
        archive.dialogs[0].folder_id = 0

    telegram = Telegram(*main, archive)
    page = await read(telegram, query="needle", continue_scan=True, owner_view=True)
    found = []
    while True:
        found.extend(tokens().decode(card.peer_ref)["peer"] for card in page.items)
        cursor = page.resume_cursor or page.next_cursor
        if not cursor:
            break
        assert page.coverage in {"more", "scan_limit"}
        page = await read(telegram, cursor=cursor)
    assert found == [20000, 20530]
    assert page.scanned_total == 531
    assert [r.folder_id for r in telegram.requests] == [0] * 15 + [1]
    assert page.coverage == ("telegram_changed" if cause else "complete")
    records = [r for r in caplog.records if r.name == "app.personal_telegram.dialog_catalog"]
    expected = [f"dialog_catalog_partial {cause}"] if cause else []
    if cause == "archive_overlap":
        expected[0] += (
            f" unique=2 shared=1 new=1 repeats=0 explicit=0 pinned=0 slice={int(sliced)} overflow=0"
        )
    assert [r.getMessage() for r in records] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("local_repeat", [False, True])
async def test_archive_overlap_only_counts_distinct_peers(caplog, extended, local_repeat):
    main = catalog_segment(0, 2, 2, -1, final=True)
    archive = catalog_segment(0, 2, 2, -1, final=True)
    archive.dialogs[0].folder_id = 1
    archive.dialogs[0].pinned = True
    if local_repeat:
        archive.dialogs[1] = archive.dialogs[0]
    telegram = Telegram(main, archive)
    start = await read(telegram, query="needle", continue_scan=extended)
    last = await read(telegram, cursor=start.next_cursor)
    assert last.coverage == "telegram_changed" and not last.items
    assert not last.next_cursor and not last.resume_cursor
    assert [r.folder_id for r in telegram.requests] == [0, 1]
    counts = (
        "unique=1 shared=1 new=0 repeats=1" if local_repeat
        else "unique=2 shared=2 new=0 repeats=0"
    )
    assert [r.getMessage() for r in caplog.records if r.name.endswith(".dialog_catalog")] == [
        f"dialog_catalog_partial archive_overlap {counts} explicit=1 pinned=1 slice=0 overflow=0"
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("anchor", [True, False])
async def test_short_archive_slice_local_duplicate_cannot_hide_tail(caplog, extended, anchor):
    main = catalog_segment(0, 1, 1, -1, final=True)
    archive = catalog_segment(0, 1, 2, -1)
    archive.dialogs[0].folder_id = 1
    archive.dialogs.append(archive.dialogs[0])
    if not anchor:
        archive.messages.clear()
    telegram = Telegram(main, archive, catalog_segment(1, 1, 2, 1, final=True))
    start = await read(telegram, query="needle", continue_scan=extended)
    page = await read(telegram, cursor=start.next_cursor)
    assert page.coverage == "telegram_changed" and page.scanned == 3 and not page.items
    assert bool(page.next_cursor) is anchor
    if anchor:
        page = await read(telegram, cursor=page.next_cursor)
        assert page.coverage == "telegram_changed" and page.scanned == 4
        assert [tokens().decode(card.peer_ref)["peer"] for card in page.items] == [20001]
        assert telegram.requests[-1].offset_id == archive.dialogs[0].top_message
    assert not page.next_cursor and not page.resume_cursor
    assert [r.folder_id for r in telegram.requests] == ([0, 1, 1] if anchor else [0, 1])
    assert [r.getMessage() for r in caplog.records if r.name.endswith(".dialog_catalog")] == [
        "dialog_catalog_partial archive_overlap unique=1 shared=1 new=0 repeats=1 "
        "explicit=1 pinned=0 slice=1 overflow=0"
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("folder", ["archive", "main", "all"])
async def test_local_repeats_survive_short_slices_and_reset_per_folder(extended, folder):
    first = catalog_segment(0, 1, 3, -1)
    first.dialogs.append(first.dialogs[0])
    # Main and archive may share A. Count it once in each folder, including
    # when the archive itself starts with a local duplicate.
    prefix = [first, catalog_segment(1, 2, 3, -1)] if folder == "all" else []
    telegram = Telegram(
        *prefix, first, catalog_segment(1, 1, 3, -1), catalog_segment(2, 1, 3, 2),
    )
    page = await read(telegram, query="needle", folder=folder, continue_scan=extended)
    if prefix:
        page = await read(telegram, cursor=page.next_cursor)
        checkpoint = tokens().decode(page.next_cursor)
        assert checkpoint["folder"] == "archive" and checkpoint["folder_count"] == 0
        assert "folder_expected" not in checkpoint
        page = await read(telegram, cursor=page.next_cursor)
    assert page.coverage == "telegram_changed" and not page.items
    page = await read(telegram, cursor=page.next_cursor)
    assert page.next_cursor and not page.items
    assert tokens().decode(page.next_cursor)["folder_count"] == 2
    page = await read(telegram, cursor=page.next_cursor)
    assert [tokens().decode(card.peer_ref)["peer"] for card in page.items] == [20002]
    assert page.coverage == "telegram_changed" and page.scanned == (8 if prefix else 4)
    assert not page.next_cursor and not page.resume_cursor
    expected = [0] * len(prefix) + [int(folder != "main")] * 3
    assert [r.folder_id for r in telegram.requests] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("folder", ["main", "archive"])
async def test_same_folder_repeat_across_slices_does_not_consume_tail(extended, folder):
    telegram = Telegram(
        catalog_segment(0, 1, 3, -1), catalog_segment(0, 2, 3, -1), catalog_segment(2, 1, 3, 2),
    )
    page = await read(telegram, query="needle", folder=folder, continue_scan=extended)
    page = await read(telegram, cursor=page.next_cursor)
    assert page.next_cursor and page.scanned == 3 and not page.items
    last = await read(telegram, cursor=page.next_cursor)
    assert [tokens().decode(card.peer_ref)["peer"] for card in last.items] == [20002]
    assert last.coverage == "telegram_changed" and not last.next_cursor and not last.resume_cursor
    assert last.scanned == 4 and len(telegram.requests) == 3


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
async def test_duplicate_count_survives_resume_without_extending_window(extended):
    pages = [catalog_segment(i, 50, 401, -1) for i in range(0, 400, 50)]
    pages[0].dialogs[1] = pages[0].dialogs[0]
    telegram = Telegram(*pages, catalog_segment(400, 1, 401, -1), catalog_segment(401, 1, 401, 401))
    page = await read(telegram, query="needle", folder="archive", continue_scan=extended)
    for _ in range(7):
        page = await read(telegram, cursor=page.next_cursor)
    assert page.scanned == 400 and page.coverage == "telegram_changed" and not page.next_cursor
    assert len(telegram.requests) == 8
    if not extended:
        assert not page.resume_cursor
        return
    assert tokens().decode(page.resume_cursor)["folder_count"] == 399
    page = await read(telegram, cursor=page.resume_cursor)
    assert page.next_cursor and page.scanned_total == 401 and not page.items
    page = await read(telegram, cursor=page.next_cursor)
    assert [tokens().decode(card.peer_ref)["peer"] for card in page.items] == [20401]
    assert page.scanned_total == 402 and page.scanned == 2 and len(telegram.requests) == 10
    assert page.coverage == "telegram_changed" and not page.next_cursor and not page.resume_cursor


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
async def test_offset_never_uses_another_dialog_with_the_same_message_id(extended):
    segment = catalog_segment(0, 1, 2, 0)
    segment.messages[0].peer_id = types.PeerUser(20001)
    telegram = Telegram(segment)
    page = await read(telegram, continue_scan=extended, owner_view=True, folder="main")
    assert len(page.items) == 1 and page.items[0].last_activity_at is None
    assert page.coverage == "telegram_changed" and not page.next_cursor
    assert not page.resume_cursor and len(telegram.requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(("extended", "size"), [(False, 1), (True, 399), (True, 400), (True, 800)])
async def test_missing_entity_cannot_hide_complete_archive_match(caplog, extended, size):
    main = [
        catalog_segment(i, min(50 if i < 400 else 20, size - i), size, -1)
        for i in [*range(0, min(400, size), 50), *range(400, size, 20)]
    ]
    last = main[-1]
    last.users.pop()
    main[-1] = types.messages.Dialogs(last.dialogs, last.messages, [], last.users)
    archive = catalog_segment(size - 1, 1, 1, size - 1, final=True)
    archive.dialogs[0].folder_id = 1
    telegram = Telegram(*main, archive)
    page = await read(telegram, query="needle", continue_scan=extended)
    for _ in main:
        assert not page.items
        cursor = page.resume_cursor or page.next_cursor
        assert cursor
        page = await read(telegram, cursor=cursor)
    assert page.coverage == "telegram_changed" and not page.next_cursor and not page.resume_cursor
    assert [card.folder for card in page.items] == ["archive"]
    assert tokens().decode(page.items[0].peer_ref)["peer"] == 20000 + size - 1
    records = [r for r in caplog.records if r.name == "app.personal_telegram.dialog_catalog"]
    assert [r.getMessage() for r in records] == ["dialog_catalog_partial missing_entity"]


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("prefix", [False, True])
async def test_catalog_offset_cycle_without_new_peers_cannot_resume(extended, prefix):
    pair = [catalog_segment(i, 50, 1000, i) for i in (0, 50)]
    start = [*pair, catalog_segment(100, 50, 1000, 100)] if prefix else pair
    telegram = Telegram(*start, *pair, *pair)
    page = await read(telegram, continue_scan=extended, query="needle", folder="main")
    seen = []
    calls = 7 if prefix else 4
    for step in range(calls):
        seen.extend(tokens().decode(card.peer_ref)["peer"] for card in page.items)
        if step < calls - 1:
            assert page.next_cursor
            page = await read(telegram, cursor=page.next_cursor)
    assert seen == ([20000, 20050, 20100] if prefix else [20000, 20050])
    assert page.coverage == "telegram_changed" and not page.next_cursor and not page.resume_cursor
    assert len(telegram.requests) == calls


@pytest.mark.anyio
async def test_duplicate_only_page_before_new_match_does_not_end_the_scan():
    telegram = Telegram(
        catalog_segment(0, 3, 7, -1), catalog_segment(0, 2, 7, -1),
        catalog_segment(3, 2, 5, 4, final=True),
    )
    first = await read(telegram, query="needle", continue_scan=True, folder="main")
    repeated = await read(telegram, cursor=first.next_cursor)
    assert repeated.coverage == "telegram_changed" and repeated.next_cursor
    last = await read(telegram, cursor=repeated.next_cursor)
    assert last.coverage == "telegram_changed" and not last.next_cursor
    assert [tokens().decode(card.peer_ref)["peer"] for card in last.items] == [20004]


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_catalog_first_match_after_rename_and_move(extended, legacy):
    main = catalog_segment(0, 2, 2, 1, final=True)
    archive = catalog_segment(0, 3, 3, 0, final=True)
    for user in archive.users:
        user.first_name = "needle"
    for entry in archive.dialogs:
        entry.folder_id = 1
    telegram = Telegram(main, archive)
    page = await read(telegram, query="needle", continue_scan=extended)
    assert [tokens().decode(card.peer_ref)["peer"] for card in page.items] == [20001]
    cursor = page.next_cursor
    if legacy:
        # Old cursors can't tell which prior cards were already returned.
        data = tokens().decode(cursor)
        data.pop("unmatched", None)
        cursor = tokens().encode(data)
    found = []
    while cursor:
        assert len(cursor) <= 32000
        page = await read(telegram, cursor=cursor, page_size=1)
        assert page.coverage == "telegram_changed"
        found.extend((tokens().decode(card.peer_ref)["peer"], card.folder) for card in page.items)
        cursor = page.next_cursor
    assert found == ([(20002, "archive")] if legacy else [(20000, "archive"), (20002, "archive")])
    assert [r.folder_id for r in telegram.requests] == [0, 1]


@pytest.mark.anyio
async def test_catalog_first_match_survives_resort_and_resume():
    # Lower IDs arrive after higher ones. Move both a previously matched
    # and a previously filtered peer to the archive after a full window.
    pages = [catalog_segment(i, 50, 400, 399, final=i == 0) for i in range(350, -1, -50)]
    archive = catalog_segment(398, 2, 2, 398, final=True)
    archive.users[1].first_name = "needle"
    telegram = Telegram(*pages, archive)
    page = await read(telegram, query="needle", continue_scan=True)
    assert [tokens().decode(card.peer_ref)["peer"] for card in page.items] == [20399]
    for _ in range(7):
        assert len(page.next_cursor) <= 32000
        page = await read(telegram, cursor=page.next_cursor)
        assert not page.items
    assert page.coverage == "scan_limit" and len(page.resume_cursor) <= 32000
    last = await read(telegram, cursor=page.resume_cursor)
    assert last.coverage == "telegram_changed" and last.scanned_total == 402
    assert [tokens().decode(card.peer_ref)["peer"] for card in last.items] == [20398]
    assert not last.next_cursor and not last.resume_cursor
    assert [r.folder_id for r in telegram.requests] == [0] * 8 + [1]


@pytest.mark.parametrize("resume", [False, True])
def test_optional_match_mask_preserves_cursor_capacity(resume):
    issued = int(NOW.timestamp())
    codec = tokens()
    state = _continuation(DialogQuery(continue_scan=True, query="xx"), codec, issued)
    ids = Random(236).sample(range(1, 10_000_000_000), 5000)
    # Locate a near-full legacy cursor without pinning a specific zlib ratio.
    state.update(previous=3200, scanned=400, coverage="telegram_changed")
    for size in range(3000, 5000, 20):
        state["seen"] = sorted(ids[:size])
        original = _seal(state, codec, resume)
        if len(original) >= 31500:
            break
    assert 31500 <= len(original) <= 32000
    _save_unmatched(state, set(state["seen"]))
    cursor = _seal(state, codec, resume)
    assert len(cursor) <= 32000 and codec.decode(cursor) == codec.decode(original)
    restored = _continuation(DialogQuery(cursor=cursor), codec, issued)
    assert restored["coverage"] == "telegram_changed" and restored["seen"] == state["seen"]
    assert restored["previous"] == (3600 if resume else 3200)
    assert restored["scanned"] == (0 if resume else 400)
    assert "unmatched" in state and "unmatched" not in restored
    state["archive_seen"] = state["unmatched"]
    assert codec.decode(_seal(state, codec, resume)) == codec.decode(original)

    state["seen"] = sorted(ids)
    _save_unmatched(state, set(ids))
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_capacity"):
        _seal(state, codec, resume)


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_combined_archive_repeat_across_slices_keeps_last_match(extended, shared):
    telegram = Telegram(
        catalog_segment(0 if shared else 7, 1, 1, -1, final=True),
        catalog_segment(0, 1, 3, -1),
        catalog_segment(0, 2, 3, -1),
        catalog_segment(2, 1, 3, 2),
    )
    page = await read(telegram, query="needle", continue_scan=extended)
    for _ in range(2):
        page = await read(telegram, cursor=page.next_cursor)
    assert page.next_cursor and page.scanned == 4 and not page.items
    assert tokens().decode(page.next_cursor)["folder_count"] == 2
    last = await read(telegram, cursor=page.next_cursor)
    assert [tokens().decode(card.peer_ref)["peer"] for card in last.items] == [20002]
    assert last.coverage == "telegram_changed" and last.scanned == 5
    assert not last.next_cursor and not last.resume_cursor
    assert [req.folder_id for req in telegram.requests] == [0, 1, 1, 1]


@pytest.mark.anyio
async def test_combined_archive_repeat_survives_resume():
    telegram = Telegram(
        *(catalog_segment(i, 50, 399, -1) for i in range(0, 350, 50)),
        catalog_segment(350, 49, 399, -1, final=True),
        catalog_segment(0, 1, 3, -1),
        catalog_segment(0, 2, 3, -1),
        catalog_segment(500, 1, 3, 500),
    )
    page = await read(telegram, query="needle", continue_scan=True)
    for _ in range(8):
        page = await read(telegram, cursor=page.next_cursor)
    assert page.resume_cursor and page.scanned_total == 400
    page = await read(telegram, cursor=page.resume_cursor)
    assert page.next_cursor and page.scanned_total == 402
    last = await read(telegram, cursor=page.next_cursor)
    assert [tokens().decode(card.peer_ref)["peer"] for card in last.items] == [20500]
    assert last.coverage == "telegram_changed" and last.scanned_total == 403
    assert not last.next_cursor and not last.resume_cursor


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True])
async def test_combined_archive_pages_count_shared_peer_once_in_each_folder(extended):
    # The second archive page shares a peer with main only. Its first visit
    # here counts towards the archive bound, without emitting a second card.
    telegram = Telegram(
        catalog_segment(0, 1, 1, 0, final=True),
        catalog_segment(1, 1, 2, -1),
        catalog_segment(0, 1, 2, 0),
    )
    first = await read(telegram, query="needle", continue_scan=extended)
    assert len(first.items) == 1
    page = await read(telegram, cursor=first.next_cursor)
    last = await read(telegram, cursor=page.next_cursor)
    assert last.coverage == "telegram_changed" and not last.items
    assert not last.next_cursor and not last.resume_cursor
    assert len(telegram.requests) == 3
