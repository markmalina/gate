"""Read an exact original from a group the connected RU account can access."""

from __future__ import annotations

import base64
import re
import unicodedata
from hashlib import sha256
from typing import Any, Final, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import Field, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import CatalogEntry
from app.personal_telegram.ru_history import (
    HistoryTarget,
    _is_access_error,
    exact_message,
    message_is_protected,
    resolve_history_target,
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


class GroupAttachmentQuery(RxInput):
    message_link: str | None = Field(default=None, min_length=1, max_length=512)
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    peer_id: int | None = Field(default=None, strict=True, gt=-(2**63), lt=0)
    message_id: int | None = Field(default=None, strict=True, ge=1, le=_MAX_MESSAGE_ID)

    @model_validator(mode="after")
    def select_exact_message(self) -> GroupAttachmentQuery:
        selectors = (self.message_link, self.peer_ref, self.peer_id)
        if sum(value is not None for value in selectors) != 1:
            raise ValueError("Select one Telegram link or dialog")
        if (self.message_link is None) != (self.message_id is not None):
            raise ValueError("Pass a message ID only together with a dialog")
        if self.message_link is not None:
            parse_group_message_link(self.message_link)
        return self


class GroupAttachmentRead(RxInput):
    attachment_ref: str = Field(min_length=1, max_length=3200, pattern=r"^[A-Za-z0-9_=-]+$")
    offset: int | None = Field(default=None, strict=True, ge=0, lt=MAX_ATTACHMENT_SIZE)


class GroupAttachmentPart(GroupAttachmentRead):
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


def parse_group_message_link(link: str) -> tuple[int | str, int]:
    url = urlsplit(link)
    if (
        url.scheme != "https" or url.netloc not in {"t.me", "telegram.me"}
        or url.fragment or not re.fullmatch(r"[!-~]+", link)
    ):
        raise ValueError("Expected a Telegram message link")
    parts = url.path.split("/")[1:]
    if parts and parts[0] == "c":
        if len(parts) not in {3, 4} or not re.fullmatch(r"[1-9][0-9]{0,15}", parts[1]):
            raise ValueError("Invalid private Telegram group link")
        peer: int | str = -(10**12 + int(parts[1]))
        numbers = parts[2:]
    else:
        if len(parts) not in {2, 3} or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", parts[0]):
            raise ValueError("Invalid public Telegram group link")
        peer = parts[0]
        numbers = parts[1:]
    params = parse_qs(url.query, keep_blank_values=True, max_num_fields=4)
    if (
        params.keys() - {"thread", "single", "t"}
        or any(len(values) != 1 for values in params.values())
        or ("thread" in params and len(numbers) != 1)
    ):
        raise ValueError("Expected a link identifying one exact group message")
    for value in [*numbers, *params.get("thread", [])]:
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > _MAX_MESSAGE_ID:
            raise ValueError("Invalid Telegram message or topic ID")
    return peer, int(numbers[-1])


def checked_attachment_filename(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    if (
        not name or name in {".", ".."} or name != name.strip()
        or len(name.encode("utf-8")) > 255 or any(char in '/\\' for char in name)
        or any(unicodedata.category(char).startswith("C") for char in name)
    ):
        raise ValueError("Invalid attachment filename")
    return name


async def _group_target(client: Any, selector: int | str) -> HistoryTarget:
    from telethon import utils  # type: ignore[import-untyped]
    from telethon.errors import ChannelPrivateError  # type: ignore[import-untyped]
    from telethon.tl import types  # type: ignore[import-untyped]

    access_hash = None
    if isinstance(selector, str):
        try:
            peer = await client.get_input_entity(selector)
        except (ValueError, TypeError):
            raise CommandRuntimeError(_ACCESS_DENIED) from None
        if not isinstance(peer, types.InputPeerChannel):
            raise CommandRuntimeError(_ACCESS_DENIED)
        kind: Literal["group", "supergroup"] = "supergroup"
        access_hash = peer.access_hash
        peer_id = utils.get_peer_id(peer)
    else:
        peer_id = selector
        raw_id, peer_type = utils.resolve_id(peer_id)
        if peer_type is types.PeerChat and raw_id > 0:
            kind = "group"
        elif peer_type is types.PeerChannel and raw_id > 0:
            kind = "supergroup"
            try:
                peer = await client.get_input_entity(types.PeerChannel(raw_id))
            except (ChannelPrivateError, ValueError):
                # A private link supplies an ID, never a channel access hash.
                async for dialog in client.iter_dialogs(limit=400):
                    if dialog.id == peer_id:
                        peer = dialog.input_entity
                        break
                else:
                    raise CommandRuntimeError("group_attachment_select_dialog") from None
            if not isinstance(peer, types.InputPeerChannel) or peer.channel_id != raw_id:
                raise CommandRuntimeError(_ACCESS_DENIED)
            access_hash = peer.access_hash
        else:
            raise CommandRuntimeError(_ACCESS_DENIED)
    return HistoryTarget(peer_id, CatalogEntry(kind=kind, label=None, folder=None), access_hash)


async def read_group_attachment(
    client: Any, query: GroupAttachmentQuery | GroupAttachmentRead, tokens: RxTokens, *,
    owner_id: int, by_id: int | None, bot_id: int | None, group_peer_id: int | None,
) -> GroupAttachmentReadback:
    from telethon.errors import (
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
            selector, message_id = parse_group_message_link(query.message_link)
            target = await _group_target(client, selector)
        else:
            assert query.message_id is not None
            message_id = query.message_id
            if query.peer_ref is not None:
                target = target_from_peer_ref(query.peer_ref, tokens)
            else:
                assert query.peer_id is not None
                target = await _group_target(client, query.peer_id)
        if target.entry.kind not in _GROUP_KINDS:
            raise CommandRuntimeError(_ACCESS_DENIED)
        dialog = await resolve_history_target(
            client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id, owner_view=True,
        )
        message = await exact_message(client, dialog, message_id)
        if message_is_protected(dialog, message):
            raise CommandRuntimeError(_PROTECTED)
        attachment = _file(message)
        if attachment is None:
            raise CommandRuntimeError(_UNAVAILABLE)
        _, metadata, location = attachment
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
            result.data = await _read_block(client, location, query.offset, size)
        return result
    except CommandRuntimeError as exc:
        if str(exc) in {"history_dialog_unavailable", "history_peer_mismatch"}:
            raise CommandRuntimeError(_ACCESS_DENIED) from None
        if str(exc) == "history_message_not_found":
            raise CommandRuntimeError(_UNAVAILABLE) from None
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


async def _read_block(client: Any, location: Any, offset: int, size: int) -> str:
    if offset % MEDIA_BLOCK or offset >= size:
        raise CommandRuntimeError("group_attachment_offset_invalid")
    size_to_read = min(MEDIA_BLOCK, size - offset)
    chunk_size = media_chunk_size()
    data = bytearray()
    chunks = client.iter_download(
        location, offset=offset, request_size=chunk_size,
        limit=(size_to_read + chunk_size - 1) // chunk_size,
    )
    try:
        async for chunk in chunks:
            data.extend(chunk[:size_to_read - len(data)])
    except (OSError, TimeoutError):
        raise CommandRuntimeError(_INTERRUPTED) from None
    finally:
        await chunks.close()
    if len(data) != size_to_read:
        raise CommandRuntimeError(_INTERRUPTED)
    return base64.b64encode(data).decode("ascii")
