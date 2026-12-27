"""Owner-scoped history and original audio/video from an explicitly saved message."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.saved_messages_read import MessageId, saved_message_protected

LIST_TOOL = "gate_personal_list_saved_messages"
GET_TOOL = "gate_personal_get_saved_message"
MEDIA_TOOL = "gate_personal_open_saved_media"
SAVED_CONTENT_SCOPE = "gate:personal:saved:content:read"
SAVED_MEDIA_SCOPE = "gate:personal:saved:media:read"
MAX_PAGE = 10
MAX_TEXT = 4096
MEDIA_BLOCK = 1024 * 1024
MEDIA_REF_TTL = 1800
_MAX_ID = 2**31 - 1
_CHUNK_SIZE = 128 * 1024

Cursor = Annotated[str, StringConstraints(pattern=r"^[1-9]\d{0,9}\.[1-9]\d{0,9}\.[a-f0-9]{64}$")]
MediaRef = Annotated[str, StringConstraints(pattern=r"^[1-9]\d{9}\.[a-f0-9]{64}$")]
MediaKind = Literal["audio", "voice", "video", "video_note"]
MediaStatus = Literal["none", "available", "protected", "unsupported", "lookup_required"]


class SavedList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=MAX_PAGE, strict=True, ge=1, le=MAX_PAGE)
    cursor: Cursor | None = None


class SavedGet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: MessageId


class SavedMediaRequest(SavedGet):
    attachment_ref: MediaRef


class SavedMediaPart(SavedMediaRequest):
    offset: int = Field(strict=True, ge=0, le=2**63 - 1)
    length: int = Field(strict=True, ge=1, le=MEDIA_BLOCK)


class SavedAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attachment_ref: MediaRef
    kind: MediaKind
    mime_type: Annotated[str, StringConstraints(
        pattern=r"^((audio|video)/[a-z0-9.+-]{1,50}|application/octet-stream)$"
    )]
    size: int = Field(strict=True, gt=0, le=2**63 - 1)
    duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class SavedHistoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    telegram_message_id: MessageId
    telegram_saved_at: AwareDatetime
    kind: Literal["owned", "saved_copy"]
    text: str | None = Field(max_length=MAX_TEXT)
    text_truncated: bool = Field(strict=True)
    attachment: SavedAttachment | None = None
    media_status: MediaStatus

    @model_validator(mode="after")
    def protect_legacy_caption(self) -> Self:
        # A previous worker may have withheld the file but included its caption.
        if self.media_status == "protected":
            self.text = None
            self.text_truncated = False
        return self


class SavedHistoryResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: Literal["RU"] = "RU"
    dialog: Literal["saved_messages"] = "saved_messages"
    messages: list[SavedHistoryItem] = Field(max_length=MAX_PAGE)
    next_cursor: Cursor | None = None

    def validate_for(self, query: SavedList | SavedGet) -> None:
        ids = [item.telegram_message_id for item in self.messages]
        if ids != sorted(set(ids), reverse=True) or any(
            (item.media_status == "available") != (item.attachment is not None)
            or (item.text is None and item.text_truncated)
            for item in self.messages
        ):
            raise CommandRuntimeError("saved_messages_response_invalid")
        if isinstance(query, SavedList):
            boundary = cursor_parts(query.cursor) if query.cursor else None
            continuation = cursor_parts(self.next_cursor) if self.next_cursor else None
            if (
                len(ids) <= query.limit
                and (boundary is None or all(message_id < boundary[1] for message_id in ids))
                and (
                    continuation is None
                    or (
                        (not ids or continuation[1] <= min(ids))
                        and (
                            boundary is None
                            or (continuation[0] == boundary[0] and continuation[1] < boundary[1])
                        )
                    )
                )
                and (continuation is None or not ids or continuation[0] >= max(ids))
            ):
                return
        elif self.next_cursor is None and ids == [query.message_id]:
            return
        raise CommandRuntimeError("saved_messages_response_invalid")


class SavedMediaResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: Literal["RU"] = "RU"
    dialog: Literal["saved_messages"] = "saved_messages"
    message_id: MessageId
    attachment: SavedAttachment
    offset: int = Field(strict=True, ge=0)
    data: str | None = Field(default=None, max_length=4 * ((MEDIA_BLOCK + 2) // 3))

    def validate_for(self, query: SavedMediaRequest) -> bytes | None:
        if (
            self.message_id != query.message_id
            or self.attachment.attachment_ref != query.attachment_ref
        ):
            raise CommandRuntimeError("saved_messages_response_invalid")
        if isinstance(query, SavedMediaPart):
            if self.offset != query.offset or query.offset >= self.attachment.size:
                raise CommandRuntimeError("saved_messages_response_invalid")
            expected = min(query.length, self.attachment.size - query.offset)
        else:
            if self.offset != 0:
                raise CommandRuntimeError("saved_messages_response_invalid")
            if self.attachment.size > MEDIA_BLOCK and self.data is None:
                return None
            expected = self.attachment.size
        if expected > MEDIA_BLOCK or self.data is None:
            raise CommandRuntimeError("saved_messages_response_invalid")
        try:
            data = base64.b64decode(self.data, validate=True)
        except ValueError:
            raise CommandRuntimeError("saved_messages_response_invalid") from None
        if len(data) != expected:
            raise CommandRuntimeError("saved_messages_response_invalid")
        return data


SavedHistoryQuery = SavedList | SavedGet | SavedMediaRequest
SavedHistoryOutput = SavedHistoryResult | SavedMediaResult
HISTORY_INPUTS: dict[str, type[SavedList] | type[SavedGet] | type[SavedMediaRequest]] = {
    LIST_TOOL: SavedList, GET_TOOL: SavedGet, MEDIA_TOOL: SavedMediaRequest,
}
HISTORY_SCOPES = {
    LIST_TOOL: SAVED_CONTENT_SCOPE,
    GET_TOOL: SAVED_CONTENT_SCOPE,
    MEDIA_TOOL: SAVED_MEDIA_SCOPE,
}


def _sign(key: bytes, *parts: str | int) -> str:
    return hmac.new(key, ":".join(map(str, parts)).encode(), hashlib.sha256).hexdigest()


def cursor_parts(value: str) -> tuple[int, int, str]:
    upper, before, signature = value.split(".")
    upper_id, before_id = int(upper), int(before)
    if not 0 < before_id <= upper_id <= _MAX_ID:
        raise CommandRuntimeError("saved_history_cursor_invalid")
    return upper_id, before_id, signature


def _media_metadata(message: Any) -> tuple[Any, MediaKind | None, MediaStatus]:
    from telethon.tl import types  # type: ignore[import-untyped]

    media = message.media
    if not isinstance(media, types.MessageMediaDocument) or not isinstance(
        media.document, types.Document
    ):
        return None, None, "none" if media is None or isinstance(
            media, types.MessageMediaEmpty
        ) else "unsupported"
    document = media.document
    for attribute in document.attributes:
        if isinstance(attribute, types.DocumentAttributeAudio):
            return document, "voice" if attribute.voice else "audio", "available"
        if isinstance(attribute, types.DocumentAttributeVideo):
            return document, "video_note" if attribute.round_message else "video", "available"
    return None, None, "unsupported"


def _attachment(
    message: Any, *, owner_id: int, key: bytes, expires: int
) -> tuple[SavedAttachment | None, MediaStatus, Any]:
    document, kind, status = _media_metadata(message)
    if kind is None:
        return None, status, None
    if saved_message_protected(message):
        return None, "protected", None
    mime = document.mime_type.lower()
    prefix = "audio" if kind in {"audio", "voice"} else "video"
    if kind == "voice" and mime == "application/ogg":
        mime = "audio/ogg"
    elif not re.fullmatch(rf"{prefix}/[a-z0-9.+-]{{1,50}}", mime):
        # Download as a file when the provider does not identify a playable type.
        mime = "application/octet-stream"
    if not isinstance(document.size, int) or not 0 < document.size < 2**63:
        return None, "unsupported", None
    duration = next(
        (attribute.duration for attribute in document.attributes if hasattr(attribute, "duration")),
        None,
    )
    digest = _sign(key, "media", owner_id, message.id, document.id, document.size, expires)
    return SavedAttachment(
        attachment_ref=f"{expires}.{digest}",
        kind=kind,
        mime_type=mime,
        size=document.size,
        duration_seconds=duration,
    ), status, document


def _project(
    message: Any, *, owner_id: int, key: bytes, expires: int, original_lookup: bool = False,
) -> SavedHistoryItem:
    from telethon.tl import types

    def owner(peer: Any) -> bool:
        return isinstance(peer, types.PeerUser) and peer.user_id == owner_id

    copied = (
        message.fwd_from is not None
        or (message.saved_peer_id is not None and not owner(message.saved_peer_id))
        or (message.from_id is not None and not owner(message.from_id))
    )
    protected = saved_message_protected(message)
    attachment, media_status, _ = _attachment(
        message, owner_id=owner_id, key=key, expires=expires
    )
    # The shared MTProto path can look up an original by ID. This is not a
    # permission to download, and must never mint an audio/video viewer token.
    if original_lookup and media_status == "unsupported":
        media = message.media
        if (
            isinstance(media, types.MessageMediaDocument)
            and isinstance(media.document, types.Document)
        ) or (
            isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo)
        ):
            media_status = "protected" if protected else "lookup_required"
    content = "" if protected else (message.message or "")
    return SavedHistoryItem(
        telegram_message_id=message.id,
        telegram_saved_at=message.date,
        kind="saved_copy" if copied else "owned",
        text=content[:MAX_TEXT] or None,
        text_truncated=len(content) > MAX_TEXT,
        attachment=attachment,
        media_status=media_status,
    )


def _response_messages(response: Any, *, owner_id: int, limit: int) -> tuple[list[Any], list[int]]:
    from telethon.tl import types

    messages = getattr(response, "messages", None)
    if not isinstance(messages, list) or len(messages) > limit:
        raise CommandRuntimeError("saved_messages_response_invalid")
    content = []
    ids = []
    for message in messages:
        if not isinstance(message, (types.Message, types.MessageService, types.MessageEmpty)):
            raise CommandRuntimeError("saved_messages_response_invalid")
        if not 0 < message.id <= _MAX_ID:
            raise CommandRuntimeError("saved_messages_response_invalid")
        ids.append(message.id)
        if isinstance(message, types.MessageEmpty):
            continue
        if not isinstance(message.peer_id, types.PeerUser) or message.peer_id.user_id != owner_id:
            raise CommandRuntimeError("saved_messages_response_invalid")
        if isinstance(message, types.Message):
            content.append(message)
    return content, ids


async def _history_page(
    invoke: Callable[[Any], Awaitable[Any]], *, owner_id: int, key: bytes, query: SavedList,
    expires: int, original_lookup: bool = False,
) -> SavedHistoryResult:
    from telethon.tl import functions, types

    upper, before = 0, 0
    if query.cursor:
        upper, before, signature = cursor_parts(query.cursor)
        if not hmac.compare_digest(signature, _sign(key, "page", owner_id, upper, before)):
            raise CommandRuntimeError("saved_history_cursor_invalid")
    entries: dict[int, SavedHistoryItem] = {}
    ended = False
    for _ in range(2):
        size = query.limit + 2
        response = await invoke(functions.messages.GetHistoryRequest(
            peer=types.InputPeerSelf(), offset_id=before, offset_date=None, add_offset=0,
            limit=size, min_id=0, max_id=0, hash=0,
        ))
        content, ids = _response_messages(response, owner_id=owner_id, limit=size)
        if not ids:
            ended = True
            break
        if before and any(message_id >= before for message_id in ids):
            raise CommandRuntimeError("saved_messages_response_invalid")
        upper = upper or max(ids)
        before = min(ids)
        for message in content:
            if message.id not in entries:
                entries[message.id] = _project(
                    message, owner_id=owner_id, key=key, expires=expires,
                    original_lookup=original_lookup,
                )
        if len(entries) >= query.limit:
            break
    selected = sorted(entries, reverse=True)[:query.limit]
    if selected and len(selected) == query.limit:
        before = selected[-1]
    cursor = None if ended else f"{upper}.{before}.{_sign(key, 'page', owner_id, upper, before)}"
    result = SavedHistoryResult(
        messages=[entries[message_id] for message_id in selected], next_cursor=cursor
    )
    result.validate_for(query)
    return result


async def _exact_saved_message(
    invoke: Callable[[Any], Awaitable[Any]], *, owner_id: int, message_id: int
) -> Any:
    from telethon.tl import functions, types

    # GetMessages is account-wide. Keep the provider request in the self dialog.
    response = await invoke(functions.messages.GetHistoryRequest(
        peer=types.InputPeerSelf(), offset_id=message_id, offset_date=None, add_offset=-1,
        limit=1, min_id=0, max_id=0, hash=0,
    ))
    content, _ = _response_messages(response, owner_id=owner_id, limit=1)
    if len(content) != 1 or content[0].id != message_id:
        raise CommandRuntimeError("saved_history_message_not_found")
    return content[0]


Download = Callable[[Any, int, int], AbstractAsyncContextManager[AsyncIterator[bytes]]]


async def read_saved_history(
    invoke: Callable[[Any], Awaitable[Any]], download: Download | None, *, owner_id: int,
    key: bytes, query: SavedHistoryQuery, original_lookup: bool = False,
) -> SavedHistoryOutput:
    expires = int(utc_now().timestamp()) + MEDIA_REF_TTL
    if isinstance(query, SavedList):
        return await _history_page(
            invoke, owner_id=owner_id, key=key, query=query, expires=expires,
            original_lookup=original_lookup,
        )
    if isinstance(query, SavedMediaRequest):
        expires = int(query.attachment_ref.split(".", 1)[0])
        if int(utc_now().timestamp()) >= expires:
            raise CommandRuntimeError("saved_media_reference_expired")
    message = await _exact_saved_message(invoke, owner_id=owner_id, message_id=query.message_id)
    if not isinstance(query, SavedMediaRequest):
        return SavedHistoryResult(messages=[
            _project(message, owner_id=owner_id, key=key, expires=expires,
                     original_lookup=original_lookup)
        ])
    attachment, status, document = _attachment(
        message, owner_id=owner_id, key=key, expires=expires
    )
    if attachment is None:
        raise CommandRuntimeError(
            "saved_media_protected" if status == "protected" else "saved_media_unavailable"
        )
    if not hmac.compare_digest(attachment.attachment_ref, query.attachment_ref):
        raise CommandRuntimeError("saved_media_reference_invalid")
    offset = query.offset if isinstance(query, SavedMediaPart) else 0
    if offset >= attachment.size:
        raise CommandRuntimeError("saved_media_range_invalid")
    length = (
        min(query.length, attachment.size - offset)
        if isinstance(query, SavedMediaPart) else attachment.size
    )
    data = None
    if length <= MEDIA_BLOCK:
        output = bytearray()
        assert download is not None
        async with download(document, offset, length) as chunks:
            async for chunk in chunks:
                if not chunk:
                    break
                output.extend(chunk[:length - len(output)])
                if len(output) == length:
                    break
        if len(output) != length:
            raise CommandRuntimeError("saved_media_download_incomplete")
        data = base64.b64encode(output).decode("ascii")
    return SavedMediaResult(
        message_id=query.message_id, attachment=attachment, offset=offset, data=data
    )


def media_chunk_size() -> int:
    return _CHUNK_SIZE
