"""Read exact group attachments and incoming private documents in Telegram RU."""

from __future__ import annotations

import base64
import re
import unicodedata
from contextlib import suppress
from hashlib import sha256
from typing import Any, Final, Literal

from pydantic import Field, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.ru_history import (
    HistoryTarget,
    _is_access_error,
    exact_message,
    message_protection_reason,
    parse_group_message_link,
    resolve_group_target,
    resolve_history_target,
    target_from_message_ref,
    target_from_peer_ref,
)
from app.personal_telegram.rx_contract import RxInput
from app.personal_telegram.rx_operations import RxTokens, canonical
from app.personal_telegram.rx_telegram import _file
from app.personal_telegram.saved_messages_history import MEDIA_BLOCK, media_chunk_size

ATTACHMENT_TOOL = "gate_personal_ru_group_attachment"
ATTACHMENT_PART_TOOL = "gate_personal_ru_group_attachment_part"
ATTACHMENT_READ = "gate_personal_ru_group_attachment_read"
ATTACHMENT_PATH = "/mcp/personal/ru-group-attachment"
ATTACHMENT_REF_HEADER: Final = "X-Gate-Attachment-Ref"
MAX_ATTACHMENT_SIZE = 4 * 1024**3
ATTACHMENT_PART_BYTES = 128 * 1024
_MAX_MESSAGE_ID = 2**31 - 1
_GROUP_KINDS = {"group", "supergroup"}
_REF_PURPOSE = "ru-group-attachment-v1"
_UNAVAILABLE = "group_attachment_unavailable"
_ACCESS_DENIED = "group_attachment_access_denied"
_INTERRUPTED = "group_attachment_interrupted"
_PROTECTED = "group_attachment_protected"
ATTACHMENT_PROTECTION_MESSAGES = {
    _PROTECTED: "Telegram запретил выдачу оригинала вложения.",
    f"{_PROTECTED}_chat": "Telegram ограничил скачивание в этом чате.",
    f"{_PROTECTED}_message": "Telegram защитил это сообщение от скачивания.",
    f"{_PROTECTED}_chat_and_message": "Telegram включил защиту чата и отдельного сообщения.",
    f"{_PROTECTED}_temporary": "Telegram пометил сообщение или вложение как временное.",
}
ATTACHMENT_FAILURE_MESSAGES = {
    **ATTACHMENT_PROTECTION_MESSAGES,
    _ACCESS_DENIED: "У аккаунта Telegram RU нет доступа к выбранному вложению.",
    "group_attachment_message_not_found": "Telegram не вернул выбранное сообщение.",
    _UNAVAILABLE: "Gate не подтвердил наличие доступного оригинала вложения.",
    "group_attachment_select_dialog": "Выберите диалог в каталоге Telegram RU.",
}


class GroupAttachmentQuery(RxInput):
    message_link: str | None = Field(default=None, min_length=1, max_length=512)
    message_ref: str | None = Field(default=None, min_length=1, max_length=3200)
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    peer_id: int | None = Field(default=None, strict=True, gt=-(2**63), lt=0)
    message_id: int | None = Field(default=None, strict=True, ge=1, le=_MAX_MESSAGE_ID)

    @model_validator(mode="after")
    def select_exact_message(self) -> GroupAttachmentQuery:
        selectors = (self.message_link, self.message_ref, self.peer_ref, self.peer_id)
        if sum(value is not None for value in selectors) != 1:
            raise ValueError("Select one Telegram link or dialog")
        if (self.peer_ref is not None or self.peer_id is not None) != (self.message_id is not None):
            raise ValueError("Pass a message ID only together with a dialog")
        if self.message_link is not None:
            parse_group_message_link(self.message_link)
        return self


class _AttachmentReference(RxInput):
    attachment_ref: str = Field(min_length=1, max_length=3200, pattern=r"^[A-Za-z0-9_=-]+$")


class GroupAttachmentRead(_AttachmentReference):
    # Older Gate callers omit length and still receive a whole HTTP block.
    offset: int | None = Field(default=None, strict=True, ge=0, lt=MAX_ATTACHMENT_SIZE)
    length: int = Field(
        default=MEDIA_BLOCK, strict=True, ge=1, le=MEDIA_BLOCK, multiple_of=ATTACHMENT_PART_BYTES,
    )


class GroupAttachmentPart(_AttachmentReference):
    offset: int = Field(
        default=0, strict=True, ge=0, lt=MAX_ATTACHMENT_SIZE, multiple_of=ATTACHMENT_PART_BYTES,
    )


class GroupAttachmentPartData(RxInput):
    offset: int = Field(strict=True, ge=0, lt=MAX_ATTACHMENT_SIZE)
    size: int = Field(strict=True, ge=1, le=MAX_ATTACHMENT_SIZE)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    data: str = Field(min_length=4, max_length=4 * ((ATTACHMENT_PART_BYTES + 2) // 3))


class GroupAttachment(RxInput):
    state: Literal["ok"] = "ok"
    message_id: int = Field(strict=True, ge=1, le=_MAX_MESSAGE_ID)
    attachment_ref: str = Field(min_length=1, max_length=3200, pattern=r"^[A-Za-z0-9_=-]+$")
    filename: str = Field(min_length=1, max_length=180)
    mime_type: str = Field(pattern=r"^[a-z0-9.+-]{1,63}/[a-z0-9.+-]{1,63}$")
    size: int = Field(strict=True, ge=1, le=MAX_ATTACHMENT_SIZE)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class GroupAttachmentMetadata(GroupAttachment):
    download_url: str
    download_ref_header: Literal["X-Gate-Attachment-Ref"] = ATTACHMENT_REF_HEADER


class GroupAttachmentReadback(GroupAttachment):
    offset: int | None = Field(default=None, strict=True, ge=0, lt=MAX_ATTACHMENT_SIZE)
    data: str | None = Field(default=None, max_length=4 * ((MEDIA_BLOCK + 2) // 3))


def checked_attachment_filename(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    if (
        not name or name in {".", ".."} or name != name.strip()
        or len(name.encode("utf-8")) > 255 or any(char in '/\\' for char in name)
        or any(unicodedata.category(char).startswith("C") for char in name)
    ):
        raise ValueError("Invalid attachment filename")
    return name


async def read_group_attachment(
    client: Any, query: GroupAttachmentQuery | GroupAttachmentRead, tokens: RxTokens, *,
    owner_id: int, by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    owner_media: bool = False,
) -> GroupAttachmentReadback:
    from telethon.errors import (  # type: ignore[import-untyped]
        ChatForwardsRestrictedError,
        FileIdInvalidError,
        FileReferenceExpiredError,
        FilerefUpgradeNeededError,
        LocationInvalidError,
        MessageIdInvalidError,
        RPCError,
        UsernameInvalidError,
        UsernameNotOccupiedError,
    )

    ref: dict[str, Any] | None = None
    try:
        if isinstance(query, GroupAttachmentRead):
            try:
                ref = tokens.decode(query.attachment_ref)
                if ref["purpose"] != _REF_PURPOSE or type(ref["id"]) is not int:
                    raise ValueError("Unexpected group attachment reference")
                target, message_id = HistoryTarget.load(ref["target"]), ref["id"]
            except (CommandRuntimeError, ValueError, KeyError, TypeError):
                raise CommandRuntimeError("group_attachment_ref_invalid_or_expired") from None
        elif query.message_link is not None:
            selector, message_id, _ = parse_group_message_link(query.message_link)
            target = await resolve_group_target(client, selector)
        elif query.message_ref is not None:
            target, message_id = target_from_message_ref(query.message_ref, tokens)
        else:
            assert query.message_id is not None
            message_id = query.message_id
            if query.peer_ref is not None:
                target = target_from_peer_ref(query.peer_ref, tokens)
            else:
                assert query.peer_id is not None
                target = await resolve_group_target(client, query.peer_id)
        private_dialog = target.entry.kind == "person"
        if not private_dialog and target.entry.kind not in _GROUP_KINDS and not (
            owner_media and target.entry.kind in {"saved", "bot"}
        ):
            raise CommandRuntimeError(_ACCESS_DENIED)
        dialog = await resolve_history_target(
            client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id, owner_view=True,
        )
        message = await exact_message(client, dialog, message_id)
        if private_dialog and not owner_media and getattr(message, "out", False):
            raise CommandRuntimeError(_ACCESS_DENIED)
        protection = message_protection_reason(dialog, message)
        if protection is not None:
            raise CommandRuntimeError(f"{_PROTECTED}_{protection}")
        attachment = _file(message)
        if attachment is None:
            raise CommandRuntimeError(_UNAVAILABLE)
        kind, metadata, location = attachment
        if private_dialog and not owner_media and kind != "document":
            raise CommandRuntimeError(_UNAVAILABLE)
        size = metadata["size"]
        if type(size) is not int or not 0 < size <= MAX_ATTACHMENT_SIZE:
            raise CommandRuntimeError(_UNAVAILABLE)
        try:
            filename = checked_attachment_filename(metadata["filename"])
        except (ValueError, UnicodeError):
            raise CommandRuntimeError("group_attachment_filename_invalid") from None
        mime_type = metadata["mime_type"].lower()
        if not re.fullmatch(r"[a-z0-9.+-]{1,63}/[a-z0-9.+-]{1,63}", mime_type):
            mime_type = "application/octet-stream"
        version = sha256(canonical([
            tokens.audience, target.peer_id, message_id, location.id,
            getattr(location, "thumb_size", None), size, filename, mime_type,
        ])).hexdigest()
        if ref is not None and ref.get("version") != version:
            raise CommandRuntimeError(_UNAVAILABLE)
        result = GroupAttachmentReadback(
            message_id=message_id, filename=filename, mime_type=mime_type, size=size,
            version=version,
            attachment_ref=(
                query.attachment_ref if isinstance(query, GroupAttachmentRead)
                else tokens.encode({
                    "purpose": _REF_PURPOSE, "target": target.dump(), "id": message_id,
                    "version": version,
                })
            ),
        )
        if isinstance(query, GroupAttachmentRead) and query.offset is not None:
            result.offset = query.offset
            result.data = await _read_block(client, location, query.offset, size, query.length)
        return result
    except CommandRuntimeError as exc:
        if str(exc) in {"history_dialog_unavailable", "history_peer_mismatch"}:
            raise CommandRuntimeError(_ACCESS_DENIED) from None
        if str(exc) == "history_message_not_found":
            raise CommandRuntimeError("group_attachment_message_not_found") from None
        if str(exc) == "history_reselect_dialog":
            raise CommandRuntimeError("group_attachment_select_dialog") from None
        raise
    except (UsernameInvalidError, UsernameNotOccupiedError):
        raise CommandRuntimeError(_ACCESS_DENIED) from None
    except ChatForwardsRestrictedError:
        raise CommandRuntimeError(_PROTECTED) from None
    except (FileIdInvalidError, LocationInvalidError, MessageIdInvalidError):
        raise CommandRuntimeError(_UNAVAILABLE) from None
    except (FileReferenceExpiredError, FilerefUpgradeNeededError):
        raise CommandRuntimeError(_INTERRUPTED) from None
    except RPCError as exc:
        if _is_access_error(exc):
            raise CommandRuntimeError(_ACCESS_DENIED) from None
        raise


async def _read_block(client: Any, location: Any, offset: int, size: int, length: int) -> str:
    if offset % ATTACHMENT_PART_BYTES or offset >= size:
        raise CommandRuntimeError("group_attachment_offset_invalid")
    size_to_read = min(length, size - offset)
    chunk_size = media_chunk_size()
    data = bytearray()
    chunks = client.iter_download(
        location, offset=offset, request_size=chunk_size,
        limit=(size_to_read + chunk_size - 1) // chunk_size,
    )
    try:
        try:
            async for chunk in chunks:
                data.extend(chunk[:size_to_read - len(data)])
                if len(data) == size_to_read:
                    break
        except BaseException:
            # Telethon 1.44 close() can fail if sender acquisition failed first.
            # Preserve the original access, transport or cancellation error.
            with suppress(Exception):
                await chunks.close()
            raise
        else:
            await chunks.close()
    except OSError:
        raise CommandRuntimeError(_INTERRUPTED) from None
    if len(data) != size_to_read:
        raise CommandRuntimeError(_INTERRUPTED)
    return base64.b64encode(data).decode("ascii")
