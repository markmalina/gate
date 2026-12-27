"""Project a scoped inbox and reply context without I/O or persistence."""

import base64
import binascii
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TypedDict, cast
from uuid import UUID

from app.application.account_labels import account_label
from app.application.telegram_attachments import (
    serialize_telegram_attachments,
    validated_telegram_receipt_payload,
)
from app.application.telegram_contacts import extract_scoped_telegram_contact
from app.application.telegram_message_content import (
    outgoing_emoji,
    read_telegram_emoji,
    read_telegram_message_text,
)
from app.application.telegram_replies import extract_scoped_telegram_reply
from app.models.domain import (
    Account,
    Conversation,
    GateEvent,
    Message,
    MessageDirection,
    ReplyTask,
    ReplyTaskStatus,
    TelegramReceipt,
    TelegramUpdate,
    TelegramVoiceArchive,
)

JsonObject = dict[str, object]
HistoryRow = (
    tuple[Message, TelegramUpdate | None, str | None]
    | tuple[Message, TelegramUpdate | None, GateEvent | None, TelegramReceipt | None, str | None]
)
Timeline = list[tuple[tuple[datetime, int, UUID], JsonObject]]


class DialogPosition(TypedDict, total=False):
    before: tuple[datetime, UUID]
    receipt_id: UUID
    text_offset: int


def project_history(
    history_rows: Sequence[HistoryRow], *, task: ReplyTask, conversation: Conversation,
) -> tuple[Timeline, dict[int, int]]:
    timeline: list[tuple[tuple[datetime, int, UUID], JsonObject]] = []
    message_items_by_telegram_id: dict[int, int] = {}
    for history_row in history_rows:
        if len(history_row) == 3:
            message, telegram_update, history_contact_name = history_row
            gate_event = None
            telegram_receipt = None
        else:
            (
                message,
                telegram_update,
                gate_event,
                telegram_receipt,
                history_contact_name,
            ) = history_row
        receipt_payload = (
            validated_telegram_receipt_payload(
                telegram_receipt.payload,
                receipt_update_id=telegram_receipt.update_id,
                message_update_id=message.telegram_update_id,
                event_type=message.event_type,
                telegram_message_id=message.telegram_message_id,
                chat_id=message.chat_id,
                business_connection_id=message.business_connection_id,
            )
            if telegram_receipt is not None
            else None
        )
        attachments = serialize_telegram_attachments(
            telegram_update.payload if telegram_update is not None else None,
            gate_event.payload if gate_event is not None else None,
            getattr(message, "payload", None),
            receipt_payload,
            task_id=task.id,
            message_id=message.id,
        )
        contact = extract_scoped_telegram_contact(
            telegram_update.payload if telegram_update is not None else None,
            gate_event.payload if gate_event is not None else None,
            getattr(message, "payload", None),
            receipt_payload,
            update_id=getattr(message, "telegram_update_id", None),
            event_type=getattr(message, "event_type", ""),
            telegram_message_id=getattr(message, "telegram_message_id", None),
            chat_id=message.chat_id,
            business_connection_id=getattr(message, "business_connection_id", None),
        )
        text, text_status = read_telegram_message_text(
            message,
            telegram_update.payload if telegram_update is not None else None,
            gate_event.payload if gate_event is not None else None,
            receipt_payload,
        )
        emojis = read_telegram_emoji(
            message, text,
            telegram_update.payload if telegram_update is not None else None,
            gate_event.payload if gate_event is not None else None,
            receipt_payload,
        )
        if text and not emojis and getattr(message, "source", None) == "gate-approved-draft":
            text, emojis = outgoing_emoji(message, text)
        serialized: JsonObject = {
            **_serialize_message(message),
            **({"entities": emojis} if emojis else {}),
            "message_type": ("contact" if contact else "attachment" if attachments else "text"),
            "text_preview": (
                "Получен контакт" if contact else _truncate_text(text or "", 240)
            ),
            "text": text,
            "text_status": "no_text" if contact and text is None else text_status,
            "voice": None,
            "attachments": attachments,
            "contact": (
                {
                    **contact,
                    "source_ref": f"telegram-message:{message.id}",
                    "source_message_id": message.telegram_message_id,
                }
                if contact
                else None
            ),
            "counterparty": counterparty(
                message=message,
                telegram_update=telegram_update,
                resolved_contact_name=history_contact_name,
                fallback_name=getattr(conversation, "title", None),
            ),
        }
        reply = extract_scoped_telegram_reply(
            telegram_update.payload if telegram_update is not None else None,
            gate_event.payload if gate_event is not None else None,
            getattr(message, "payload", None),
            receipt_payload,
            update_id=getattr(message, "telegram_update_id", None),
            event_type=getattr(message, "event_type", ""),
            telegram_message_id=getattr(message, "telegram_message_id", None),
            chat_id=message.chat_id,
            business_connection_id=getattr(message, "business_connection_id", None),
        )
        if reply is not None:
            serialized["reply_to"] = reply
        key = (
            _message_effective_at(message),
            0,
            message.id,
        )
        timeline.append((key, serialized))
        telegram_message_id = getattr(message, "telegram_message_id", None)
        if telegram_message_id is not None:
            message_items_by_telegram_id[int(telegram_message_id)] = len(timeline) - 1
    return timeline, message_items_by_telegram_id


def merge_voice(
    voice_rows: Sequence[tuple[TelegramVoiceArchive, TelegramReceipt]],
    *, timeline: Timeline, message_items_by_telegram_id: dict[int, int],
    task: ReplyTask, conversation: Conversation, trigger: Message,
    trigger_update: TelegramUpdate | None, verified_ids: set[str],
    resolved_contact_name: str | None,
) -> None:
    for archive, receipt in voice_rows:
        platform_user_id = _voice_counterparty_id(
            receipt.payload,
            direction=archive.direction,
        )
        if platform_user_id not in verified_ids:
            continue
        voice_item = _serialize_voice_message(
            archive=archive,
            task_id=task.id,
            counterparty_payload={
                **counterparty(
                    message=trigger,
                    telegram_update=trigger_update,
                    resolved_contact_name=resolved_contact_name,
                    fallback_name=getattr(conversation, "title", None),
                ),
                "platform_user_id": platform_user_id,
            },
        )
        archive_update_id = getattr(archive, "telegram_update_id", None)
        if getattr(receipt, "update_id", None) == archive_update_id:
            for event_type in (
                "business_message",
                "edited_business_message",
                "message",
                "edited_message",
            ):
                voice_reply = extract_scoped_telegram_reply(
                    receipt.payload,
                    update_id=archive_update_id,
                    event_type=event_type,
                    telegram_message_id=archive.telegram_message_id,
                    chat_id=archive.chat_id,
                    business_connection_id=archive.business_connection_id,
                )
                if voice_reply is not None:
                    voice_item["reply_to"] = voice_reply
                    break
        existing_index = message_items_by_telegram_id.get(int(archive.telegram_message_id))
        if existing_index is not None:
            existing_key, existing_item = timeline[existing_index]
            voice_item["id"] = existing_item["id"]
            voice_item["chat_id"] = existing_item["chat_id"]
            voice_item["sender_id"] = existing_item["sender_id"]
            voice_item["recipient_id"] = existing_item["recipient_id"]
            voice_item["created_at"] = existing_item["created_at"]
            voice_item["sent_at"] = existing_item["sent_at"]
            if "reply_to" in existing_item:
                voice_item["reply_to"] = existing_item["reply_to"]
            timeline[existing_index] = (
                (archive.received_at, 1, archive.id),
                voice_item,
            )
            continue
        timeline.append(
            (
                (archive.received_at, 1, archive.id),
                voice_item,
            )
        )


def project_page(
    timeline: Timeline, *, task: ReplyTask, conversation: Conversation,
    trigger: Message, trigger_update: TelegramUpdate | None, account: Account,
    resolved_contact_name: str | None, limit: int, now: datetime,
) -> JsonObject:
    timeline.sort(key=lambda item: item[0], reverse=True)
    has_more = len(timeline) > limit
    page = timeline[:limit]
    next_cursor = (
        _encode_reply_context_cursor(task_id=task.id, key=page[-1][0])
        if has_more and page
        else None
    )
    page.reverse()
    content: JsonObject = {
        "task_id": str(task.id),
        "task_ref": str(task.id)[:8],
        "status": task.status,
        "reply_required": task.status == ReplyTaskStatus.NEEDS_REPLY.value,
        "account": _serialize_account(account),
        "conversation": {
            "id": str(conversation.id),
            "chat_id": conversation.chat_id,
            "business_connection_id": conversation.business_connection_id,
        },
        "counterparty": counterparty(
            message=trigger,
            telegram_update=trigger_update,
            resolved_contact_name=resolved_contact_name,
            fallback_name=getattr(conversation, "title", None),
        ),
        "messages": [item for _key, item in page],
        "count": len(page),
        "limit": limit,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }
    if conversation.business_connection_id and conversation.chat_id.isdecimal():
        last_inbound = getattr(conversation, "last_inbound_at", None)
        if last_inbound is None or last_inbound.tzinfo is None or last_inbound > now:
            window = "unknown"
        else:
            window = "open" if now - last_inbound < timedelta(hours=24) else "expired"
        content["business_reply_window"] = window
    return content


def project_read_status(
    *, task_id: UUID, initial_revision: str, final_revision: str,
    initial_snapshot: str | None, final_snapshot: str | None,
    cursor: str | None, dialog_events_cursor: str | None,
    events: list[JsonObject], events_has_more: bool, dialog_scope_complete: bool,
    issue: str | None,
) -> JsonObject:
    reason = (
        "context_changed_during_read"
        if final_snapshot != initial_snapshot or final_revision != initial_revision
        else "historical_page"
        if cursor is not None or dialog_events_cursor is not None
        else "context_scope_incomplete"
        if not dialog_scope_complete
        else issue or ("last_message_id_unavailable" if final_snapshot is None else None)
    )
    context_ready = reason is None and all(event["content_available"] for event in events)
    next_raw = None
    if events_has_more and events:
        first = events[0]
        next_raw = _encode_dialog_events_cursor(
            snapshot=initial_snapshot,
            task_id=task_id,
            before=[first["received_at"], first["event_ref"]],
        )
    for event in events:
        event["text_next_cursor"] = (
            _encode_dialog_events_cursor(
                snapshot=initial_snapshot,
                task_id=task_id,
                receipt_id=event["event_ref"],
                text_offset=cast(int, event.get("text_offset", 0)) + 4096,
            )
            if event["text_truncated"]
            else None
        )
    return {
        "context_snapshot": final_snapshot if context_ready else None,
        "context_revision": final_revision if context_ready else None,
        "context_ready": context_ready,
        "context_reason": reason,
        "dialog_events": events,
        "dialog_events_has_more": events_has_more,
        "dialog_events_next_cursor": next_raw,
    }


def _message_effective_at(message: Message) -> datetime:
    return message.sent_at or message.received_at or message.created_at


def _encode_reply_context_cursor(
    *,
    task_id: UUID,
    key: tuple[datetime, int, UUID],
) -> str:
    effective_at, source_rank, identifier = key
    payload = json.dumps(
        {
            "v": 1,
            "task": str(task_id),
            "at": effective_at.isoformat(),
            "rank": source_rank,
            "id": str(identifier),
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_reply_context_cursor(
    raw: str | None,
    *,
    task_id: UUID,
) -> tuple[datetime, int, UUID] | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw or len(raw) > 512:
        raise ValueError("invalid reply context cursor")
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload = json.loads(
            base64.b64decode(
                padded.encode(),
                altchars=b"-_",
                validate=True,
            )
        )
        if (
            not isinstance(payload, dict)
            or payload.get("v") != 1
            or payload.get("task") != str(task_id)
            or payload.get("rank") not in {0, 1}
        ):
            raise ValueError
        effective_at = datetime.fromisoformat(payload["at"])
        if effective_at.tzinfo is None:
            raise ValueError
        return effective_at, int(payload["rank"]), UUID(payload["id"])
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise ValueError("invalid reply context cursor") from None


def _voice_counterparty_id(payload: JsonObject, *, direction: str) -> str | None:
    raw_message: object = None
    for key in (
        "business_message",
        "edited_business_message",
        "message",
        "edited_message",
    ):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            raw_message = candidate
            break
    if not isinstance(raw_message, dict):
        return None
    raw_identity = (
        raw_message.get("from")
        if direction == MessageDirection.INBOUND.value
        else raw_message.get("chat")
    )
    if not isinstance(raw_identity, dict):
        return None
    platform_user_id = raw_identity.get("id")
    return str(platform_user_id) if platform_user_id is not None else None


def _voice_transcription_status(archive: TelegramVoiceArchive) -> str:
    if archive.transcript_text is not None:
        return "transcribed"
    status = archive.transcription_status
    if status in {"processing", "transcribing"}:
        return "processing"
    if status in {"failed", "rejected", "blocked"}:
        return "failed"
    if status == "unknown":
        return "unknown"
    return "pending"


def _serialize_voice_message(
    *,
    archive: TelegramVoiceArchive,
    task_id: UUID,
    counterparty_payload: JsonObject,
) -> JsonObject:
    status = _voice_transcription_status(archive)
    text = archive.transcript_text if status == "transcribed" else None
    return {
        "id": str(archive.id),
        "message_type": "voice",
        "direction": archive.direction,
        "source": "telegram-voice",
        "chat_id": archive.chat_id,
        "sender_id": (
            str(counterparty_payload["platform_user_id"])
            if archive.direction == MessageDirection.INBOUND.value
            else "owner"
        ),
        "recipient_id": (
            None
            if archive.direction == MessageDirection.INBOUND.value
            else str(counterparty_payload["platform_user_id"])
        ),
        "provider_message_id": str(archive.telegram_message_id),
        "text": text,
        "text_preview": _truncate_text(text or "", 240),
        "created_at": _serialize_datetime(archive.created_at),
        "received_at": _serialize_datetime(archive.received_at),
        "sent_at": None,
        "counterparty": counterparty_payload,
        "attachments": [],
        "voice": {
            "archive_ref": f"task:{task_id}:voice-archive:{archive.id}",
            "transcription_status": status,
            "transcription_reason_code": archive.transcription_reason_code,
            "language": archive.transcript_language,
            "transcribed_at": _serialize_datetime(archive.transcribed_at),
            "duration_seconds": archive.duration_seconds,
        },
    }


def _serialize_unanswered_item(
    *,
    task: ReplyTask,
    conversation: Conversation,
    message: Message,
    telegram_update: TelegramUpdate | None,
    account: Account,
    pending_message_count: int,
    resolved_contact_name: str | None,
) -> JsonObject:
    task_id = str(task.id)
    return {
        "task_id": task_id,
        "task_ref": task_id[:8],
        "status": task.status,
        "priority": task.priority,
        "reason": task.reason,
        "pending_message_count": int(pending_message_count),
        "account_id": str(task.account_id),
        "project_id": str(task.project_id),
        "account": _serialize_account(account),
        "conversation": {
            "id": str(conversation.id),
            "chat_id": conversation.chat_id,
            "business_connection_id": conversation.business_connection_id,
        },
        "counterparty": counterparty(
            message=message,
            telegram_update=telegram_update,
            resolved_contact_name=resolved_contact_name,
            fallback_name=getattr(conversation, "title", None),
        ),
        "message": _serialize_message(message),
        "created_at": _serialize_datetime(task.created_at),
    }


def _serialize_answered_item(
    *,
    message: Message,
    telegram_update: TelegramUpdate | None,
    account: Account,
    task_id: UUID | None,
    resolved_contact_name: str | None,
) -> JsonObject:
    serialized_task_id = str(task_id) if task_id is not None else None
    return {
        "task_id": serialized_task_id,
        "task_ref": serialized_task_id[:8] if serialized_task_id else None,
        "follow_up_available": task_id is not None,
        "account_id": str(message.account_id),
        "project_id": str(message.project_id),
        "account": _serialize_account(account),
        "counterparty": counterparty(
            message=message,
            telegram_update=telegram_update,
            resolved_contact_name=resolved_contact_name,
        ),
        "message": _serialize_message(message),
    }


def _serialize_account(account: Account) -> JsonObject:
    return {
        "id": str(account.id),
        "alias": account.alias,
        "label": account_label(
            alias=account.alias,
            country_code=account.country_code,
        ),
    }


def _serialize_message(message: Message) -> JsonObject:
    return {
        "id": str(message.id),
        "direction": message.direction,
        "source": message.source,
        "chat_id": message.chat_id,
        "sender_id": message.sender_id,
        "recipient_id": message.recipient_id,
        "provider_message_id": (
            str(message.telegram_message_id)
            if getattr(message, "telegram_message_id", None) is not None
            else None
        ),
        "text_preview": _truncate_text(message.text or "", 240),
        "created_at": _serialize_datetime(message.created_at),
        "received_at": _serialize_datetime(message.received_at),
        "sent_at": _serialize_datetime(message.sent_at),
    }


def counterparty(
    *,
    message: Message,
    telegram_update: TelegramUpdate | None,
    resolved_contact_name: str | None = None,
    fallback_name: str | None = None,
) -> JsonObject:
    payload = telegram_update.payload if telegram_update is not None else {}
    telegram_message = _telegram_message_payload(payload)
    raw_person = (
        telegram_message.get("from")
        if message.direction == MessageDirection.INBOUND.value
        else telegram_message.get("chat")
    )
    profile = raw_person if isinstance(raw_person, dict) else {}
    first_name = _optional_text(profile.get("first_name"))
    last_name = _optional_text(profile.get("last_name"))
    title = _optional_text(profile.get("title"))
    username = _optional_text(profile.get("username"))
    profile_name = " ".join(part for part in (first_name, last_name) if part) or title
    snapshot = _counterparty_snapshot(message)
    snapshot_name = _optional_text(snapshot.get("display_name"))
    imported_name = _optional_text(resolved_contact_name)
    display_name = imported_name or snapshot_name or profile_name or fallback_name
    platform_user_id = _optional_text(profile.get("id")) or (
        message.sender_id
        if message.direction == MessageDirection.INBOUND.value
        else message.recipient_id or message.chat_id
    )
    label = display_name or (f"@{username}" if username else None) or platform_user_id
    return {
        "platform": "telegram",
        "platform_user_id": platform_user_id,
        "display_name": display_name,
        "username": username,
        "label": label,
    }


def _counterparty_snapshot(message: Message) -> JsonObject:
    payload = getattr(message, "payload", {})
    if not isinstance(payload, dict):
        return {}
    value = payload.get("_gate_counterparty")
    return value if isinstance(value, dict) else {}


def _telegram_message_payload(payload: object) -> JsonObject:
    if not isinstance(payload, dict):
        return {}
    for key in ("business_message", "edited_business_message", "message"):
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _truncate_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _serialize_datetime(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _encode_dialog_events_cursor(*, snapshot: str | None, task_id: UUID, **position: object) -> str:
    # This cursor only paginates a scoped read; it NEVER grants a sendable token.
    return base64.urlsafe_b64encode(
        json.dumps(
            {"task": str(task_id), "snapshot": snapshot, **position},
            separators=(",", ":"),
        ).encode()
    ).decode()


def _decode_dialog_events_cursor(
    cursor: str | None,
    *,
    snapshot: str | None,
    task_id: UUID,
) -> DialogPosition:
    if cursor is None:
        return {}
    try:
        if len(cursor) > 2048:
            raise ValueError()
        value = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(value, dict):
            raise ValueError()
        if value.pop("task") != str(task_id) or value.pop("snapshot") != snapshot:
            raise ValueError()
        if set(value) == {"before"}:
            at, identifier = value["before"]
            stamp = datetime.fromisoformat(at)
            if stamp.tzinfo is None:
                raise ValueError()
            return {"before": (stamp.astimezone(UTC), UUID(identifier))}
        if set(value) == {"receipt_id", "text_offset"}:
            offset = value["text_offset"]
            if type(offset) is not int or offset < 4096 or offset > 1048576 or offset % 4096:
                raise ValueError()
            return {"receipt_id": UUID(value["receipt_id"]), "text_offset": offset}
    except (ValueError, TypeError, KeyError, binascii.Error):
        pass
    raise ValueError("invalid or changed dialog event cursor")
