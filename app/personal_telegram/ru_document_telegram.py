"""Upload and verify MTProto files in exact private dialogs."""

from datetime import UTC, datetime
from typing import Any

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.local_runtime import _confirmed_message_id
from app.personal_telegram.ru_history import (
    HistoryTarget,
    ResolvedHistory,
    exact_message,
    matches_message,
)
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.ru_video_metadata import VideoMetadata
from app.personal_telegram.rx_telegram import Upload

_HISTORY_LIMIT = 40


class TelegramRuDocuments:
    def __init__(self, telegram: TelegramRuText, *, video: bool = False) -> None:
        self.telegram = telegram
        self.client = telegram.client
        self.video = video

    async def resolve(self, target: HistoryTarget) -> tuple[ResolvedHistory, dict[str, Any]]:
        from telethon.tl import types  # type: ignore[import-untyped]

        kind = "person" if self.video else "bot"
        if target.peer_id == self.telegram.excluded_id:
            raise CommandRuntimeError("by_sender_recipient_excluded")
        if target.entry.kind != kind:
            raise CommandRuntimeError(
                "ru_video_person_required" if self.video else "ru_document_bot_required"
            )
        dialog = await self.telegram.resolve_readback(target)
        user = await self.client.get_entity(dialog.peer)
        if (
            not isinstance(user, types.User) or bool(user.bot) != (kind == "bot")
            or user.deleted or user.id != target.peer_id
        ):
            raise CommandRuntimeError("ru_text_peer_unavailable")
        if self.telegram.excluded_username and (
            "@" + (user.username or "").casefold()
        ) == self.telegram.excluded_username.casefold():
            raise CommandRuntimeError("by_sender_recipient_excluded")
        return dialog, {
            "username": user.username,
            "display_name": " ".join(
                name for name in (user.first_name, user.last_name) if name
            )[:128],
            **({"verified_owner_by": user.id == self.telegram.by_id} if self.video else {}),
        }

    async def upload(
        self, dialog: ResolvedHistory, file: Upload, video: VideoMetadata | None = None,
    ) -> Any:
        from telethon.tl import functions, types

        uploaded = await self.client.upload_file(file.data, file_name=file.filename)
        attributes: list[Any] = [types.DocumentAttributeFilename(file.filename)]
        if video is not None:
            attributes.append(types.DocumentAttributeVideo(
                video["duration"], video["width"], video["height"],
                supports_streaming=video["supports_streaming"], nosound=not video["has_audio"],
            ))
        media = await self.client(functions.messages.UploadMediaRequest(
            peer=dialog.peer,
            media=types.InputMediaUploadedDocument(
                file=uploaded, mime_type=file.mime_type, force_file=video is None,
                nosound_video=video is not None and not video["has_audio"], attributes=attributes,
            ),
        ))
        document = getattr(media, "document", None)
        if document is None or not document_matches(
            document, file.public(), video=video is not None,
        ):
            raise CommandRuntimeError(
                "ru_video_upload_unconfirmed" if video is not None
                else "ru_document_upload_unconfirmed"
            )
        return types.InputDocument(document.id, document.access_hash, document.file_reference)

    async def head(self, dialog: ResolvedHistory) -> int:
        rows = await self.client.get_messages(dialog.peer, limit=1)
        if not rows:
            return 0
        row = rows[0]
        if not matches_message(dialog, row, row.id):
            raise CommandRuntimeError("ru_document_history_unavailable")
        return int(row.id)

    async def send(
        self, dialog: ResolvedHistory, document: Any, caption: str, random_id: int,
    ) -> int | None:
        from telethon.tl import functions, types

        response = await self.client(functions.messages.SendMediaRequest(
            peer=dialog.peer, media=types.InputMediaDocument(document),
            message=caption, random_id=random_id,
        ))
        return _confirmed_message_id(response, random_id)

    async def verify(
        self, dialog: ResolvedHistory, item: dict[str, Any],
    ) -> tuple[int, datetime] | None:
        if item.get("message_id") is not None:
            row = await exact_message(self.client, dialog, item["message_id"])
            candidates = [row] if self.matches(dialog, row, item) else []
        else:
            rows = await self.client.get_messages(
                dialog.peer, min_id=item["after_id"], limit=_HISTORY_LIMIT + 1,
            )
            if len(rows) > _HISTORY_LIMIT:
                return None
            candidates = [row for row in rows if self.matches(dialog, row, item)]
        if len(candidates) != 1:
            return None
        message = candidates[0]
        return message.id, message.date.astimezone(UTC)

    @staticmethod
    def matches(dialog: ResolvedHistory, row: Any, item: dict[str, Any]) -> bool:
        from telethon.tl import types

        document = getattr(getattr(row, "media", None), "document", None)
        return bool(
            isinstance(row, types.Message) and row.out and row.id > item["after_id"]
            and matches_message(dialog, row, row.id)
            and row.message == item["caption"] and row.fwd_from is None
            and getattr(row, "grouped_id", None) is None
            and getattr(row, "reply_to", None) is None
            and isinstance(row.date, datetime) and row.date.utcoffset() is not None
            and getattr(document, "id", None) == item["document_id"]
            and document_matches(document, item["file"], video="video" in item)
        )

    async def bot_replies(
        self, dialog: ResolvedHistory, message_ids: list[int], before: int = 0,
    ) -> dict[str, Any]:
        from telethon.tl import types

        rows = await self.client.get_messages(
            dialog.peer, min_id=min(message_ids), limit=_HISTORY_LIMIT + 1, offset_id=before,
        )
        replies = []
        boundary = before or 2**31
        for row in rows:
            if not min(message_ids) < row.id < boundary:
                raise CommandRuntimeError("reply_provider_order_invalid")
            boundary = row.id
        for row in reversed(rows[:_HISTORY_LIMIT]):
            if (
                not isinstance(row, types.Message) or row.out
                or not matches_message(dialog, row, row.id)
                or row.id <= min(message_ids) or row.sender_id != dialog.target.peer_id
            ):
                continue
            reply_to = row.reply_to_msg_id
            replies.append({
                "telegram_message_id": row.id, "text": row.message,
                "document_message_id": reply_to if reply_to in message_ids else None,
            })
        return {
            "status": ("observed" if replies else
                       "partial" if len(rows) > _HISTORY_LIMIT else "not_observed"),
            "messages": replies, "history_truncated": len(rows) > _HISTORY_LIMIT,
            "before": rows[_HISTORY_LIMIT - 1].id if len(rows) > _HISTORY_LIMIT else None,
        }


def document_matches(document: Any, file: dict[str, Any], *, video: bool = False) -> bool:
    from telethon.tl import types

    if not isinstance(document, types.Document):
        return False
    names = [
        attr.file_name for attr in document.attributes
        if isinstance(attr, types.DocumentAttributeFilename)
    ]
    if names != [file["filename"]] or document.size != file["size"]:
        return False
    return not video or (
        document.mime_type == "video/mp4"
        and any(isinstance(attr, types.DocumentAttributeVideo) and not attr.round_message
                for attr in document.attributes)
        and not any(isinstance(attr, types.DocumentAttributeAnimated)
                    for attr in document.attributes)
    )
