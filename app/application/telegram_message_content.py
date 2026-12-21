"""Shared Telegram message-content normalization."""

from collections.abc import Mapping
from typing import Any

from app.application.telegram_attachments import validated_telegram_receipt_payload
from app.application.telegram_formatting import FormattingError, validate_entities
from app.application.telegram_rich_readback import (
    TelegramRichReadbackError,
    project_telegram_rich_text,
)


def extract_telegram_message_text(message: Mapping[str, Any]) -> str | None:
    """Return non-empty Telegram text or media caption, preserving text precedence."""

    for field_name in ("text", "caption"):
        value = message.get(field_name)
        if isinstance(value, str) and value.strip():
            return value
    return None


def read_telegram_message_text(
    message: Any, *payloads: dict[str, Any] | None,
) -> tuple[str | None, str]:
    """Read normalized text or reconstruct it from an exact stored update."""
    stored = message.text
    if isinstance(stored, str) and stored.strip():
        return stored, "available"

    status = "source_unavailable"
    update_id = getattr(message, "telegram_update_id", None)
    event_type = getattr(message, "event_type", "")
    if type(update_id) is not int:
        return None, status
    for payload in (*payloads, getattr(message, "payload", None)):
        exact = validated_telegram_receipt_payload(
            payload,
            receipt_update_id=update_id,
            message_update_id=update_id,
            event_type=event_type,
            telegram_message_id=getattr(message, "telegram_message_id", None),
            chat_id=message.chat_id,
            business_connection_id=getattr(message, "business_connection_id", None),
        )
        if exact is None:
            continue
        raw = exact[event_type]
        try:
            text = extract_telegram_message_text(raw)
            if text is None and "rich_message" in raw:
                text = project_telegram_rich_text(raw["rich_message"])
        except TelegramRichReadbackError:
            status = "processing_failed"
            continue
        if text is not None:
            return text, "available"
        if status != "processing_failed" and _is_confirmed_no_text(raw):
            status = "no_text"
    return None, status


def _is_confirmed_no_text(raw: dict[str, Any]) -> bool:
    return (
        "rich_message" in raw
        or any(isinstance(raw.get(field), str) for field in ("text", "caption"))
        or any(isinstance(raw.get(field), (dict, list)) for field in (
            "animation", "audio", "checklist", "contact", "dice", "document",
            "game", "live_photo", "location", "paid_media", "photo", "poll",
            "sticker", "story", "venue", "video", "video_note", "voice",
        ))
    )


def rich_emoji(rich: Any) -> tuple[str | None, list[dict[str, Any]]]:
    """Markers follow the same projection as list labels, tables and block separators."""
    keys: list[str] = []
    marked = project_telegram_rich_text(rich, emoji_marks=keys)
    if not keys or not marked:
        return marked, []
    parts = marked.split("\x00")
    if len(parts) != 2 * len(keys) + 1 or len(keys) > 100:
        raise TelegramRichReadbackError("invalid_custom_emoji")
    spans = []
    offset = 0
    for i, key in enumerate(keys):
        offset += len(parts[2 * i].encode("utf-16-le")) // 2
        length = len(parts[2 * i + 1].encode("utf-16-le")) // 2
        spans.append({"type": "custom_emoji", "custom_emoji_id": key,
                      "offset": offset, "length": length})
        offset += length
    return "".join(parts), spans


def outgoing_emoji(message: Any, text: str) -> tuple[str, list[dict[str, Any]]]:
    """Gate's own sent rows hold a Bot API result rather than an incoming update."""
    payload = getattr(message, "payload", None)
    if (getattr(message, "source", None) != "gate-approved-draft"
            or getattr(message, "event_type", None) != "telegram_business_reply"
            or not isinstance(payload, dict) or payload.get("ok") is not True):
        return text, []
    raw = payload.get("result")
    if (not isinstance(raw, dict) or not isinstance(raw.get("chat"), dict)
            or str(raw["chat"].get("id")) != message.chat_id
            or type(raw.get("message_id")) is not int
            or raw["message_id"] != message.telegram_message_id
            or raw.get("business_connection_id") != message.business_connection_id):
        return text, []
    try:
        if "rich_message" in raw:
            projected, spans = rich_emoji(raw["rich_message"])
            if projected and spans:
                return projected, list(validate_entities(projected, spans))
        elif raw.get("text") == text and isinstance(raw.get("entities"), list):
            spans = [e for e in raw["entities"]
                     if isinstance(e, dict) and e.get("type") == "custom_emoji"]
            return text, list(validate_entities(text, spans))
    except (FormattingError, TelegramRichReadbackError, UnicodeError):
        pass
    return text, []


def read_telegram_emoji(
    message: Any, text: str | None, *payloads: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Expose only visible emoji spans from the exact scoped source. No hidden URLs."""
    update_id = getattr(message, "telegram_update_id", None)
    if not text or type(update_id) is not int:
        return []
    event = getattr(message, "event_type", "")
    for payload in (*payloads, getattr(message, "payload", None)):
        exact = validated_telegram_receipt_payload(
            payload, receipt_update_id=update_id, message_update_id=update_id,
            event_type=event, telegram_message_id=getattr(message, "telegram_message_id", None),
            chat_id=message.chat_id,
            business_connection_id=getattr(message, "business_connection_id", None),
        )
        if exact is None:
            continue
        raw = exact[event]
        try:
            if raw.get("text") == text or raw.get("caption") == text:
                field = "entities" if raw.get("text") == text else "caption_entities"
                items = raw.get(field)
                if not isinstance(items, list):
                    continue
                spans = [e for e in items if isinstance(e, dict)
                         and e.get("type") == "custom_emoji"]
            elif "rich_message" in raw:
                projected, spans = rich_emoji(raw["rich_message"])
                if projected != text:
                    continue
            else:
                continue
            if spans:
                return list(validate_entities(text, spans))
        except (FormattingError, TelegramRichReadbackError, UnicodeError):
            continue
    return []
