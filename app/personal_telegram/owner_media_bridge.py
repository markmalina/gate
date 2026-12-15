"""Send and download files only within the verified owner dialogs."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

from app.personal_telegram.by_bridge import ByBridge, ByCall, GroupBridge
from app.personal_telegram.by_telegram import OwnerTelegramDialog
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.owner_media_contract import (
    OWNER_MEDIA_CHUNK,
    OwnerMediaExecute,
    OwnerMediaFind,
    OwnerMediaOpen,
    OwnerMediaResult,
    OwnerMediaSend,
    OwnerMediaTarget,
)
from app.personal_telegram.rx_contract import MAX_MEDIA
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxOperations,
    RxTokens,
    canonical,
    download_work_files,
)
from app.personal_telegram.rx_telegram import MediaDeliveryUnknown, TelegramRx, Upload, _file

_TELEGRAM_MEDIA_REJECTIONS = {
    "ALBUM_PHOTOS_TOO_MANY", "CHAT_SEND_AUDIOS_FORBIDDEN", "CHAT_SEND_DOCS_FORBIDDEN",
    "CHAT_SEND_GIFS_FORBIDDEN", "CHAT_SEND_MEDIA_FORBIDDEN", "CHAT_SEND_PHOTOS_FORBIDDEN",
    "CHAT_SEND_ROUNDVIDEOS_FORBIDDEN", "CHAT_SEND_STICKERS_FORBIDDEN",
    "CHAT_SEND_VIDEOS_FORBIDDEN", "CHAT_SEND_VOICES_FORBIDDEN", "CHAT_WRITE_FORBIDDEN",
    "DOCUMENT_INVALID", "FILE_PARTS_INVALID", "MEDIA_EMPTY", "MEDIA_INVALID",
    "MULTI_MEDIA_TOO_LONG", "PHOTO_INVALID", "VIDEO_CONTENT_TYPE_INVALID", "VIDEO_FILE_INVALID",
}


class OwnerMediaTransport(TelegramRx):
    """Reuse the file transport with a peer resolved and verified by the owner worker."""

    def __init__(self, dialog: OwnerTelegramDialog, tokens: RxTokens):
        self.dialog = dialog
        self.client = dialog.client
        self.peer = dialog.peer
        self.tokens = tokens
        self.encode = tokens.encode
        self.decode = tokens.decode

    async def get(self, message_id: int) -> Any:
        return await self.dialog.get(message_id)

    async def describe(self, message_id: int) -> dict[str, Any]:
        message = await self.get(message_id)
        return self.attachment(message)

    def attachment(self, message: Any) -> dict[str, Any]:
        if self.dialog.project(message)["protected"]:
            raise CommandRuntimeError("owner_attachment_protected")
        attachment = _file(message)
        if attachment is None:
            raise CommandRuntimeError("owner_attachment_unavailable")
        kind, metadata, location = attachment
        if not 0 < metadata["size"] <= MAX_MEDIA:
            raise CommandRuntimeError("owner_attachment_size_limit")
        return {
            **metadata, "kind": kind, "message_id": message.id, "peer_id": self.dialog.peer_id,
            "attachment_ref": self.encode({
                "purpose": "attachment", "message_id": message.id, "size": metadata["size"],
                "media_id": location.id,
            }),
        }

    async def open_owner(self, query: OwnerMediaOpen, *, read_bytes: bool) -> dict[str, Any]:
        if self.dialog.restricted_history:
            raise CommandRuntimeError("owner_attachment_protected")
        if read_bytes:
            ref = self.tokens.decode_owner_attachment(query.attachment_ref)
            result = await self._open_attachment(query, ref, read_bytes=True)
        else:
            result = await self.open(query, read_bytes=False)
        return {**result, "peer_id": self.dialog.peer_id}


def _digest(
    query: OwnerMediaSend, files: list[Upload] | None = None, *, legacy: bool = False,
) -> str:
    normalized = {
        "peer_id": query.peer_id, "payload": query.payload.model_dump(mode="json"),
        "bytes": None if files is None else [file.public() for file in files],
    }
    if legacy:
        normalized["files"] = [file.model_dump(exclude={"download_url"}) for file in query.files]
    return hashlib.sha256(canonical(normalized)).hexdigest()


def _bind_approved_metadata(files: list[Upload], approved: list[dict[str, Any]]) -> list[Upload]:
    if len(files) != len(approved):
        raise CommandRuntimeError("owner_media_approval_changed")
    bound = []
    for file, preview in zip(files, approved, strict=True):
        if file.sha256 != preview["sha256"] or len(file.data) != preview["size"]:
            raise CommandRuntimeError("owner_media_approval_changed")
        bound.append(replace(file, filename=preview["filename"], mime_type=preview["mime_type"]))
    return bound


class OwnerMediaBridge:
    def __init__(
        self, peer_id: int, journal: RxOperations, with_telegram: ByCall, hosts: tuple[str, ...],
    ):
        self.peer_id = peer_id
        self.journal = journal
        self.with_telegram = with_telegram
        self.hosts = hosts
        self.direction = "ru_to_by_media" if peer_id > 0 else "ru_to_group_media"

    def receipt(self, result: dict[str, Any]) -> dict[str, Any]:
        if result["state"] == "running" or result.get("error") == "rx_delivery_unknown":
            result = {**result, "state": "unknown", "error": "owner_media_delivery_unknown"}
        return {**result, "peer_id": self.peer_id}

    async def call(self, name: str, query: OwnerMediaTarget) -> dict[str, Any]:
        if query.peer_id != self.peer_id:
            raise CommandRuntimeError("owner_media_peer_mismatch")
        tokens = self.journal.tokens
        if isinstance(query, OwnerMediaFind):
            attachment = await self.with_telegram(
                lambda tg: OwnerMediaTransport(tg, tokens).describe(query.message_id),
            )
            return {"state": "ok", **attachment}
        if isinstance(query, OwnerMediaOpen):
            return await self.with_telegram(lambda tg: OwnerMediaTransport(tg, tokens).open_owner(
                query, read_bytes=name == OWNER_MEDIA_CHUNK,
            ))
        if isinstance(query, OwnerMediaResult):
            return self.receipt(await self.journal.get(UUID(hex=query.operation_id[6:])))
        if not isinstance(query, OwnerMediaSend):
            raise CommandRuntimeError("owner_media_invalid_arguments")
        if isinstance(query, OwnerMediaExecute):
            return await self.execute(query)
        await self.with_telegram(lambda tg: tg.check_write(query.payload.reply_to))
        files = await download_work_files(query, self.hosts)
        manifest = [file.public() for file in files]
        operation = uuid4()
        return {
            "state": "prepared", "operation_id": "media_" + operation.hex,
            "approval": tokens.encode({
                "purpose": "owner-media-v2", "operation": operation.hex,
                "request": _digest(query), "digest": _digest(query, files), "files": manifest,
            }),
            "peer_id": self.peer_id, "direction": self.direction,
            "payload": query.payload.model_dump(mode="json", exclude_defaults=True),
            "files": manifest,
        }

    async def execute(self, query: OwnerMediaExecute) -> dict[str, Any]:
        from telethon.errors import (  # type: ignore[import-untyped]
            FloodWaitError,
            RPCError,
            SlowModeWaitError,
        )

        ticket = self.journal.tokens.decode(query.approval)
        purpose = ticket.get("purpose")
        legacy = purpose == "owner-media"
        if purpose not in {"owner-media", "owner-media-v2"} or (
            ticket.get("request") != _digest(query, legacy=legacy)
        ):
            raise CommandRuntimeError("owner_media_approval_changed")
        operation = UUID(hex=ticket["operation"])
        try:
            return self.receipt(await self.journal.get(operation))
        except CommandRuntimeError as exc:
            if str(exc) != "rx_operation_not_found":
                raise
        files = await download_work_files(query, self.hosts)
        if not legacy:
            # Work can issue new file references and optional metadata on each call.
            files = _bind_approved_metadata(files, ticket["files"])
        if ticket.get("digest") != _digest(query, files, legacy=legacy):
            raise CommandRuntimeError("owner_media_approval_changed")
        kind = query.payload.kind
        count = len(query.payload.items) if kind == "album" else 1
        existing = await self.journal.reserve(
            operation, ticket["digest"], self.direction, count, kind,
        )
        if existing is not None:
            return self.receipt(existing)

        async def send(dialog: OwnerTelegramDialog) -> list[int]:
            await dialog.check_write(query.payload.reply_to)
            adapter = OwnerMediaTransport(dialog, self.journal.tokens)
            ids, _ = await adapter.send(
                query.payload, files, self.journal.random_ids(operation, count), None,
                lambda ids: self.journal.acknowledge_ids(operation, ids),
            )
            return ids

        retry_after = None
        state = "unknown"
        code: str | None = "owner_media_delivery_unknown"
        details = None
        try:
            ids = await self.with_telegram(send)
            state, code = "succeeded", None
            details = {"telegram_message_ids": ids, "files": [file.public() for file in files]}
        except MediaDeliveryUnknown as exc:
            details = {"telegram_acknowledged_ids": exc.acknowledged_ids}
        except CommandRuntimeError as exc:
            if str(exc) in ByBridge.pre_send_errors | GroupBridge.pre_send_errors:
                state, code = "rejected", str(exc)
        except (FloodWaitError, SlowModeWaitError) as wait:
            retry_after = wait.seconds
            state = "rejected"
            code = RU_TEXT_SLOW_MODE if isinstance(wait, SlowModeWaitError) else RU_TEXT_FLOOD_WAIT
        except RPCError as exc:
            if exc.message in _TELEGRAM_MEDIA_REJECTIONS:
                state, code = "rejected", "owner_media_telegram_denied"
                details = {"telegram_error": exc.message}
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            final = await self.journal.finish(
                operation, state=state, code=code, details=details, retry_after=retry_after,
            )
        return self.receipt(final)
