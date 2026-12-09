"""Upload and verify separate MTProto documents in a private bot dialog."""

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
from app.personal_telegram.rx_telegram import Upload

_HISTORY_LIMIT = 40


class TelegramRuDocuments:
    def __init__(self, telegram: TelegramRuText) -> None:
        self.telegram = telegram
        self.client = telegram.client

    async def resolve(self, target: HistoryTarget) -> tuple[ResolvedHistory, dict[str, Any]]:
        from telethon.tl import types  # type: ignore[import-untyped]

        if target.entry.kind != "bot":
            raise CommandRuntimeError("ru_document_bot_required")
        dialog = await self.telegram.resolve_readback(target)
        bot = await self.client.get_entity(dialog.peer)
        if (
            not isinstance(bot, types.User) or not bot.bot or bot.deleted
            or bot.id != target.peer_id
        ):
            raise CommandRuntimeError("ru_text_peer_unavailable")
        return dialog, {
            "username": getattr(bot, "username", None),
            "display_name": " ".join(
                name for name in (bot.first_name, bot.last_name) if name
            )[:128],
        }

    async def upload(self, dialog: ResolvedHistory, file: Upload) -> Any:
        from telethon.tl import functions, types

        uploaded = await self.client.upload_file(file.data, file_name=file.filename)
        media = await self.client(functions.messages.UploadMediaRequest(
            peer=dialog.peer,
            media=types.InputMediaUploadedDocument(
                file=uploaded, mime_type=file.mime_type, force_file=True,
                attributes=[types.DocumentAttributeFilename(file.filename)],
            ),
        ))
        document = getattr(media, "document", None)
        if document is None or not document_matches(document, file.public()):
            raise CommandRuntimeError("ru_document_upload_unconfirmed")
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
            and document_matches(document, item["file"])
        )

    async def bot_replies(
        self, dialog: ResolvedHistory, message_ids: list[int],
    ) -> dict[str, Any]:
        from telethon.tl import types

        rows = await self.client.get_messages(
            dialog.peer, min_id=min(message_ids), limit=_HISTORY_LIMIT + 1,
        )
        replies = []
        for row in reversed(rows[:_HISTORY_LIMIT]):
            if (
                not isinstance(row, types.Message) or row.out or not row.message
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
            "status": "observed" if replies else "not_observed",
            "messages": replies, "history_truncated": len(rows) > _HISTORY_LIMIT,
        }


def document_matches(document: Any, file: dict[str, Any]) -> bool:
    from telethon.tl import types

    if not isinstance(document, types.Document):
        return False
    names = [
        attr.file_name for attr in document.attributes
        if isinstance(attr, types.DocumentAttributeFilename)
    ]
    return bool(names == [file["filename"]] and document.size == file["size"])
