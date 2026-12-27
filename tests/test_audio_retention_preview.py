"""Preview has no path to a retention permit, paid model or external writer."""

from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from app.infrastructure.audio_original import Original, Originals, UnsafeOriginal
from app.models.domain import PhoneCallRecording
from app.worker.audio_retention import Item, Selection, snapshot
from app.worker.audio_retention_preview import past_boundary, preview_candidate
from sqlalchemy import event

from test_audio_retention import DATA, META, NOW, OLD, SETTINGS, call
from test_audio_retention import factory as factory


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("clock", ["text_saved_at", "transcribed_at"])
def test_strict_age_uses_the_later_clock(clock):
    row = call()
    row.text_saved_at = row.transcribed_at = OLD - timedelta(minutes=5)
    setattr(row, clock, OLD)
    tick = timedelta(microseconds=1)
    assert not past_boundary(row, SETTINGS, NOW - tick)
    assert not past_boundary(row, SETTINGS, NOW)
    assert past_boundary(row, SETTINGS, NOW + tick)
    setattr(row, clock, None)
    assert not past_boundary(row, SETTINGS, NOW + tick)


@pytest.mark.anyio
async def test_two_snapshots_exact_version_and_no_changes(factory):
    row = call()
    row.text_saved_at = row.transcribed_at = OLD - timedelta(minutes=5)
    async with factory.begin() as writer:
        writer.add(row)
    async with factory() as reader:
        _, proof = await snapshot(reader, SETTINGS, Selection(kind="call", id=row.id))
    item = Item(**proof.model_dump(), file_id=META["id"], revision=META["rev"])
    store = AsyncMock(spec=Originals)
    store.read.return_value = DATA
    sql = []

    @event.listens_for(factory.kw["bind"].sync_engine, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_):
        sql.append(statement.strip())

    async def dry_run(candidate=item, hold=False):
        return await preview_candidate(factory, SETTINGS, store, candidate, now=NOW, on_hold=hold)

    assert not await dry_run(hold=True)
    assert not await dry_run(hold=None)
    assert not sql
    assert not await dry_run(item.model_copy(update={"revision": "new"}))
    store.read.assert_not_called()
    assert await dry_run()
    ref = Original(item.file_id, item.revision)
    store.read.assert_awaited_once_with(ref, len(DATA), row.sha256, "")
    store.confirm.assert_awaited_once_with(ref, len(DATA), "")
    assert await dry_run()
    store.read.return_value = b"x" * len(DATA)
    assert not await dry_run()
    store.read.side_effect = UnsafeOriginal("missing")
    assert not await dry_run()
    store.read.side_effect = httpx.ReadTimeout("private")
    assert not await dry_run()
    store.read.side_effect = httpx.HTTPStatusError(
        "missing", request=httpx.Request("POST", "https://example.invalid"),
        response=httpx.Response(409),
    )
    assert not await dry_run()
    store.read.side_effect = None
    store.read.return_value = DATA
    store.confirm.side_effect = UnsafeOriginal("changed")
    assert not await dry_run()
    store.locate.assert_not_called()
    assert all(q.startswith(("SET TRANSACTION", "SELECT")) for q in sql)
    assert not any("FOR UPDATE" in q for q in sql)

    async def change_while_reading(*_):
        async with factory.begin() as writer:
            other = await writer.get(PhoneCallRecording, row.id)
            assert other.data == DATA and other.original_receipt is None
            other.transcription_stop_reason = "review"

    store.confirm.side_effect = change_while_reading
    assert not await dry_run()
    async with factory() as reader:
        after = await reader.get(PhoneCallRecording, row.id)
        assert after.data == DATA and after.original_receipt is None
