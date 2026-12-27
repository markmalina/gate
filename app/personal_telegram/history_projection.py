"""Project individual messages after target validation."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from math import ceil
from typing import Any, Literal

from app.personal_telegram.bot_content import describe, visible_text
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.history_contract import (
    _MAX_ID,
    Author,
    HistoryItem,
    HistoryQuery,
    MessageKind,
    OwnerAccount,
    ResolvedHistory,
)
from app.personal_telegram.history_targets import (
    history_telegram,
    message_reference,
)
from app.personal_telegram.ru_formatting import TextEntity, observed
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.rx_telegram import _file
from app.personal_telegram.saved_messages_read import is_owned_saved_message


def _author(dialog: ResolvedHistory, row: Any) -> Author:
    utils, types, _ = history_telegram()

    sender = getattr(row, "from_id", None)
    other_account: OwnerAccount = "by" if dialog.owner_account == "ru" else "ru"
    if isinstance(sender, types.PeerUser):
        if sender.user_id == dialog.owner_id:
            return dialog.owner_account
        if sender.user_id == dialog.by_id:
            return other_account
        if sender.user_id == dialog.bot_id or (
            dialog.target.entry.kind == "bot" and sender.user_id == dialog.target.peer_id
        ):
            return "bot"
        return "other"
    if sender is None:
        peer_kind = dialog.target.entry.kind
        if peer_kind == "channel" and getattr(row, "post", False):
            return "channel"
        if peer_kind == "saved" and row.out and not getattr(row, "saved_peer_id", None):
            return dialog.owner_account
        if peer_kind in {"person", "bot"}:
            if row.out:
                return dialog.owner_account
            if dialog.target.peer_id == dialog.by_id:
                return other_account
            if peer_kind == "bot":
                return "bot"
            return "other"
    if isinstance(sender, types.PeerChannel) and dialog.target.entry.kind == "channel":
        if utils.get_peer_id(sender) == dialog.target.peer_id:
            return "channel"
    return "anonymous"


def _sender_id(dialog: ResolvedHistory, row: Any, author: Author) -> int | None:
    utils = history_telegram()[0]

    sender = getattr(row, "from_id", None)
    if sender is not None:
        return int(utils.get_peer_id(sender))
    if author == dialog.owner_account:
        return dialog.owner_id
    if dialog.target.entry.kind in {"person", "bot", "channel"}:
        return dialog.target.peer_id
    return None


def _kind(row: Any) -> MessageKind:
    types = history_telegram()[1]

    if isinstance(row, types.MessageService):
        return "service"
    media = getattr(row, "media", None)
    if media is None or isinstance(media, (types.MessageMediaEmpty, types.MessageMediaWebPage)):
        return "text"
    if isinstance(media, types.MessageMediaPhoto):
        return "photo"
    attachment = _file(row)
    if attachment is not None:
        media_kind: MessageKind = attachment[0]  # type: ignore[assignment]
        return media_kind
    return "media"


def message_protection_reason(
    dialog: ResolvedHistory, row: Any,
) -> Literal["temporary", "chat", "message", "chat_and_message"] | None:
    media = getattr(row, "media", None)
    if getattr(row, "ttl_period", None) or getattr(media, "ttl_seconds", None):
        return "temporary"
    if getattr(row, "noforwards", False):
        return "chat_and_message" if dialog.restricted else "message"
    return "chat" if dialog.restricted else None


def _project(
    dialog: ResolvedHistory, row: Any, tokens: RxTokens, *, requested_thread: int | None = None,
) -> HistoryItem | None:
    utils, types, _ = history_telegram()

    if not isinstance(row, (types.Message, types.MessageService)):
        return None
    target = dialog.target
    if utils.get_peer_id(row.peer_id) != target.peer_id:
        raise CommandRuntimeError("history_peer_mismatch")
    if not isinstance(row.date, datetime) or row.date.utcoffset() is None:
        raise CommandRuntimeError("history_provider_response_invalid")
    owned_saved = target.entry.kind == "saved" and is_owned_saved_message(row, dialog.owner_id)
    author: Author = dialog.owner_account if owned_saved else _author(dialog, row)
    kind = _kind(row)
    sender_id = _sender_id(dialog, row, author)
    protection = message_protection_reason(dialog, row)
    restricted = protection is not None
    forwarded = getattr(row, "fwd_from", None)
    saved_peer = getattr(row, "saved_peer_id", None)
    share = (
        (dialog.owner_view or (dialog.share_text and author in {"ru", "by"}))
        and not restricted
        and kind != "service" and forwarded is None
        and (saved_peer is None or utils.get_peer_id(saved_peer) == target.peer_id)
    )
    grant = dialog.channel_grant
    if (
        grant is not None and datetime.now(UTC) < grant.expires_at
        and not restricted and forwarded is None and saved_peer is None
        and getattr(row, "post", False) and author in {"ru", "by", "channel"}
        and kind != "service"
    ):
        expected = grant.post_hashes.get(row.id)
        body = getattr(row, "message", None)
        share = (
            expected is not None and isinstance(body, str)
            and sha256(body.encode("utf-8")).hexdigest() == expected
        )
    raw = getattr(row, "message", None) if share else None
    content = (raw[:4096] or None) if isinstance(raw, str) else None
    reply = getattr(row, "reply_to", None)
    reply_id = getattr(reply, "reply_to_msg_id", None)
    reply_peer = getattr(reply, "reply_to_peer_id", None)
    same_peer = reply_peer is None or utils.get_peer_id(reply_peer) == target.peer_id
    topic = getattr(reply, "reply_to_top_id", None)
    if topic is None and getattr(reply, "forum_topic", False):
        topic = reply_id
    origin = getattr(forwarded, "from_id", None)
    kind_of_origin: Literal["person", "channel", "hidden"] | None = None
    if forwarded is not None:
        kind_of_origin = (
            "channel" if isinstance(origin, types.PeerChannel) else
            "person" if isinstance(origin, types.PeerUser) else "hidden"
        )
    album = getattr(row, "grouped_id", None)
    link = None
    owner_group_link = dialog.owner_view and protection != "temporary"
    if target.entry.kind == "group" and owner_group_link and dialog.owner_account == "ru":
        # Basic groups have no t.me/c link. Web K's signed-in router accepts
        # the marked peer ID and an exact message ID in the fragment.
        link = f"https://web.telegram.org/k/#{target.peer_id}?message={row.id}"
    elif (
        target.entry.kind in {"channel", "supergroup"} and not restricted
        or target.entry.kind == "supergroup" and owner_group_link
    ):
        channel_id, _ = utils.resolve_id(target.peer_id)
        link = f"https://t.me/c/{channel_id}/{row.id}"
        if target.entry.kind == "supergroup" and owner_group_link:
            params = ["single"] if album is not None else []
            # Direct replies in non-forum discussions may omit reply_to_top_id.
            # Preserve the admitted link's routing hint when Telegram omits the topic.
            link_thread = topic if topic is not None else requested_thread
            if same_peer and type(link_thread) is int and 0 < link_thread <= _MAX_ID:
                params.append(f"thread={link_thread}")
            if params:
                link += "?" + "&".join(params)
    author_ref = None if sender_id is None else tokens.encode({
        "purpose": "ru-history-author-v1", "peer": target.peer_id, "sender": sender_id,
    })
    bot_content = None
    if (share and dialog.owner_view and grant is None and author == "bot"
            and not row.out and isinstance(raw, str)):
        content = visible_text(raw)[:4096] or None
        bot_content = describe(row, raw, content or "")
    emojis = None
    if dialog.owner_view and grant is None and content and content == raw:
        visible = [TextEntity.model_validate(e) for e in observed(row)
                   if e["type"] == "custom_emoji"]
        if 0 < len(visible) <= 100:
            emojis = visible
    projected = HistoryItem(
        entities=emojis, bot_content=bot_content,
        message_ref=message_reference(tokens, target, row.id), message_id=row.id, chat=target.entry,
        sent_at=row.date.astimezone(UTC), edited_at=getattr(row, "edit_date", None),
        direction="outgoing" if row.out or owned_saved else "incoming", author=author,
        author_ref=author_ref, kind=kind,
        signature=(getattr(row, "post_author", "") or "")[:256] or None
        if share and grant is None else None,
        text=content if kind == "text" else None,
        caption=content if kind not in {"text", "service"} else None, protected=restricted,
        reply_to=message_reference(tokens, target, reply_id) if same_peer and type(reply_id) is int
        and 0 < reply_id <= _MAX_ID else None,
        forwarded_from=kind_of_origin, album_id=str(album) if album is not None else None,
        link=link, topic=topic,
    )

    projected._limited = kind != "service" and (
        not share or (isinstance(raw, str) and raw != (content or ""))
    )
    return projected


def _matches_metadata(item: HistoryItem, query: HistoryQuery) -> bool:
    return (
        (query.from_at is None or item.sent_at >= query.from_at)
        and (query.until is None or item.sent_at < query.until)
        and (query.direction is None or item.direction == query.direction)
        and (query.kind is None or item.kind == query.kind)
        and (query.author is None or item.author == query.author)
        and (query.topic is None or item.topic == query.topic)
    )


def _telegram_date(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    seconds = ceil((value - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds())
    return datetime.fromtimestamp(seconds, UTC) if 0 < seconds <= _MAX_ID else None
