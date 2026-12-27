"""Read-only recovery monitor. Fake Dropbox pages only, no archive contents."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, call

import pytest
from ops.recovery.storage import Dropbox, freshness, rotation_plan

MAIN = datetime(2026, 12, 27, 0, 15, tzinfo=UTC)
RU = MAIN + timedelta(minutes=90)
GRACE = timedelta(hours=2)
WEEK = timedelta(weeks=1)
SECOND = timedelta(seconds=1)


def files(stamp, suffix="a"):
    key = stamp.strftime("%Y%m%dT%H%M%SZ-") + suffix * 32
    return [
        {".tag": "file", "name": f"{key}.{part}.age", "rev": "r", "size": 1}
        for part in ("dump", "manifest", "verified")
    ]


def listing(rows, scope="main", *, sizes=True):
    store = Dropbox.__new__(Dropbox)
    store.root = "/" + scope
    store.rpc = Mock(
        side_effect=[
            {"entries": rows[:1], "has_more": True, "cursor": "page2"},
            {"entries": [], "has_more": True, "cursor": "page3"},
            {"entries": rows[1:], "has_more": False},
        ]
    )
    result = store.inventory(sizes=True) if sizes else store.inventory()
    assert store.rpc.call_args_list == [
        call("files/list_folder", {"path": "/" + scope, "recursive": False}),
        call("files/list_folder/continue", {"cursor": "page2"}),
        call("files/list_folder/continue", {"cursor": "page3"}),
    ]
    return result


@pytest.mark.parametrize(("scope", "start"), [("main", MAIN), ("ru", RU)])
def test_window_and_grace(scope, start):
    deadline = start + GRACE
    old = files(start - WEEK + SECOND)
    uploading = files(start + SECOND)[:1]
    pending = listing(old + uploading, scope)
    assert freshness(pending, deadline - SECOND, scope=scope) == 170 * 3600 - 2
    with pytest.raises(ValueError, match="missed cycle"):
        freshness(pending, deadline, scope=scope)
    valid = listing(files(start) + old, scope)
    assert freshness(valid, deadline, scope=scope) == 7200
    assert freshness(valid, start + WEEK - SECOND, scope=scope) == 168 * 3600 - 1
    with pytest.raises(ValueError, match="missed cycle"):
        freshness(listing(files(start - SECOND), scope), deadline, scope=scope)
    with pytest.raises(ValueError, match="missed cycle"):
        freshness(listing(files(deadline), scope), deadline, scope=scope)


def test_main_cannot_satisfy_ru_window():
    with pytest.raises(ValueError, match="missed cycle"):
        freshness(listing(files(MAIN), "ru"), RU + GRACE, scope="ru")
    with pytest.raises(ValueError, match="scope"):
        freshness({}, MAIN, scope="other")


@pytest.mark.parametrize("size", [0, -1, False, None, "1", 1.5])
@pytest.mark.parametrize("part", [0, 1, 2])
def test_bad_size(part, size):
    rows = files(MAIN)
    rows[part]["size"] = size
    with pytest.raises(ValueError, match="stale"):
        freshness(listing(rows), MAIN + GRACE, scope="main")


def test_missing_size_duplicate_and_wrong_kind():
    rows = files(MAIN)
    with pytest.raises(ValueError, match="ambiguous"):
        listing(rows + rows[:1])
    del rows[0]["size"]
    with pytest.raises(ValueError, match="stale"):
        freshness(listing(rows), MAIN + GRACE, scope="main")
    rows[0][".tag"] = "folder"
    with pytest.raises(ValueError, match="stale"):
        freshness(listing(rows), MAIN + GRACE, scope="main")


@pytest.mark.parametrize("count", [1, 2, 3])
def test_future_even_if_partial(count):
    now = MAIN + GRACE
    with pytest.raises(ValueError, match="future object"):
        freshness(listing(files(MAIN) + files(now + SECOND)[:count]), now, scope="main")


def test_incomplete_cannot_be_masked_or_combined():
    now = MAIN + GRACE
    with pytest.raises(ValueError, match="stale"):
        freshness(listing(files(MAIN)[:2] + files(MAIN, "b")[2:]), now, scope="main")
    for stamp in (MAIN, MAIN + SECOND, now):
        with pytest.raises(ValueError, match="incomplete"):
            freshness(listing(files(MAIN) + files(stamp, "b")[:1]), now, scope="main")
    repaired = listing(files(MAIN)[:1] + files(MAIN + SECOND))
    assert freshness(repaired, now, scope="main") == 7199


def test_empty_stale_and_retention_contract():
    with pytest.raises(ValueError, match="stale"):
        freshness(listing([]), MAIN, scope="main")
    with pytest.raises(ValueError, match="stale"):
        freshness(listing(files(MAIN)), MAIN + WEEK + GRACE + SECOND, scope="main")
    revisions = listing(files(MAIN), sizes=False)
    assert list(revisions.values()) == [{"dump": "r", "manifest": "r", "verified": "r"}]
    assert freshness(revisions, MAIN + WEEK + GRACE) == 170 * 3600
    assert rotation_plan(revisions, MAIN + WEEK) == []


def test_read_failure_is_not_a_healthy_empty_result():
    store = Dropbox.__new__(Dropbox)
    store.root = "/ru"
    store.rpc = Mock(
        side_effect=[{"entries": files(RU), "has_more": True, "cursor": "next"}, TimeoutError]
    )
    with pytest.raises(TimeoutError):
        store.inventory(sizes=True)
