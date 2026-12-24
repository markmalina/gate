"""MTProto operations for the one pinned RU dialog."""

from __future__ import annotations

import base64
import mimetypes
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.local_runtime import _confirmed_message_id
from app.personal_telegram.reply_window import replies
from app.personal_telegram.rx_contract import (
    MAX_MEDIA,
    RX,
    FormatEntity,
    RxHistory,
    RxOpen,
    RxPayload,
)
from app.personal_telegram.saved_messages_history import MEDIA_BLOCK, media_chunk_size


@dataclass(frozen=True, slots=True)
class Upload:
    filename: str
    mime_type: str
    sha256: str
    data: bytes

    def public(self) -> dict[str, str | int]:
        return {
            "filename": self.filename,
            "mime_type": self.mime_type,
            "sha256": self.sha256,
            "size": len(self.data),
        }


class MediaDeliveryUnknown(CommandRuntimeError):
    def __init__(self, acknowledged_ids: list[int]):
        super().__init__("rx_delivery_unknown")
        self.acknowledged_ids = acknowledged_ids


_ENTITY_NAMES = {
    "bold": "MessageEntityBold",
    "italic": "MessageEntityItalic",
    "code": "MessageEntityCode",
    "pre": "MessageEntityPre",
    "blockquote": "MessageEntityBlockquote",
    "spoiler": "MessageEntitySpoiler",
    "text_link": "MessageEntityTextUrl",
}
_MEDIA_NAMES = {
    "MessageMediaGeo": "location",
    "MessageMediaGeoLive": "live_location",
    "MessageMediaVenue": "venue",
    "MessageMediaContact": "contact",
    "MessageMediaDice": "dice",
    "MessageMediaWebPage": "text",
    "MessageMediaEmpty": "text",
}

type Encode = Callable[[dict[str, Any]], str]
type Decode = Callable[[str], dict[str, Any]]


def _stamp(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _entities(entities: list[FormatEntity]) -> list[Any]:
    from telethon.tl import types  # type: ignore[import-untyped]

    result = []
    for entity in entities:
        fields: dict[str, Any] = {}
        if entity.type == "text_link":
            fields["url"] = entity.url
        elif entity.type == "pre":
            fields["language"] = entity.language or ""
        result.append(
            getattr(types, _ENTITY_NAMES[entity.type])(entity.offset, entity.length, **fields)
        )
    return result


def _plain(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    return {
        key: getattr(value, key)
        for key in keys
        if isinstance(getattr(value, key, None), (int, float, str, bool))
    }


def _file(message: Any) -> tuple[str, dict[str, Any], Any] | None:
    from telethon.tl import types

    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        candidates = []
        for variant in media.photo.sizes:
            size = getattr(variant, "size", None)
            if type(size) is not int:
                sizes = getattr(variant, "sizes", None)
                size = sizes[-1] if sizes else 0
            if size:
                candidates.append((size, variant))
        if not candidates:
            return None
        size, variant = max(candidates, key=lambda x: x[0])
        location = types.InputPhotoFileLocation(
            media.photo.id,
            media.photo.access_hash,
            media.photo.file_reference,
            variant.type,
        )
        return (
            "photo",
            {"filename": f"telegram-{message.id}.jpg", "mime_type": "image/jpeg", "size": size},
            location,
        )
    if not isinstance(media, types.MessageMediaDocument) or not isinstance(
        media.document, types.Document
    ):
        return None
    doc = media.document
    kind = "document"
    attrs = {type(a).__name__: a for a in doc.attributes}
    audio, video = attrs.get("DocumentAttributeAudio"), attrs.get("DocumentAttributeVideo")
    extra: dict[str, Any] = {}
    if "DocumentAttributeSticker" in attrs:
        kind = "sticker"
        extra["sticker_format"] = {
            "application/x-tgsticker": "animated",
            "video/webm": "video",
        }.get(doc.mime_type, "static")
    elif video is not None and video.round_message:
        kind = "video_note"
    elif "DocumentAttributeAnimated" in attrs or doc.mime_type == "image/gif":
        kind = "animation"
    elif audio is not None:
        kind = "voice" if audio.voice else "audio"
        extra.update(_plain(audio, ("title", "performer", "duration")))
    elif video is not None:
        kind = "video"
    if video is not None:
        extra.update(_plain(video, ("duration", "w", "h")))
    filename_attr = attrs.get("DocumentAttributeFilename")
    filename = getattr(filename_attr, "file_name", None)
    if filename:
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1][:180]
    return (
        kind,
        {
            "filename": filename
            or f"telegram-{message.id}{mimetypes.guess_extension(doc.mime_type) or '.bin'}",
            "mime_type": doc.mime_type or "application/octet-stream",
            "size": doc.size,
            **extra,
        },
        doc,
    )


def _buttons(message: Any) -> list[list[dict[str, Any]]]:
    types = {
        "KeyboardButtonCallback": "callback",
        "KeyboardButton": "text",
        "KeyboardButtonUrl": "url",
        "KeyboardButtonUrlAuth": "login",
        "KeyboardButtonBuy": "payment",
        "KeyboardButtonGame": "game",
        "KeyboardButtonWebView": "web_app",
        "KeyboardButtonSimpleWebView": "web_app",
    }
    result = []
    for row in getattr(getattr(message, "reply_markup", None), "rows", ()):
        buttons = []
        for button in row.buttons:
            kind = types.get(type(button).__name__, "unsupported_type")
            projected = {"label": button.text, "kind": kind}
            if kind == "url":
                projected["url"] = button.url
            buttons.append(projected)
        result.append(buttons)
    return result


def _project(message: Any, encode: Encode) -> dict[str, Any]:
    media = getattr(message, "media", None)
    media_type = type(media).__name__
    is_service = getattr(message, "action", None) is not None
    protected = bool(getattr(message, "noforwards", False) or getattr(media, "ttl_seconds", None))
    text = getattr(message, "message", "") or ""
    attach = _file(message)
    details: dict[str, Any] = {}
    kind = "text"
    if attach:
        kind, metadata, _ = attach
        if kind == "photo" and getattr(media, "live_photo", False):
            kind = "live_photo"
            video = getattr(media, "video", None)
            if video is not None and type(getattr(video, "size", None)) is int:
                details["live_video"] = {
                    "filename": f"telegram-{message.id}.mp4",
                    "mime_type": "video/mp4",
                    "size": video.size,
                    "status": "protected" if protected else "available",
                }
                if not protected:
                    details["live_video"]["attachment_ref"] = encode(
                        {
                            "message_id": message.id,
                            "size": video.size,
                            "purpose": "attachment",
                            "part": "live_video",
                        }
                    )
        details["attachment"] = {
            **metadata,
            "status": "protected" if protected else "available",
        }
        if not protected:
            details["media_id"] = attach[2].id
            details["attachment"]["attachment_ref"] = encode(
                {
                    "message_id": message.id,
                    "size": metadata["size"],
                    "purpose": "attachment",
                }
            )
    elif media is not None and media_type == "MessageMediaPoll":
        poll = media.poll
        kind = "quiz" if poll.quiz else "poll"
        details.update(
            question=poll.question.text,
            options=[x.text.text for x in poll.answers],
            closed=bool(poll.closed),
            total_voters=getattr(media.results, "total_voters", None),
            results=[
                _plain(v, ("voters", "chosen", "correct"))
                for v in (getattr(media.results, "results", None) or [])
            ],
        )
    elif media is not None:
        kind = _MEDIA_NAMES.get(media_type, "unsupported_type")
        details.update(
            _plain(
                media,
                (
                    "title",
                    "address",
                    "first_name",
                    "last_name",
                    "phone_number",
                    "vcard",
                    "period",
                    "emoticon",
                    "value",
                ),
            )
        )
        if geo := getattr(media, "geo", None):
            details.update(_plain(geo, ("lat", "long", "accuracy_radius")))
    if kind == "unsupported_type" or is_service:
        details["telegram_type"] = type(message.action).__name__ if is_service else media_type
    forward = getattr(message, "fwd_from", None)
    if forward is not None:
        details["forward"] = _plain(forward, ("from_name", "post_author", "channel_post"))
        details["forward"]["date"] = _stamp(getattr(forward, "date", None))
        source = getattr(forward, "from_id", None)
        if source is not None:
            details["forward"]["source_type"] = type(source).__name__
    return {
        "kind": "service" if is_service else kind,
        "message_id": message.id,
        "sent_at": _stamp(message.date),
        "edited_at": _stamp(getattr(message, "edit_date", None)),
        "direction": "ru_to_rx" if message.out else "rx_to_ru",
        "sender": "RU" if message.out else RX,
        "text": text,
        "entities": [
            {
                "type": type(entity).__name__,
                **_plain(entity, ("offset", "length", "url", "language")),
            }
            for entity in (getattr(message, "entities", None) or [])
        ],
        "reply_to": getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None),
        "link_preview": media_type == "MessageMediaWebPage",
        "forwarded": getattr(message, "fwd_from", None) is not None,
        "album_id": str(message.grouped_id) if getattr(message, "grouped_id", None) else None,
        "protected": protected,
        "buttons": _buttons(message),
        **details,
    }


class TelegramRx:
    def __init__(self, client: Any, owner_id: int, bot_id: int, encode: Encode, decode: Decode):
        self.client = client
        self.owner_id = owner_id
        self.bot_id = bot_id
        self.encode = encode
        self.decode = decode
        self.peer: Any = None

    async def resolve(self) -> None:
        from telethon.tl import functions, types

        response = await self.client(
            functions.contacts.ResolveUsernameRequest(RX.removeprefix("@"))
        )
        user = next(
            (u for u in response.users if isinstance(u, types.User) and u.id == self.bot_id), None
        )
        if (
            user is None
            or not user.bot
            or user.access_hash is None
            or not isinstance(response.peer, types.PeerUser)
            or response.peer.user_id != self.bot_id
        ):
            raise CommandRuntimeError("rx_peer_mismatch")
        self.peer = types.InputPeerUser(user.id, user.access_hash)

    def verify(self, message: Any) -> bool:
        from telethon.tl import types

        if not isinstance(message, (types.Message, types.MessageService)):
            return False
        if (
            not isinstance(message.peer_id, types.PeerUser)
            or message.peer_id.user_id != self.bot_id
        ):
            return False
        sender = message.from_id
        return sender is None or (
            isinstance(sender, types.PeerUser)
            and sender.user_id == (self.owner_id if message.out else self.bot_id)
        )

    async def get(self, message_id: int) -> Any:
        msg = await self.client.get_messages(self.peer, ids=message_id)
        if not self.verify(msg) or msg.id != message_id:
            raise CommandRuntimeError("rx_message_not_found")
        return msg

    async def history(self, query: RxHistory) -> dict[str, Any]:
        if query.message_id is not None:
            msg = await self.get(query.message_id)
            if query.edited_after is not None:
                edited = getattr(msg, "edit_date", None)
                if edited is None or edited.timestamp() <= query.edited_after:
                    return {"state": "awaiting_reply", "messages": []}
            return {"state": "ok", "messages": [_project(msg, self.encode)], "next_cursor": None}
        if query.after_id is not None:
            return await replies(
                self, peer_id=self.bot_id, after=query.after_id, limit=query.limit,
                cursor=query.cursor, encode=self.encode, decode=self.decode,
                project=lambda m: _project(m, self.encode), search=query.search,
            )
        cursor = self.decode(query.cursor) if query.cursor else {}
        if cursor and (
            cursor.get("purpose") != "history"
            or cursor.get("search") != query.search
            or cursor.get("after_id") != query.after_id
        ):
            raise CommandRuntimeError("rx_cursor_invalid")
        snapshot = int(cursor.get("snapshot", 0))
        if not snapshot:
            recent = await self.client.get_messages(self.peer, limit=1)
            snapshot = recent[0].id if recent and self.verify(recent[0]) else 0
        messages = await self.client.get_messages(
            self.peer,
            limit=query.limit + 1,
            # Telethon combines offset_id and max_id with max() for descending
            # history. Use a single exclusive boundary for the frozen snapshot.
            offset_id=min(snapshot + 1, int(cursor.get("before", snapshot + 1))),
            min_id=query.after_id or 0,
            search=query.search,
        )
        visible = [
            m
            for m in messages[: query.limit]
            if self.verify(m)
        ]
        next_cursor = None
        if len(messages) > query.limit:
            next_cursor = self.encode(
                {
                    "purpose": "history",
                    "snapshot": snapshot,
                    "before": messages[query.limit - 1].id,
                    "search": query.search,
                    "after_id": query.after_id,
                }
            )
        return {
            "state": "ok",
            "messages": [_project(m, self.encode) for m in visible],
            "next_cursor": next_cursor,
        }

    async def open(self, query: RxOpen, *, read_bytes: bool) -> dict[str, Any]:
        ref = self.decode(query.attachment_ref)
        return await self._open_attachment(query, ref, read_bytes=read_bytes)

    async def _open_attachment(
        self, query: RxOpen, ref: dict[str, Any], *, read_bytes: bool,
    ) -> dict[str, Any]:
        if ref.get("purpose") != "attachment" or ref.get("message_id") != query.message_id:
            raise CommandRuntimeError("rx_attachment_invalid")
        msg = await self.get(query.message_id)
        if (
            getattr(msg, "noforwards", False) or getattr(msg, "ttl_period", None)
            or getattr(getattr(msg, "media", None), "ttl_seconds", None)
        ):
            raise CommandRuntimeError("rx_attachment_protected")
        attach = _file(msg)
        if ref.get("part") == "live_video" and getattr(msg.media, "live_photo", False):
            video = getattr(msg.media, "video", None)
            if video is not None:
                attach = (
                    "video",
                    {
                        "filename": f"telegram-{msg.id}.mp4",
                        "mime_type": "video/mp4",
                        "size": getattr(video, "size", 0),
                    },
                    video,
                )
        if not attach or attach[1]["size"] != ref.get("size"):
            raise CommandRuntimeError("rx_attachment_unavailable")
        _, metadata, location = attach
        if "media_id" in ref and location.id != ref["media_id"]:
            raise CommandRuntimeError("rx_attachment_unavailable")
        size = metadata["size"]
        if not 0 < size <= MAX_MEDIA:
            raise CommandRuntimeError("rx_attachment_size_limit")
        if not read_bytes:
            return {
                "state": "ok",
                "message_id": msg.id,
                "attachment_ref": query.attachment_ref,
                **metadata,
            }
        if query.offset % MEDIA_BLOCK or query.offset >= size:
            raise CommandRuntimeError("rx_attachment_offset_invalid")
        chunk_size = media_chunk_size()
        remaining = min(size - query.offset, MEDIA_BLOCK)
        data = bytearray()
        blocks = self.client.iter_download(
            location,
            offset=query.offset,
            request_size=chunk_size,
            limit=(remaining + chunk_size - 1) // chunk_size,
        )
        try:
            async for block in blocks:
                data.extend(block[: remaining - len(data)])
        finally:
            await blocks.close()
        if len(data) != remaining:
            raise CommandRuntimeError("rx_attachment_unavailable")
        return {"offset": query.offset, "size": size, "base64": base64.b64encode(data).decode()}

    async def button(self, payload: RxPayload) -> tuple[Any, Any, dict[str, str]]:
        from telethon.tl import types

        assert payload.button_message_id is not None
        msg = await self.get(payload.button_message_id)
        if msg.out:
            raise CommandRuntimeError("rx_button_wrong_sender")
        try:
            row, col = payload.button_row, payload.button_column
            button = msg.reply_markup.rows[row].buttons[col]
        except (AttributeError, IndexError):
            raise CommandRuntimeError("rx_button_not_found") from None
        if not isinstance(button, (types.KeyboardButton, types.KeyboardButtonCallback)):
            raise CommandRuntimeError("rx_button_separate_action_required")
        display = _buttons(msg)[row][col]
        if isinstance(button, types.KeyboardButtonCallback):
            import hashlib

            display["callback_sha256"] = hashlib.sha256(button.data).hexdigest()
        return msg, button, display

    async def send(
        self,
        payload: RxPayload,
        files: list[Upload],
        random_ids: list[int],
        expected_button: dict[str, str] | None,
        acknowledge: Callable[[list[int]], Awaitable[None]] | None = None,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[list[int], dict[str, Any]]:
        from telethon.tl import functions, types

        reply_to = None
        if payload.reply_to is not None:
            await self.get(payload.reply_to)
            reply_to = types.InputReplyToMessage(payload.reply_to)
        if payload.kind == "button":
            msg, button, display = await self.button(payload)
            if display != expected_button:
                raise CommandRuntimeError("rx_button_changed")
            if isinstance(button, types.KeyboardButtonCallback):
                result = await self.client(
                    functions.messages.GetBotCallbackAnswerRequest(
                        peer=self.peer,
                        msg_id=msg.id,
                        data=button.data,
                    )
                )
                return [], {
                    "callback": True,
                    "callback_text": getattr(result, "message", None),
                    "source_message_id": msg.id,
                }
            payload = RxPayload(kind="text", text=button.text)
        if payload.kind == "text":
            request = functions.messages.SendMessageRequest(
                self.peer,
                payload.text,
                no_webpage=not payload.preview,
                random_id=random_ids[0],
                reply_to=reply_to,
                entities=_entities(payload.entities),
            )
        elif payload.kind == "album":
            grouped = []
            for part, file, random_id in zip(payload.items, files, random_ids, strict=True):
                media = await self.upload(part.kind, part.duration, part.width, part.height, file)
                uploaded = await self.client(
                    functions.messages.UploadMediaRequest(self.peer, media)
                )
                from telethon import utils  # type: ignore[import-untyped]

                grouped.append(
                    types.InputSingleMedia(
                        utils.get_input_media(uploaded), part.caption, random_id=random_id
                    )
                )
            request = functions.messages.SendMultiMediaRequest(
                self.peer, grouped, reply_to=reply_to
            )
        else:
            if payload.kind == "live_photo":
                photo = await self.upload_handle(files[0])
                video = await self.upload(
                    "video", payload.duration, payload.width, payload.height, files[1]
                )
                uploaded = await self.client(
                    functions.messages.UploadMediaRequest(self.peer, video)
                )
                doc = getattr(uploaded, "document", None)
                if not isinstance(doc, types.Document):
                    raise CommandRuntimeError("rx_live_photo_video_invalid")
                media = types.InputMediaUploadedPhoto(
                    photo,
                    live_photo=True,
                    video=types.InputDocument(doc.id, doc.access_hash, doc.file_reference),
                )
                caption = payload.text
            elif files:
                media = await self.upload(
                    payload.kind, payload.duration, payload.width, payload.height, files[0]
                )
                caption = payload.text
            else:
                media = self.structured_media(payload)
                caption = ""
            request = functions.messages.SendMediaRequest(
                self.peer,
                media,
                caption,
                random_id=random_ids[0],
                reply_to=reply_to,
                entities=_entities(payload.entities) if caption else None,
            )
        if before_send is not None:
            await before_send()
        result = await self.client(request)
        ids = [_confirmed_message_id(result, i) for i in random_ids]
        confirmed = [i for i in ids if i is not None and ids.count(i) == 1]
        if confirmed and acknowledge is not None:
            await acknowledge(confirmed)
        if len(confirmed) != len(ids):
            raise MediaDeliveryUnknown(confirmed)
        try:
            verified = [await self.get(message_id) for message_id in confirmed]
        except (CommandRuntimeError, OSError, TimeoutError) as error:
            raise MediaDeliveryUnknown(confirmed) from error
        if not all(m.out for m in verified):
            raise MediaDeliveryUnknown(confirmed)
        return confirmed, {}

    async def upload_handle(self, file: Upload) -> Any:
        return await self.client.upload_file(file.data, file_name=file.filename)

    async def upload(self, kind: str, duration: int, width: int, height: int, file: Upload) -> Any:
        from telethon.tl import types

        handle = await self.upload_handle(file)
        if kind == "photo":
            return types.InputMediaUploadedPhoto(handle)
        attrs: list[Any] = [types.DocumentAttributeFilename(file.filename)]
        if kind in {"video", "video_note", "animation"}:
            attrs.append(
                types.DocumentAttributeVideo(
                    duration,
                    width,
                    height,
                    round_message=kind == "video_note",
                    supports_streaming=kind == "video",
                )
            )
        if kind == "animation":
            attrs.append(types.DocumentAttributeAnimated())
        if kind in {"audio", "voice"}:
            attrs.append(types.DocumentAttributeAudio(duration, voice=kind == "voice"))
        if kind == "sticker":
            attrs.append(types.DocumentAttributeSticker("🙂", types.InputStickerSetEmpty()))
        mime_type = file.mime_type
        extension = PurePosixPath(file.filename).suffix.casefold()
        if kind == "voice" and extension in {".ogg", ".oga", ".opus"} and (
            file.data[:4] == b"OggS"
        ):
            mime_type = "audio/ogg"
        elif kind == "sticker" and extension == ".tgs" and file.data.startswith(b"\x1f\x8b"):
            mime_type = "application/x-tgsticker"
        return types.InputMediaUploadedDocument(
            handle,
            mime_type,
            attrs,
            nosound_video=kind in {"video", "video_note"},
            force_file=kind == "document",
        )

    @staticmethod
    def structured_media(payload: RxPayload) -> Any:
        from telethon.tl import types

        kind = payload.kind
        if kind == "dice":
            return types.InputMediaDice(payload.emoji)
        if kind == "contact":
            return types.InputMediaContact(payload.phone, payload.first_name, payload.last_name, "")
        if kind in {"poll", "quiz"}:
            options = [
                types.PollAnswer(text=types.TextWithEntities(option, []), option=bytes([i]))
                for i, option in enumerate(payload.options)
            ]
            poll = types.Poll(
                0, types.TextWithEntities(payload.text, []), options, hash=0, quiz=kind == "quiz"
            )
            correct = payload.correct_option
            return types.InputMediaPoll(
                poll, correct_answers=[correct] if correct is not None else None
            )
        geo = types.InputGeoPoint(payload.latitude, payload.longitude)
        if kind == "venue":
            return types.InputMediaVenue(geo, payload.title, payload.address, "", "", "")
        if kind == "live_location":
            return types.InputMediaGeoLive(geo, period=payload.live_period)
        return types.InputMediaGeoPoint(geo)
