"""One Telegram catalog read per call, across the empty main → archive boundary."""

import pytest
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import DialogQuery
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import search_arguments
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens

from test_personal_dialog_catalog import Telegram, catalog_segment


@pytest.fixture
def anyio_backend():
    return "asyncio"


def catalog(account, telegram):
    owner = 101 if account == "RU" else 102

    async def connect(action):
        return await action(TelegramRuText(telegram, owner_id=owner, by_id=None, group_id=None))

    async def no_wait(_seconds):
        pass

    refs = RxTokens(account.encode() * 16, owner, "test")
    session = Session(
        account, owner, "test", refs, None, connect, RuReadAdmission(sleep=no_wait), ()
    )

    async def read(**args):
        before = len(telegram.requests)
        query = DialogQuery(**search_arguments("dialogs", args, "2"))
        page = await session.run("dialogs", query, None)
        assert page["catalog_rpc_count"] == len(telegram.requests) - before <= 1
        return page

    return read


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("size", [0, 400])
async def test_empty_main_response_before_archive(account, size):
    main = [catalog_segment(i, 50, size, -1) for i in range(0, size, 50)]
    archive = catalog_segment(size, 2, 2, size, final=True)
    for dialog in archive.dialogs:
        dialog.folder_id = 1
    archive.users[1].first_name = "needle"
    telegram = Telegram(*main, catalog_segment(size, 0, size, -1, final=True), archive)
    read = catalog(account, telegram)
    page = await read(folder="all", query="needle", owner_view=True)
    for i in range(len(main)):
        assert not page["items"] and page["scanned_total"] == (i + 1) * 50
        page = await read(cursor=page.get("resume_cursor") or page["next_cursor"])
    assert page["scanned_total"] == size and page["scanned"] == 0
    assert page["coverage"] == "more" and page["next_cursor"] and not page.get("resume_cursor")
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid"):
        await read(cursor=page["next_cursor"], folder="main")
    other = catalog("RU" if account == "BY" else "BY", telegram)
    with pytest.raises(CommandRuntimeError, match="dialog_cursor_invalid"):
        await other(cursor=page["next_cursor"])
    first = await read(cursor=page["next_cursor"], page_size=1)
    last = await read(cursor=first["next_cursor"])
    assert [r.folder_id for r in telegram.requests] == [0] * (len(main) + 1) + [1]
    assert first["scanned_total"] == last["scanned_total"] == size + 2
    assert first["coverage"] == "more" and last["coverage"] == "complete"
    assert last["catalog_rpc_count"] == 0 and not last["next_cursor"]
    assert first["state"] == last["state"] == "ok"
    cards = first["items"] + last["items"]
    assert [c["folder"] for c in cards] == ["archive", "archive"]
    assert [c["display_name"] for c in cards] == ["needle", "needle"]
    assert all("text" not in c for c in cards)


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize(("folder", "folder_id"), [("main", 0), ("archive", 1)])
@pytest.mark.parametrize("extended", [False, True])
async def test_explicit_folder_conflict_never_labels_or_selects_a_foreign_peer(
    account, folder, folder_id, extended
):
    segment = catalog_segment(0, 2, 2, 0, final=True)
    segment.dialogs[0].folder_id = 1 - folder_id
    segment.dialogs[1].folder_id = folder_id
    telegram = Telegram(segment)
    page = await catalog(account, telegram)(folder=folder, owner_view=True, continue_scan=extended)
    assert page["state"] == "ok" and page["coverage"] == "telegram_changed"
    assert page["scanned"] == 2 and not page["next_cursor"] and not page.get("resume_cursor")
    assert [r.folder_id for r in telegram.requests] == [folder_id]
    assert [(c["folder"], c["display_name"]) for c in page["items"]] == [(folder, "other")]
