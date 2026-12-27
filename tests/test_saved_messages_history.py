"""Provider-free checks of self-history and byte-for-byte attachment retrieval."""

import base64
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.saved_messages_history import (
    MEDIA_BLOCK,
    MEDIA_REF_TTL,
    SavedGet,
    SavedHistoryResult,
    SavedList,
    SavedMediaPart,
    SavedMediaRequest,
    SavedMediaResult,
    read_saved_history,
)
from telethon.tl import functions, types  # type: ignore[import-untyped]

OWNER = 42
KEY = b"test-only-history-key"
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def entry(message_id, text="", *, copied=False, media=None, protected=False, peer=OWNER):
    return types.Message(
        id=message_id,
        peer_id=types.PeerUser(peer),
        date=STAMP,
        message=text,
        media=media,
        saved_peer_id=types.PeerUser(314) if copied else None,
        noforwards=protected,
    )


def document(*, data, mime="video/mp4", voice=False):
    attribute = (
        types.DocumentAttributeAudio(duration=1, voice=True) if voice else
        types.DocumentAttributeVideo(duration=1, w=8, h=8)
    )
    return types.MessageMediaDocument(document=types.Document(
        id=3,
        access_hash=4,
        file_reference=b"synthetic",
        date=STAMP,
        mime_type=mime,
        size=len(data),
        dc_id=1,
        attributes=[attribute],
    ))


class SyntheticHistory:
    def __init__(self, messages, data=b""):
        self.messages = {message.id: message for message in messages}
        self.data = data
        self.history_requests = []
        self.downloads = []
        self.closed = 0

    async def invoke(self, request):
        assert isinstance(request, functions.messages.GetHistoryRequest)
        assert isinstance(request.peer, types.InputPeerSelf)
        self.history_requests.append(request)
        if request.add_offset == -1:
            found = [self.messages[request.offset_id]] if request.offset_id in self.messages else []
        else:
            found = [
                message for message_id, message in sorted(self.messages.items(), reverse=True)
                if not request.offset_id or message_id < request.offset_id
            ][:request.limit]
        return SimpleNamespace(messages=found)

    @asynccontextmanager
    async def download(self, attachment, offset, length):
        assert attachment.id == 3
        self.downloads.append((offset, length))

        async def chunks():
            for start in range(offset, offset + length, 128 * 1024):
                yield self.data[start:min(start + 128 * 1024, offset + length)]

        try:
            yield chunks()
        finally:
            self.closed += 1

    async def read(self, query):
        return await read_saved_history(
            self.invoke, self.download, owner_id=OWNER, key=KEY, query=query
        )


@pytest.mark.anyio
async def test_pages_keep_their_boundary_when_messages_arrive_or_disappear():
    history = SyntheticHistory([entry(i, f"entry {i}", copied=i == 5) for i in range(1, 7)])
    latest = await history.read(SavedList(limit=2))
    assert isinstance(latest, SavedHistoryResult)
    assert [item.telegram_message_id for item in latest.messages] == [6, 5]
    assert latest.messages[1].kind == "saved_copy"
    assert latest.messages[1].text == "entry 5"
    history.messages[7] = entry(7)
    del history.messages[4]
    middle = await history.read(SavedList(limit=2, cursor=latest.next_cursor))
    assert [item.telegram_message_id for item in middle.messages] == [3, 2]
    oldest = await history.read(SavedList(limit=2, cursor=middle.next_cursor))
    assert [item.telegram_message_id for item in oldest.messages] == [1]
    assert oldest.next_cursor is None
    assert history.downloads == []


@pytest.mark.anyio
async def test_page_skips_service_and_empty_messages_and_rejects_tampering():
    history = SyntheticHistory([
        types.MessageEmpty(id=10, peer_id=None),
        types.MessageService(
            id=9, peer_id=types.PeerUser(42), date=STAMP, action=types.MessageActionEmpty()
        ),
        entry(8),
    ])
    page = await history.read(SavedList(limit=1))
    assert [item.telegram_message_id for item in page.messages] == [8]
    before = len(history.history_requests)
    forged = page.next_cursor[:-1] + ("0" if page.next_cursor[-1] != "0" else "1")
    with pytest.raises(CommandRuntimeError, match="saved_history_cursor_invalid"):
        await history.read(SavedList(cursor=forged))
    assert len(history.history_requests) == before
    history.messages.clear()
    empty = await history.read(SavedList())
    assert empty.messages == [] and empty.next_cursor is None


@pytest.mark.anyio
async def test_exact_text_and_media_ref_are_limited_to_the_saved_copy():
    data = b"video payload"
    history = SyntheticHistory([
        entry(8, "я" * 5000, copied=True, media=document(data=data)),
        entry(9, "foreign", peer=23),
    ], data)
    result = await history.read(SavedGet(message_id=8))
    item = result.messages[0]
    assert item.kind == "saved_copy" and item.text == "я" * 4096 and item.text_truncated
    assert item.attachment.kind == "video"
    assert not history.downloads
    query = SavedMediaRequest(message_id=8, attachment_ref=item.attachment.attachment_ref)
    media = await history.read(query)
    assert isinstance(media, SavedMediaResult)
    assert media.validate_for(query) == data
    assert history.closed == 1
    with pytest.raises(CommandRuntimeError, match="saved_history_message_not_found"):
        await history.read(SavedGet(message_id=6))
    with pytest.raises(CommandRuntimeError, match="saved_messages_response_invalid"):
        await history.read(SavedGet(message_id=9))
    history.messages[8] = entry(8, media=document(data=data), protected=True)
    with pytest.raises(CommandRuntimeError, match="saved_media_protected"):
        await history.read(query)
    assert len(history.downloads) == 1


@pytest.mark.anyio
async def test_large_original_uses_bounded_parts_without_caption_or_bulk_download():
    data = bytes(range(256)) * (MEDIA_BLOCK // 256) + b"tail"
    history = SyntheticHistory([entry(3, media=document(data=data, voice=True, mime="audio/ogg"))],
                               data)
    item = (await history.read(SavedGet(message_id=3))).messages[0]
    assert item.text is None and item.attachment.kind == "voice"
    query = SavedMediaRequest(message_id=3, attachment_ref=item.attachment.attachment_ref)
    metadata = await history.read(query)
    assert metadata.validate_for(query) is None and not history.downloads
    part = SavedMediaPart(
        **query.model_dump(), offset=MEDIA_BLOCK - 3, length=100
    )
    result = await history.read(part)
    assert base64.b64decode(result.data) == data[MEDIA_BLOCK - 3:]
    assert result.validate_for(part) == data[MEDIA_BLOCK - 3:]
    assert history.downloads == [(MEDIA_BLOCK - 3, 7)]
    history.data = b""
    with pytest.raises(CommandRuntimeError, match="saved_media_download_incomplete"):
        await history.read(part)
    assert history.closed == 2


@pytest.mark.anyio
async def test_saved_reference_expires_before_any_lookup_or_download(monkeypatch):
    now = STAMP
    monkeypatch.setattr("app.personal_telegram.saved_messages_history.utc_now", lambda: now)
    data = b"synthetic"
    history = SyntheticHistory([entry(3, media=document(data=data))], data)
    item = (await history.read(SavedGet(message_id=3))).messages[0]
    query = SavedMediaRequest(message_id=3, attachment_ref=item.attachment.attachment_ref)
    now = STAMP + timedelta(seconds=MEDIA_REF_TTL - 1)
    assert (await history.read(query)).validate_for(query) == data
    counts = len(history.history_requests), len(history.downloads)
    now += timedelta(seconds=1)
    with pytest.raises(CommandRuntimeError, match="saved_media_reference_expired"):
        await history.read(query)
    assert (len(history.history_requests), len(history.downloads)) == counts
