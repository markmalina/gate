"""Corroborate only a terminal echo of main pins, one bounded read at a time."""

import pytest
from app.personal_telegram.command_scope import CommandRuntimeError
from telethon.tl import functions, types

from test_personal_dialog_catalog import NOW, Telegram, catalog_segment, read, tokens


@pytest.fixture
def anyio_backend():
    return "asyncio"


class PinTelegram(Telegram):
    async def __call__(self, request):
        if isinstance(request, functions.messages.GetPinnedDialogsRequest):
            self.requests.append(request)
            return next(self.pages)
        return await super().__call__(request)


def pins(rows):
    return types.messages.PeerDialogs(rows, [], [], [], types.updates.State(0, 0, NOW, 0, 0))


def pinned(size=2):
    result = catalog_segment(0, size, size, -1, final=True)
    for dialog in result.dialogs[:2]:
        dialog.pinned = True
    return result


@pytest.mark.anyio
@pytest.mark.parametrize("size", [2, 398, 400, 530])
async def test_prove_pins_only_after_three_distinct_reads(size):
    pages = []
    i = 0
    while i < size:
        step = min(50 if i < 400 else 20, size - i)
        pages.append(catalog_segment(i, step, size, 1, final=i + step == size))
        i += step
    for dialog in pages[0].dialogs[:2]:
        dialog.pinned = True
    telegram = PinTelegram(
        *pages, pinned(), pins(pinned().dialogs[::-1]), pins([]), pinned(0),
    )
    page = await read(telegram, continue_scan=True, query="needle")
    assert len(page.items) == 1 and page.items[0].folder == "main"
    for index in range(len(pages) + 3):
        cursor = page.resume_cursor or page.next_cursor
        assert cursor and page.coverage in ("more", "scan_limit")
        if index >= len(pages):
            state = tokens().decode(cursor)
            assert state["exhausted"] and state["coverage"] == "telegram_changed"
            assert state["pin_check"] == ["main", "archive", "ordinary"][index - len(pages)]
        page = await read(telegram, cursor=cursor)
        assert not page.items and page.catalog_rpc_count == 1
        assert len(telegram.requests) == index + 2
    assert page.coverage == "complete" and page.scanned_total == size + 2
    assert not page.next_cursor and not page.resume_cursor
    assert [r.folder_id for r in telegram.requests[-4:]] == [1, 0, 1, 1]
    assert all(isinstance(r, functions.messages.GetPinnedDialogsRequest)
               for r in telegram.requests[-3:-1])
    last = telegram.requests[-1]
    assert last.exclude_pinned and last.limit == 1 and last.offset_id == 0


@pytest.mark.anyio
@pytest.mark.parametrize("change", [
    "moved", "top", "unpin", "duplicate", "missing", "extra", "type",
    "archive_pin", "ordinary", "slice",
])
async def test_pins_cannot_clear_conflicts(change):
    rows = pinned().dialogs
    archived, ordinary = [], pinned(0)
    if change == "moved":
        rows[0].folder_id = 1
    elif change == "top":
        rows[0].top_message += 1
    elif change == "unpin":
        rows[0].pinned = False
    elif change == "duplicate":
        rows.append(rows[0])
    elif change == "missing":
        rows.pop()
    elif change == "extra":
        rows.append(catalog_segment(3, 1, 1, -1).dialogs[0])
        rows[-1].pinned = True
    elif change == "archive_pin":
        archived = pinned().dialogs
    elif change == "ordinary":
        ordinary = catalog_segment(5, 1, 1, -1, final=True)
    elif change == "slice":
        ordinary = catalog_segment(5, 0, 1, -1)
    telegram = PinTelegram(
        pinned(), pinned(), pinned() if change == "type" else pins(rows), pins(archived), ordinary,
    )
    page = await read(telegram, continue_scan=True, kind="saved")
    while page.next_cursor:
        page = await read(telegram, cursor=page.next_cursor)
        assert not page.items and page.catalog_rpc_count == 1
    assert not page.resume_cursor and page.coverage == "telegram_changed"
    assert page.scanned_total == 4 and len(telegram.requests) <= 5


@pytest.mark.anyio
@pytest.mark.parametrize("cause", [
    "legacy", "stale", "earlier", "explicit", "mixed", "offset", "new_match", "duplicate",
])
async def test_do_not_probe_unqualified_overlap(cause):
    main, archive = pinned(), pinned()
    if cause == "earlier":
        main.users.pop()
    elif cause == "explicit":
        archive.dialogs[0].folder_id = 1
    elif cause == "mixed":
        archive.dialogs[0].pinned = False
    elif cause == "offset":
        archive.dialogs[1].top_message += 1
    elif cause == "new_match":
        archive.users[0].first_name = "needle"
    elif cause == "duplicate":
        archive.dialogs[0] = archive.dialogs[1]
    telegram = Telegram(main, archive)
    page = await read(telegram, continue_scan=cause != "legacy", query="needle")
    cursor = page.next_cursor
    if cause == "stale":
        state = tokens().decode(cursor)
        state.pop("main_pins")
        cursor = tokens().encode(state)
    last = await read(telegram, cursor=cursor)
    assert last.coverage == "telegram_changed" and not last.next_cursor
    assert len(telegram.requests) == 2


@pytest.mark.anyio
async def test_pin_verification_cursor_rejects_changed_scope():
    telegram = PinTelegram(pinned(), pinned())
    first = await read(telegram, continue_scan=True, kind="saved")
    page = await read(telegram, cursor=first.next_cursor)
    assert page.next_cursor
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid"):
        await read(telegram, cursor=page.next_cursor, owner_view=True)
    assert len(telegram.requests) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [True, False])
@pytest.mark.parametrize("case", [
    "main", "main_extra", "archive", "both", "neither", "split", "top", "partial", "ordinary",
])
async def test_archive_only_holds_cards_until_membership_is_known(extended, case):
    main, archived, ordinary = [], [], pinned(0)
    if case in {"main", "main_extra", "both", "split", "top"}:
        main = pinned().dialogs
    if case in {"archive", "both", "split", "partial", "ordinary"}:
        archived = pinned().dialogs
    if case == "main_extra":
        extra = catalog_segment(5, 1, 1, -1).dialogs[0]
        extra.pinned = True
        main.append(extra)
    elif case == "split":
        main.pop()
        archived.pop(0)
    elif case == "top":
        main[0].top_message += 9
    elif case == "partial":
        archived.pop()
    elif case == "ordinary":
        ordinary = catalog_segment(5, 1, 1, -1, final=True)

    telegram = PinTelegram(pinned(), pins(main), pins(archived), ordinary)
    page = await read(telegram, folder="archive", continue_scan=extended, page_size=1)
    assert not page.items and page.next_cursor
    for _ in range(3):
        if not page.next_cursor:
            break
        held = tokens().decode(page.next_cursor)
        assert not held["pending"] and held["exhausted"]
        assert held["coverage"] == "telegram_changed" and "pin_check" not in held
        page = await read(telegram, cursor=page.next_cursor, page_size=1)
        assert page.catalog_rpc_count == 1 and page.scanned == 2
    if case == "archive":
        assert page.coverage == "more" and len(page.items) == 1
        last = await read(telegram, cursor=page.next_cursor, page_size=1)
        assert last.catalog_rpc_count == 0 and last.coverage == "complete"
        assert not last.next_cursor and not last.resume_cursor
        cards = page.items + last.items
        assert [card.folder for card in cards] == ["archive", "archive"]
        assert [tokens().decode(card.peer_ref)["peer"] for card in cards] == [20000, 20001]
    else:
        assert not page.next_cursor and not page.resume_cursor and not page.items
        assert page.coverage == ("complete" if case in {"main", "main_extra"}
                                 else "telegram_changed")
    assert len(telegram.requests) <= 4


@pytest.mark.anyio
@pytest.mark.parametrize("owner_view", [False, True])
async def test_archive_only_preserves_initial_filters_and_metadata(owner_view):
    source = pinned()
    source.users[1].first_name = "needle"
    telegram = PinTelegram(source, pins([]), pins(pinned().dialogs), pinned(0))
    page = await read(
        telegram, folder="archive", continue_scan=True, owner_view=owner_view, query="needle",
    )
    for _ in range(3):
        assert page.next_cursor and not page.items
        page = await read(telegram, cursor=page.next_cursor)
    assert page.coverage == "complete" and len(page.items) == 1
    assert tokens().decode(page.items[0].peer_ref)["peer"] == 20001
    assert getattr(page.items[0], "display_name", None) == ("needle" if owner_view else None)
    assert not page.next_cursor and not page.resume_cursor
