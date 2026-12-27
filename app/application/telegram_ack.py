"""Contradictory Bot API evidence must never authorize success or a second dispatch."""

from collections.abc import Mapping

_AUTO = {"mention", "hashtag", "cashtag", "bot_command", "url", "email", "phone_number"}
_OTHER_CONTENT = {
    "voice",
    "video",
    "video_note",
    "document",
    "audio",
    "animation",
    "sticker",
    "photo",
    "caption",
    "caption_entities",
    "media_group_id",
    "rich_message",
    "reply_markup",
    "location",
    "venue",
    "contact",
    "poll",
    "dice",
    "paid_media",
    "forward_origin",
}


def clean_success(response: object) -> bool:
    return (
        isinstance(response, dict)
        and response.get("ok") is True
        and not response.keys() & {"error_code", "parameters", "description"}
    )


def matches_route(
    message: Mapping[str, object],
    *,
    chat_id: str,
    business_connection_id: str | None,
    sender_id: int | None,
) -> bool:
    """A missing field in a short legacy reply is different from a conflicting one."""
    if "chat" in message:
        chat = message["chat"]
        if not isinstance(chat, dict) or chat.get("type", "private") != "private":
            return False
        recipient = chat.get("id")
        if type(recipient) not in (int, str) or str(recipient) != chat_id:
            return False
    if "from" in message:
        author = message["from"]
        if not isinstance(author, dict) or type(author.get("id")) is not int or author["id"] <= 0:
            return False
        if business_connection_id is None:
            if author.get("is_bot") is not True:
                return False
        elif author["id"] != sender_id or author.get("is_bot", False) is not False:
            return False
    return message.get("business_connection_id", business_connection_id) == business_connection_id


def text_receipt_matches(
    message: object,
    *,
    chat_id: str,
    business_connection_id: str | None,
    text: str,
    sender_id: int | None = None,
    entities: tuple[Mapping[str, object], ...] = (),
) -> bool:
    if (
        not isinstance(message, dict)
        or message.keys() & _OTHER_CONTENT
        or message.get("text", text) != text
        or not matches_route(
            message,
            chat_id=chat_id,
            business_connection_id=business_connection_id,
            sender_id=sender_id,
        )
    ):
        return False
    if "entities" not in message:
        return True
    actual = message["entities"]
    if not isinstance(actual, list):
        return False
    # Telegram can additionally recognize URLs, mentions and other literal text.
    explicit = []
    units = len(text.encode("utf-16-le")) // 2
    for span in actual:
        if not isinstance(span, dict) or not isinstance(span.get("type"), str):
            return False
        offset, length = span.get("offset"), span.get("length")
        if (
            type(offset) is not int
            or type(length) is not int
            or offset < 0
            or length <= 0
            or offset + length > units
        ):
            return False
        if span["type"] not in _AUTO:
            explicit.append(span)
    return explicit == list(entities)
