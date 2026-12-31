"""Check Business replies against the reserved content without SQL or provider I/O."""

import json
from copy import deepcopy
from typing import Any

from app.application.reply_receipt import (
    SendContextSnapshot as _SendContextSnapshot,
)
from app.application.reply_receipt import (
    canonical_json_fingerprint,
)
from app.application.reply_receipt import (
    empty_media_receipt as _empty_media_receipt,
)
from app.application.telegram_ack import (
    _OTHER_CONTENT,
    clean_success,
    matches_route,
    text_receipt_matches,
)
from app.application.telegram_message_content import rich_emoji
from app.application.telegram_rich import RichPreview


def _conflicting_content(message: dict[str, Any], kind: str) -> bool:
    allowed = {"rich_message"}
    if kind in {"photo", "album", "document"}:
        allowed = {"caption", "caption_entities", "document" if kind == "document" else "photo"}
        if kind == "album":
            allowed.add("media_group_id")
    return bool(message.keys() & ((_OTHER_CONTENT | {"text", "entities"}) - allowed))


def _provider_message_id(result: dict[str, Any]) -> str | None:
    payload = result.get("result")
    if not isinstance(payload, dict):
        return None
    message_id = payload.get("message_id")
    return str(message_id) if type(message_id) is int and message_id > 0 else None


def _validate_rich_provider_result(
    result: dict[str, Any],
    context: _SendContextSnapshot,
    business_connection_id: str,
) -> None:
    message = result.get("result")
    if not isinstance(message, dict):
        raise RuntimeError("telegram_rich_ack_invalid")
    chat, rich = message.get("chat"), message.get("rich_message")
    if (
        type(message.get("message_id")) is not int
        or message["message_id"] < 1
        or not isinstance(chat, dict)
        or not matches_route(
            message, chat_id=context.target_chat_id, business_connection_id=business_connection_id,
            sender_id=context.account_telegram_user_id if "from" in message else None,
        )
        or _conflicting_content(message, "rich")
        or not isinstance(rich, dict)
        or not isinstance(rich.get("blocks"), list)
        or not rich["blocks"]
        or message.get("business_connection_id") != business_connection_id
    ):
        raise RuntimeError("telegram_rich_ack_mismatch")
    if isinstance(context.formatting, RichPreview):
        blocks = list(context.formatting.blocks)
        if '"custom_emoji_id"' in json.dumps(blocks):
            if rich_emoji({"blocks": blocks}) != rich_emoji(rich):
                raise RuntimeError("telegram_custom_emoji_unconfirmed")
        if canonical_json_fingerprint(rich["blocks"]) != canonical_json_fingerprint(blocks):
            raise RuntimeError("telegram_rich_ack_mismatch")


def _validate_document_provider_result(
    result: dict[str, Any],
    context: _SendContextSnapshot,
    business_connection_id: str,
) -> None:
    """Reject an inconsistent acknowledgement as an ambiguous outcome."""

    message = result.get("result")
    if not isinstance(message, dict):
        raise RuntimeError("Telegram did not return a document message")
    formatting = getattr(context, "formatting", None)
    chat = message.get("chat")
    document = message.get("document")
    if (
        not isinstance(chat, dict)
        or not matches_route(
            message, chat_id=context.target_chat_id, business_connection_id=business_connection_id,
            sender_id=context.account_telegram_user_id if "from" in message else None,
        )
        or _conflicting_content(message, "document")
        or not isinstance(document, dict)
        or not isinstance(document.get("file_id"), str)
        or not document["file_id"].strip()
        or not isinstance(document.get("file_unique_id"), str)
        or not document["file_unique_id"].strip()
        or document.get("file_name") != context.document_filename
        or document.get("mime_type") != context.document_media_type
        or type(document.get("file_size")) is not int
        or document.get("file_size") != context.document_size_bytes
        or (
            message.get("business_connection_id") is not None
            and message.get("business_connection_id") != business_connection_id
        )
        or (
            "caption" in message
            and message.get("caption") != context.document_caption
        )
        or (
            "caption_entities" in message
            and (
                not isinstance(message.get("caption"), str)
                or not text_receipt_matches(
                    {"text": message["caption"], "entities": message["caption_entities"]},
                    chat_id=context.target_chat_id,
                    business_connection_id=business_connection_id,
                    text=context.document_caption or "",
                    entities=formatting.entities if formatting else (),
                )
            )
        )
    ):
        raise RuntimeError("Telegram document acknowledgement mismatched preparation")


def _assess_media_provider_result(
    result: dict[str, Any],
    context: _SendContextSnapshot,
    business_connection_id: str,
) -> dict[str, Any]:
    """Assess without throwing away known delivery evidence or retrying.

    Cardinality, unique/increasing IDs, recipient, Business connection, media
    groups and per-position captions must all match before overall SENT.
    Route-valid messages with insufficient item linkage remain explicitly known
    messages with unknown item outcomes.
    """
    media = context.media
    assert media is not None
    receipt_items = _empty_media_receipt(media, "unknown")["items"]
    payload = result.get("result")
    raw_messages = payload if media["mode"] == "album" and isinstance(payload, list) else [payload]
    if not clean_success(result):
        # Even a plausible result cannot establish delivery inside an error envelope.
        raw_messages = []
    messages: list[dict[str, Any]] = []
    positions: dict[int, int | None] = {}
    seen: set[int] = set()
    expected_count = media["expected_message_count"]
    cardinality_matches = len(raw_messages) == expected_count
    complete = cardinality_matches and bool(raw_messages)
    group_ids: set[str] = set()
    ordered_ids: list[int] = []
    for index, message in enumerate(raw_messages):
        if not isinstance(message, dict):
            complete = False
            continue
        message_id = message.get("message_id")
        chat = message.get("chat")
        valid_route = (
            type(message_id) is int
            and message_id > 0
            and isinstance(chat, dict)
            and matches_route(
                message, chat_id=context.target_chat_id,
                business_connection_id=business_connection_id,
                sender_id=context.account_telegram_user_id,
            )
            and message.get("business_connection_id") == business_connection_id
        )
        if (
            not valid_route
            or message_id in seen
            or _conflicting_content(message, media["mode"])
        ):
            complete = False
            continue
        assert isinstance(message_id, int)
        seen.add(message_id)
        ordered_ids.append(message_id)
        messages.append(deepcopy(message))
        positions[message_id] = None
        if media["mode"] in {"photo", "album"}:
            photos = message.get("photo")
            group_id = message.get("media_group_id")
            if media["mode"] == "album":
                if not isinstance(group_id, str) or not group_id.strip():
                    complete = False
                    continue
                group_ids.add(group_id)
            if (
                index >= len(media["items"])
                or not _valid_provider_photo_sizes(photos)
                or message.get("caption", "") != media["items"][index]["caption"]
                or canonical_json_fingerprint(message.get("caption_entities", []))
                != canonical_json_fingerprint(media["items"][index]["caption_entities"])
            ):
                complete = False
                continue
            receipt_items[index].update(
                {
                    "outcome": "sent",
                    "provider_message_id": str(message_id),
                    "provider_media_group_id": group_id,
                }
            )
            positions[message_id] = index + 1
        else:
            rich = message.get("rich_message")
            actual_blocks = rich.get("blocks") if isinstance(rich, dict) else None
            expected_blocks = media["snapshot"]["rich"]["blocks"]
            if not _rich_media_ack_matches(actual_blocks, expected_blocks):
                complete = False
                continue
            for item in receipt_items:
                item.update({"outcome": "sent", "provider_message_id": str(message_id)})
    if media["mode"] == "album" and (
        not cardinality_matches
        or len(group_ids) != 1
        or ordered_ids != sorted(ordered_ids)
    ):
        complete = False
        # A missing result, a wrong group or a wrong order makes positions ambiguous.
        for item in receipt_items:
            item.update(
                {"outcome": "unknown", "provider_message_id": None, "provider_media_group_id": None}
            )
        positions = dict.fromkeys(positions)
    complete = (
        complete
        and len(messages) == expected_count
        and all(item["outcome"] == "sent" for item in receipt_items)
    )
    return {
        "complete": complete,
        "messages": messages,
        "items": receipt_items,
        "message_positions": positions,
    }


def _valid_provider_photo_sizes(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(photo, dict)
            and isinstance(photo.get("file_id"), str)
            and bool(photo["file_id"].strip())
            and isinstance(photo.get("file_unique_id"), str)
            and bool(photo["file_unique_id"].strip())
            and type(photo.get("width")) is int
            and photo["width"] > 0
            and type(photo.get("height")) is int
            and photo["height"] > 0
            for photo in value
        )
    )


def _rich_media_ack_matches(actual: Any, expected: list[dict[str, Any]]) -> bool:
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    for got, wanted in zip(actual, expected, strict=True):
        if not isinstance(got, dict) or got.get("type") != wanted["type"]:
            return False
        if wanted["type"] == "photo":
            if not _valid_provider_photo_sizes(got.get("photo")) or got.get(
                "caption"
            ) != wanted.get("caption"):
                return False
        elif wanted["type"] in {"slideshow", "collage"}:
            if got.get("caption") != wanted.get("caption") or not _rich_media_ack_matches(
                got.get("blocks"), wanted["blocks"]
            ):
                return False
        elif canonical_json_fingerprint(got) != canonical_json_fingerprint(wanted):
            return False
    return True
