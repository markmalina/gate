"""Bounded history shared by typed Telegram peers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from math import ceil
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, AwareDatetime, Field, PrivateAttr, model_validator

from app.personal_telegram.bot_content import BotContent, describe, visible_text
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    CONTROL_GROUP_TITLE,
    CatalogEntry,
    decode_dialog_ref,
    normalize,
)
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.ru_formatting import TextEntity, observed
from app.personal_telegram.rx_contract import RxInput
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.rx_telegram import _file
from app.personal_telegram.saved_messages_read import is_owned_saved_message

HISTORY_TOOL = "gate_personal_ru_messages"
HISTORY_PATH = "/gate-m/personal/ru-messages"
HISTORY_ENTITIES_HEADER = "X-Gate-History-Entities"
HISTORY_STOP_HEADER = "X-Gate-History-Stop"
INBOX_TOOL = "gate_personal_ru_inbox"
_SCAN_PAGE = 50
_SCAN_LIMIT = 400
_MAX_ID = 2**31 - 2
_MAX_PEERS = 3
_REFERENCE_TTL = 1800
Direction = Literal["incoming", "outgoing"]
MessageKind = Literal[
    "text", "photo", "voice", "video", "video_note", "audio", "document",
    "sticker", "animation", "media", "service",
]
OwnerAccount = Literal["ru", "by"]
Author = Literal["ru", "by", "bot", "channel", "anonymous", "other"]
_COVERAGE = Literal["complete", "more", "scan_limit", "count_limit"]
_INBOX_COVERAGE = Literal["complete", "more", "scan_limit", "count_limit", "access_limited"]
_ACCESS_ERRORS = {
    "CHANNEL_PRIVATE", "CHANNEL_INVALID", "CHAT_ID_INVALID", "PEER_ID_INVALID",
    "USER_ID_INVALID", "CHAT_ADMIN_REQUIRED", "USER_NOT_PARTICIPANT",
}
_SOURCE_ERRORS = {
    "group_membership_unavailable", "group_membership_changed", "group_peer_migrated",
    "history_reselect_dialog",
}
_FILTERS = (
    "from_at", "until", "text", "author", "author_ref", "direction", "kind", "topic",
    "order", "count",
)


class HistoryQuery(RxInput):
    continue_scan: bool = Field(default=False, strict=True)
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    peer_refs: list[str] | None = Field(default=None, min_length=2, max_length=_MAX_PEERS)
    message_ref: str | None = Field(default=None, min_length=1, max_length=3200)
    message_link: str | None = Field(default=None, min_length=1, max_length=512)
    cursor: str | None = Field(default=None, min_length=1, max_length=18000)
    from_at: AwareDatetime | None = Field(
        default=None, validation_alias=AliasChoices("from", "from_at")
    )
    until: AwareDatetime | None = None
    text: str | None = Field(default=None, min_length=1, max_length=160)
    author: Author | None = None
    author_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    direction: Direction | None = None
    kind: MessageKind | None = None
    topic: int | None = Field(default=None, ge=1, le=_MAX_ID)
    order: Literal["newest_first", "oldest_first"] = "newest_first"
    count: int = Field(default=100, ge=1, le=200)
    page_size: int = Field(default=10, ge=1, le=20)
    owner_view: bool = False

    @model_validator(mode="after")
    def validate_target(self) -> HistoryQuery:
        targets = (self.peer_ref, self.peer_refs, self.message_ref, self.message_link, self.cursor)
        if sum(value is not None for value in targets) != 1:
            raise ValueError("Specify one target, one list of selected targets, message or cursor")
        if self.peer_refs is not None and any(not 0 < len(ref) <= 1600 for ref in self.peer_refs):
            raise ValueError("Invalid dialog reference")
        if self.from_at and self.until and self.from_at >= self.until:
            raise ValueError("The start must precede the end")
        if self.text is not None and not normalize(self.text):
            raise ValueError("Search text is empty")
        if self.message_link is not None:
            if not self.owner_view:
                raise ValueError("A Telegram message link requires owner view")
            parse_group_message_link(self.message_link)
        if self.cursor or self.is_exact():
            allowed = (
                {"cursor", "page_size"} if self.cursor
                else {"message_ref", "message_link", "owner_view"}
            )
            if self.model_fields_set - allowed:
                raise ValueError("Pass continuation or exact message without new filters")
        return self

    def is_exact(self) -> bool:
        return self.message_ref is not None or self.message_link is not None

    def filters(self) -> dict[str, Any]:
        filters = self.model_dump(mode="json", include=set(_FILTERS))
        if self.continue_scan:
            filters["continue_scan"] = True
        if self.owner_view:
            filters["owner_view"] = True
        return filters


class InboxQuery(RxInput):
    continue_scan: bool = Field(default=False, strict=True)
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    peer_refs: list[str] | None = Field(default=None, min_length=2, max_length=_MAX_PEERS)
    cursor: str | None = Field(default=None, min_length=1, max_length=18000)
    after_message_ref: str | None = Field(default=None, min_length=1, max_length=3200)
    from_at: AwareDatetime | None = Field(
        default=None, validation_alias=AliasChoices("from", "from_at")
    )
    until: AwareDatetime | None = None
    timezone: str = Field(default="Europe/Moscow", min_length=1, max_length=64)
    count: int = Field(default=100, ge=1, le=200)
    page_size: int = Field(default=10, ge=1, le=20)

    @model_validator(mode="after")
    def validate_window(self) -> InboxQuery:
        if sum(x is not None for x in (self.peer_ref, self.peer_refs, self.cursor)) != 1:
            raise ValueError("Select exact dialogs or continue an inbox cursor")
        if self.cursor is not None and self.model_fields_set - {"cursor", "page_size"}:
            raise ValueError("Continue without changing the selection or period")
        if self.after_message_ref is not None and self.from_at is not None:
            raise ValueError("Specify a time or a message for the lower boundary")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown timezone") from exc
        return self

    def history_query(self, now: datetime) -> HistoryQuery:
        if self.cursor is not None:
            return HistoryQuery.model_validate(self.model_dump(
                include={"cursor", "page_size"}, exclude_unset=True,
            ))
        local = now.astimezone(ZoneInfo(self.timezone))
        start = self.from_at
        if start is None and self.after_message_ref is None:
            start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return HistoryQuery.model_validate({
            **self.model_dump(include={"peer_ref", "peer_refs", "count", "page_size"}),
            "continue_scan": self.continue_scan,
            "from_at": start, "until": min(self.until or now, now), "direction": "incoming",
        })


class HistoryItem(RxInput):
    _limited: bool = PrivateAttr(default=False)
    message_ref: str
    message_id: int = Field(gt=0, le=_MAX_ID)
    chat: CatalogEntry
    sent_at: AwareDatetime
    edited_at: AwareDatetime | None = None
    direction: Direction
    author: Author
    author_ref: str | None = None
    signature: str | None = Field(default=None, max_length=256)
    kind: MessageKind
    text: str | None = Field(default=None, max_length=4096)
    caption: str | None = Field(default=None, max_length=4096)
    entities: list[TextEntity] | None = Field(
        default=None, max_length=100, exclude_if=lambda value: value is None,
    )
    bot_content: BotContent | None = Field(default=None, exclude_if=lambda value: value is None)
    protected: bool
    reply_to: str | None = None
    forwarded_from: Literal["person", "channel", "hidden"] | None = None
    album_id: str | None = None
    link: str | None = None
    topic: int | None = None


class ChannelGrant(RxInput):
    """Server-only grant for exact synthetic posts in one private broadcast channel."""

    channel_id: int = Field(gt=0, lt=2**63)
    expires_at: AwareDatetime
    post_hashes: dict[int, str] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def valid_posts(self) -> ChannelGrant:
        if any(
            not 0 < key <= _MAX_ID or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
            for key, value in self.post_hashes.items()
        ):
            raise ValueError("Expected exact post IDs and lowercase SHA-256 digests")
        return self


class HistoryPageFields(RxInput):
    state: Literal["ok", "empty", "partial"]
    items: list[HistoryItem] = Field(max_length=20)
    next_cursor: str | None = Field(max_length=18000)
    resume_cursor: str | None = Field(default=None, max_length=18000, exclude_if=lambda x: not x)
    scanned_total: int | None = Field(default=None, ge=0, exclude_if=lambda x: x is None)
    scanned: int = Field(ge=0, le=_SCAN_LIMIT)
    history_rpc_count: int = Field(ge=0, le=4 * _MAX_PEERS)
    applied: dict[str, Any]
    text_coverage: Literal["not_requested", "full", "limited", "unverified"] | None = Field(
        default=None, exclude_if=lambda x: x is None,
    )

    def visibility_note(self) -> str:
        if self.text_coverage == "limited":
            return " Поиск только по доступной части текста. Часть текста скрыта или сокращена."
        if self.text_coverage == "unverified":
            return " Полнота доступного текста не подтверждена."
        return ""

    def expose_visibility(self, requested: bool) -> None:
        # Keep the optional evidence inside applied on the wire to legacy readers.
        status = self.applied.pop("text_coverage", None)
        if requested or self.applied.get("text") or status:
            self.text_coverage = status if status in ("full", "limited") else "unverified"
        else:
            self.text_coverage = "not_requested"


class HistoryPage(HistoryPageFields):
    _channel_text_reason: str = PrivateAttr(default="content_not_granted")

    coverage: _COVERAGE


class McpHistoryPage(HistoryPageFields):
    coverage: _COVERAGE | Literal["unverified"]


class InboxSource(RxInput):
    chat: CatalogEntry
    peer_ref: str = Field(min_length=1, max_length=1600)
    coverage: Literal["complete", "partial", "no_access"]
    reason: str | None = None


class InboxItem(HistoryItem):
    peer_ref: str = Field(min_length=1, max_length=1600)


class InboxPage(RxInput):
    state: Literal["ok", "empty", "partial", "no_access"]
    items: list[InboxItem] = Field(max_length=20)
    sources: list[InboxSource] = Field(min_length=1, max_length=_MAX_PEERS)
    next_cursor: str | None = Field(max_length=18000)
    resume_cursor: str | None = Field(default=None, max_length=18000, exclude_if=lambda x: not x)
    scanned_total: int | None = Field(default=None, ge=0, exclude_if=lambda x: x is None)
    coverage: _INBOX_COVERAGE
    from_at: AwareDatetime
    until: AwareDatetime
    timezone: str
    snapshot_at: AwareDatetime
    after_message_ref: str | None = None
    matched: int = Field(ge=0, le=200)
    scanned: int = Field(ge=0, le=_SCAN_LIMIT)
    history_rpc_count: int = Field(ge=0, le=4 * _MAX_PEERS)


@dataclass(frozen=True, slots=True)
class HistoryTarget:
    peer_id: int
    entry: CatalogEntry
    access_hash: int | None

    def dump(self) -> list[Any]:
        return [self.peer_id, self.entry.model_dump(), self.access_hash]

    @classmethod
    def load(cls, value: list[Any]) -> HistoryTarget:
        peer, entry, access_hash = value
        if type(peer) is not int or (access_hash is not None and type(access_hash) is not int):
            raise ValueError("Invalid target")
        return cls(peer, CatalogEntry.model_validate(entry), access_hash)


@dataclass(frozen=True, slots=True)
class ResolvedHistory:
    target: HistoryTarget
    peer: Any
    owner_id: int
    by_id: int | None
    bot_id: int | None
    share_text: bool = False
    restricted: bool = False
    rpc_count: int = 0
    channel_grant: ChannelGrant | None = None
    channel_text_reason: str = "content_not_granted"
    owner_view: bool = False
    display_name: str | None = None
    topic_title: str | None = None
    owner_account: OwnerAccount = "ru"
    bot_username: str = ""


def parse_group_message_link(link: str) -> tuple[int | str, int, int | None]:
    # Web K uses a marked chat ID for exact messages in basic groups.
    web_group = re.fullmatch(
        r"https://web\.telegram\.org/k/#(-[1-9][0-9]{0,11})\?message=([1-9][0-9]{0,9})", link,
    )
    if web_group is not None and int(web_group[2]) <= 2**31 - 1:
        return int(web_group[1]), int(web_group[2]), None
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
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > 2**31 - 1:
            raise ValueError("Invalid Telegram message or topic ID")
    thread = numbers[0] if len(numbers) == 2 else params.get("thread", [None])[0]
    return peer, int(numbers[-1]), int(thread) if thread is not None else None


async def resolve_group_target(client: Any, selector: int | str) -> HistoryTarget:
    from telethon import utils  # type: ignore[import-untyped]
    from telethon.errors import (  # type: ignore[import-untyped]
        ChannelPrivateError,
        UsernameInvalidError,
        UsernameNotOccupiedError,
    )
    from telethon.tl import types  # type: ignore[import-untyped]

    access_hash = None
    if isinstance(selector, str):
        try:
            peer = await client.get_input_entity(selector)
        except (ValueError, TypeError, UsernameInvalidError, UsernameNotOccupiedError):
            raise CommandRuntimeError("history_dialog_unavailable") from None
        if not isinstance(peer, types.InputPeerChannel):
            raise CommandRuntimeError("history_dialog_unavailable")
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
                    raise CommandRuntimeError("history_reselect_dialog") from None
            if not isinstance(peer, types.InputPeerChannel) or peer.channel_id != raw_id:
                raise CommandRuntimeError("history_dialog_unavailable")
            access_hash = peer.access_hash
        else:
            raise CommandRuntimeError("history_dialog_unavailable")
    return HistoryTarget(peer_id, CatalogEntry(kind=kind, label=None, folder=None), access_hash)


def target_from_peer_ref(ref: str, tokens: RxTokens) -> HistoryTarget:
    peer, entry, access_hash, _ = decode_dialog_ref(ref, tokens, int(datetime.now(UTC).timestamp()))
    return HistoryTarget(peer, entry, access_hash)


def target_from_message_ref(ref: str, tokens: RxTokens) -> tuple[HistoryTarget, int]:
    try:
        value = tokens.decode(ref)
        target, message_id = HistoryTarget.load(value["target"]), value["id"]
        if (
            value["purpose"] != "ru-history-message-v1"
            or type(message_id) is not int or not 0 < message_id <= _MAX_ID
        ):
            raise ValueError("Wrong reference")
        return target, message_id
    except (CommandRuntimeError, KeyError, TypeError, ValueError):
        raise CommandRuntimeError("history_message_ref_invalid_or_expired") from None


def message_reference(tokens: RxTokens, target: HistoryTarget, message_id: int) -> str:
    return tokens.encode({
        "purpose": "ru-history-message-v1", "target": target.dump(), "id": message_id,
    })


def _is_access_error(error: Any) -> bool:
    from telethon.errors import (
        ChannelInvalidError,
        ChannelPrivateError,
        ChatAdminRequiredError,
        ChatIdInvalidError,
        PeerIdInvalidError,
        UserIdInvalidError,
        UserNotParticipantError,
    )

    return isinstance(error, (
        ChannelInvalidError, ChannelPrivateError, ChatAdminRequiredError, ChatIdInvalidError,
        PeerIdInvalidError, UserIdInvalidError, UserNotParticipantError,
    )) or error.message in _ACCESS_ERRORS


async def _resolve(
    client: Any, target: HistoryTarget, owner_id: int, by_id: int | None, bot_id: int | None,
    *, check_group: bool = False,
) -> ResolvedHistory:
    from telethon import utils
    from telethon.tl import types

    peer_id, peer_type = utils.resolve_id(target.peer_id)
    kind = target.entry.kind
    if kind == "saved" and peer_type is types.PeerUser and peer_id == owner_id:
        return ResolvedHistory(target, types.InputPeerSelf(), owner_id, by_id, bot_id, True)
    if peer_type is types.PeerChat and kind == "group":
        if check_group and by_id is not None:
            group = TelegramOwnerGroup(client, owner_id, target.peer_id, by_id)
            await group.resolve()
            return ResolvedHistory(
                target, group.peer, owner_id, by_id, bot_id, True, group.restricted_history, 1,
            )
        # Only the enrolled group is eligible to expose content to the model.
        return ResolvedHistory(target, types.InputPeerChat(peer_id), owner_id, by_id, bot_id)
    if target.access_hash is None:
        raise CommandRuntimeError("history_reselect_dialog")
    if peer_type is types.PeerUser and kind in {"person", "bot"} and peer_id != owner_id:
        peer = types.InputPeerUser(peer_id, target.access_hash)
        return ResolvedHistory(
            target, peer, owner_id, by_id, bot_id, kind == "person" and peer_id == by_id,
        )
    if peer_type is types.PeerChannel and kind in {"channel", "supergroup"}:
        peer = types.InputPeerChannel(peer_id, target.access_hash)
        return ResolvedHistory(target, peer, owner_id, by_id, bot_id)
    raise CommandRuntimeError("history_peer_mismatch")


def _is_control_group(
    target: HistoryTarget, group_peer_id: int | None, by_id: int | None,
) -> bool:
    return target.entry.kind == "group" and target.peer_id == group_peer_id and by_id is not None


async def resolve_history_target(
    client: Any, target: HistoryTarget, owner_id: int, by_id: int | None, bot_id: int | None,
    *, group_peer_id: int | None, owner_view: bool = False,
) -> ResolvedHistory:
    expanded = owner_view and target.entry.kind in {"person", "bot", "group", "supergroup"}
    dialog = await _resolve(
        client, target, owner_id, by_id, bot_id,
        check_group=not expanded and _is_control_group(target, group_peer_id, by_id),
    )
    if expanded:
        dialog = await _resolve_owner_history(client, dialog)
    if target.entry.kind != "group":
        return dialog
    # Older references carry a label from discovery. Project only the current decision.
    label = CONTROL_GROUP_TITLE if dialog.share_text else None
    entry = target.entry.model_copy(update={"label": label})
    return replace(dialog, target=replace(target, entry=entry))


async def _resolve_owner_history(client: Any, dialog: ResolvedHistory) -> ResolvedHistory:
    from telethon.tl import functions, types

    peer = dialog.peer
    if isinstance(peer, types.InputPeerUser):
        response = await client(functions.users.GetFullUserRequest(
            id=types.InputUser(peer.user_id, peer.access_hash),
        ))
        full = getattr(response, "full_user", None)
        if not isinstance(full, types.UserFull) or full.id != peer.user_id:
            raise CommandRuntimeError("history_dialog_unavailable")
        restricted = bool(full.noforwards_my_enabled or full.noforwards_peer_enabled)
    elif isinstance(peer, types.InputPeerChat):
        response = await client(functions.messages.GetChatsRequest(id=[peer.chat_id]))
        if not isinstance(response, (types.messages.Chats, types.messages.ChatsSlice)):
            raise CommandRuntimeError("history_dialog_unavailable")
        chat = next((
            row for row in response.chats
            if isinstance(row, types.Chat) and row.id == peer.chat_id
        ), None)
        if chat is None or chat.left or chat.deactivated or chat.migrated_to:
            raise CommandRuntimeError("history_dialog_unavailable")
        restricted = bool(chat.noforwards)
    elif isinstance(peer, types.InputPeerChannel):
        response = await client(functions.channels.GetChannelsRequest(
            id=[types.InputChannel(peer.channel_id, peer.access_hash)],
        ))
        if not isinstance(response, (types.messages.Chats, types.messages.ChatsSlice)):
            raise CommandRuntimeError("history_dialog_unavailable")
        channel = next((
            row for row in response.chats
            if isinstance(row, types.Channel) and row.id == peer.channel_id
        ), None)
        if (
            channel is None or channel.left or channel.min
            or not (channel.megagroup or channel.gigagroup)
        ):
            raise CommandRuntimeError("history_dialog_unavailable")
        restricted = bool(channel.noforwards or channel.restricted)
    else:
        raise CommandRuntimeError("history_peer_mismatch")
    return replace(dialog, restricted=restricted, rpc_count=1, owner_view=True)


async def _resolve_subscription(
    client: Any, target: HistoryTarget, owner_id: int, by_id: int | None,
    bot_id: int | None, grant: ChannelGrant | None,
) -> ResolvedHistory:
    from telethon.tl import functions, types

    if target.entry.kind != "channel":
        raise CommandRuntimeError("channel_selection_required")
    resolved = await _resolve(client, target, owner_id, by_id, bot_id)
    peer = resolved.peer
    result = await client(functions.channels.GetFullChannelRequest(
        types.InputChannel(peer.channel_id, peer.access_hash),
    ))
    if not isinstance(result, types.messages.ChatFull):
        raise CommandRuntimeError("history_provider_response_invalid")
    channel = next(
        (chat for chat in result.chats if isinstance(chat, types.Channel)
         and chat.id == peer.channel_id),
        None,
    )
    if (
        channel is None or not channel.broadcast or channel.left or channel.min
        or channel.megagroup or channel.gigagroup or channel.restricted
        or not isinstance(result.full_chat, types.ChannelFull)
        or result.full_chat.id != peer.channel_id
    ):
        raise CommandRuntimeError("history_dialog_unavailable")
    restricted = bool(channel.noforwards)
    calls = 1
    reason = "content_not_granted"
    active_grant = None
    if (
        grant is not None and grant.channel_id == peer.channel_id
        and datetime.now(UTC) < grant.expires_at and not restricted
        and not channel.username and not any(u.active for u in channel.usernames or [])
        and result.full_chat.participants_count == 2
    ):
        sponsored = await client(functions.messages.GetSponsoredMessagesRequest(peer))
        calls += 1
        if isinstance(sponsored, types.messages.SponsoredMessagesEmpty):
            active_grant = grant
        else:
            # The official client is the display surface when sponsorship is present.
            reason = "official_telegram_required"
    return ResolvedHistory(
        target, peer, owner_id, by_id, bot_id, restricted=restricted, rpc_count=calls,
        channel_grant=active_grant, channel_text_reason=reason,
    )


def _author(dialog: ResolvedHistory, row: Any) -> Author:
    from telethon import utils
    from telethon.tl import types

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
    from telethon import utils

    sender = getattr(row, "from_id", None)
    if sender is not None:
        return int(utils.get_peer_id(sender))
    if author == dialog.owner_account:
        return dialog.owner_id
    if dialog.target.entry.kind in {"person", "bot", "channel"}:
        return dialog.target.peer_id
    return None


def _kind(row: Any) -> MessageKind:
    from telethon.tl import types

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
    from telethon import utils
    from telethon.tl import types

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


async def _history_rows(
    client: Any, peer: Any, *, offset: int, limit: int, reverse: bool = False,
    date: datetime | None = None,
) -> tuple[list[Any], bool]:
    from telethon.tl import functions, types

    result = await client(functions.messages.GetHistoryRequest(
        peer=peer, offset_id=offset + 1 if reverse else offset,
        offset_date=date, add_offset=-limit if reverse else 0, limit=limit,
        max_id=0, min_id=0, hash=0,
    ))
    if not isinstance(result, (types.messages.Messages, types.messages.MessagesSlice,
                               types.messages.ChannelMessages)):
        raise CommandRuntimeError("history_provider_response_invalid")
    rows = result.messages
    if len(rows) > limit:
        raise CommandRuntimeError("history_provider_response_invalid")
    complete = not rows or isinstance(result, types.messages.Messages)
    return list(reversed(rows)) if reverse else rows, complete


def matches_message(dialog: ResolvedHistory, row: Any, message_id: int) -> bool:
    from telethon import utils
    from telethon.tl import types

    return (
        isinstance(row, (types.Message, types.MessageService))
        and row.id == message_id and utils.get_peer_id(row.peer_id) == dialog.target.peer_id
    )


async def exact_message(client: Any, dialog: ResolvedHistory, message_id: int) -> Any:
    # GetMessages for non-channels uses an account-wide ID. Verify the returned peer.
    row = await client.get_messages(dialog.peer, ids=message_id)
    if not matches_message(dialog, row, message_id):
        raise CommandRuntimeError("history_message_not_found")
    return row


@dataclass(slots=True)
class HistoryPosition:
    snapshot: int
    boundary: int
    exhausted: bool = False


@dataclass(slots=True)
class HistoryStream:
    dialog: ResolvedHistory
    position: HistoryPosition
    rows: list[Any]
    ends: bool
    index: int = 0

    def head(self) -> Any | None:
        if self.index < len(self.rows):
            return self.rows[self.index]
        return None

    def advance(self, message_id: int) -> None:
        self.position.boundary = message_id
        self.index += 1
        if self.index == len(self.rows) and self.ends:
            self.position.exhausted = True


type MessageOrder = tuple[datetime, int, int]


@dataclass(slots=True)
class InboxScan:
    snapshot_at: datetime
    timezone: str
    after_ref: str | None
    after: MessageOrder | None = None
    sources: list[InboxSource] | None = None
    matched: int = 0
    item_refs: list[str] = field(default_factory=list)

    def restore(self, data: dict[str, Any]) -> None:
        self.snapshot_at = datetime.fromisoformat(data["at"])
        self.timezone = data["timezone"]
        self.after_ref = data["after_ref"]
        after = data["after"]
        if after is not None:
            self.after = (datetime.fromisoformat(after[0]), after[1], after[2])
        self.sources = [InboxSource.model_validate(source) for source in data["sources"]]

    def dump(self) -> dict[str, Any]:
        assert self.sources is not None
        return {
            "at": self.snapshot_at.isoformat(),
            "timezone": self.timezone,
            "after_ref": self.after_ref,
            "after": [self.after[0].isoformat(), *self.after[1:]] if self.after else None,
            "sources": [source.model_dump(mode="json") for source in self.sources],
        }


def _continuation(
    tokens: RxTokens, query: HistoryQuery, now: int, purpose: str, inbox: InboxScan | None,
) -> tuple[HistoryQuery, list[HistoryTarget], list[HistoryPosition], int, int, int, int, str]:
    assert query.cursor is not None
    try:
        data = tokens.decode(query.cursor)
        if not 0 <= now - data["at"] <= _REFERENCE_TTL:
            raise ValueError("Expired")
        extended = data["filter"].get("continue_scan", False)
        if data["purpose"] != (purpose.removesuffix("v1") + "v2" if extended else purpose):
            raise ValueError("Wrong scope")
        if extended and (data["step"] not in {"page", "resume"}
                         or (data["step"] == "resume") != (data["scanned"] == 0)):
            raise ValueError("Invalid transition")
        targets = [HistoryTarget.load(x) for x in data["targets"]]
        positions = [HistoryPosition(*x) for x in data["positions"]]
        if not 1 <= len(targets) == len(positions) <= _MAX_PEERS:
            raise ValueError("Invalid stream count")
        restored = HistoryQuery.model_validate({
            **data["filter"], "peer_ref": "restored",
            "page_size": query.page_size if "page_size" in query.model_fields_set else data["size"],
        })
        if inbox is not None:
            inbox.restore(data["inbox"])
            if inbox.sources is None or len(inbox.sources) != len(targets):
                raise ValueError("Invalid inbox source count")
        return (restored, targets, positions, data["scanned"], data["emitted"], data["at"],
                data.get("previous", 0), data.get("visibility", "unverified"))
    except (CommandRuntimeError, KeyError, TypeError, ValueError):
        raise CommandRuntimeError("history_cursor_invalid_or_expired") from None


async def _stream(
    client: Any, dialog: ResolvedHistory, position: HistoryPosition, *,
    query: HistoryQuery, reverse: bool, limit: int,
    first_rows: tuple[list[Any], bool] | None = None,
) -> HistoryStream:
    from telethon import utils

    if position.exhausted:
        return HistoryStream(dialog, position, [], True)
    if first_rows is None:
        first_rows = await _history_rows(
            client, dialog.peer, offset=position.boundary, reverse=reverse, limit=limit,
        )
    rows, ends = first_rows
    previous = position.boundary
    bounded = []
    for row in rows:
        if not 0 < row.id <= _MAX_ID or (row.id <= previous if reverse else row.id >= previous):
            raise CommandRuntimeError("history_provider_order_invalid")
        previous = row.id
        if row.id > position.snapshot:
            ends = True
            break
        if getattr(row, "peer_id", None) is not None:
            if utils.get_peer_id(row.peer_id) != dialog.target.peer_id:
                raise CommandRuntimeError("history_peer_mismatch")
        date = getattr(row, "date", None)
        if date is not None:
            if not isinstance(date, datetime) or date.utcoffset() is None:
                raise CommandRuntimeError("history_provider_response_invalid")
            if (
                (not reverse and query.from_at is not None and date < query.from_at)
                or (reverse and query.until is not None and date >= query.until)
            ):
                ends = True
                break
        bounded.append(row)
    if not bounded:
        position.exhausted = True
    return HistoryStream(dialog, position, bounded, ends)


async def _read_history(
    client: Any, requested: HistoryQuery, tokens: RxTokens, *,
    owner_id: int, by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    inbox: InboxScan | None = None,
    subscription: bool = False, channel_grant: ChannelGrant | None = None,
    owner_account: OwnerAccount = "ru",
) -> HistoryPage:
    from telethon.errors import RPCError

    if subscription:
        purpose = "ru-channel-history-v1"
    else:
        purpose = "ru-history-page-v1" if inbox is None else "ru-inbox-page-v1"
    now, scanned, emitted, calls = int(datetime.now(UTC).timestamp()), 0, 0, 0
    query = requested
    positions: list[HistoryPosition] = []
    if query.is_exact():
        requested_thread = None
        if query.message_link is not None:
            selector, message_id, requested_thread = parse_group_message_link(query.message_link)
            if message_id > _MAX_ID:
                raise CommandRuntimeError("history_message_not_found")
            target = await resolve_group_target(client, selector)
        else:
            assert query.message_ref is not None
            target, message_id = target_from_message_ref(query.message_ref, tokens)
        dialog = await resolve_history_target(
            client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
            owner_view=query.owner_view,
        )
        dialog = replace(dialog, owner_account=owner_account)
        row = await exact_message(client, dialog, message_id)
        exact = _project(dialog, row, tokens, requested_thread=requested_thread)
        assert exact is not None
        # Hidden link targets must not leak via restricted text, feeds or channel grants.
        if (query.message_ref and exact.direction == "outgoing" and exact.text
                and exact.text == row.message and dialog.channel_grant is None):
            spans = observed(row)
            if len(spans) <= 100 and all(
                len(e.get("url", "")) <= 2048 and len(e.get("language", "")) <= 64
                for e in spans
            ):
                exact.entities = [TextEntity.model_validate(e) for e in spans]
        return HistoryPage(
            state="ok", items=[exact], coverage="complete", next_cursor=None,
            scanned=1, history_rpc_count=dialog.rpc_count + 1, applied={},
        )
    previous, visibility = 0, "full"
    if query.cursor:
        query, targets, positions, scanned, emitted, now, previous, visibility = _continuation(
            tokens, query, now, purpose, inbox,
        )
    else:
        refs = query.peer_refs or ([query.peer_ref] if query.peer_ref else [])
        targets = [target_from_peer_ref(ref, tokens) for ref in refs]
        if len({target.peer_id for target in targets}) != len(targets):
            raise CommandRuntimeError("history_duplicate_dialog")
    sources = inbox.sources if inbox is not None else None
    boundary_dialog = None
    if inbox is not None and not requested.cursor:
        sources = inbox.sources = [
            InboxSource(chat=target.entry, peer_ref=ref, coverage="partial")
            for target, ref in zip(targets, refs, strict=True)
        ]
        if inbox.after_ref is not None:
            origin, message_id = target_from_message_ref(inbox.after_ref, tokens)
            selected_target = next((t for t in targets if t.peer_id == origin.peer_id), None)
            if selected_target is None:
                raise CommandRuntimeError("inbox_boundary_outside_selection")
            boundary_dialog = await resolve_history_target(
                client, selected_target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
                owner_view=query.owner_view,
            )
            boundary_dialog = replace(boundary_dialog, owner_account=owner_account)
            anchor = _project(
                boundary_dialog, await exact_message(client, boundary_dialog, message_id), tokens,
            )
            assert anchor is not None
            calls += boundary_dialog.rpc_count + 1
            if (
                anchor.direction != "incoming" or query.until is None
                or anchor.sent_at >= query.until
            ):
                raise CommandRuntimeError("inbox_boundary_invalid")
            inbox.after = (anchor.sent_at, selected_target.peer_id, message_id)
            query = query.model_copy(update={"from_at": anchor.sent_at})
    if sources is not None:
        for source in sources:
            if source.chat.kind == "group":
                source.chat = source.chat.model_copy(update={"label": None})
    author_id = None
    if query.author_ref is not None:
        try:
            selected_author = tokens.decode(query.author_ref)
            if (
                selected_author["purpose"] != "ru-history-author-v1"
                or len(targets) != 1 or selected_author["peer"] != targets[0].peer_id
                or type(selected_author["sender"]) is not int
            ):
                raise ValueError("Author does not identify a sender in this dialog")
            author_id = selected_author["sender"]
        except (CommandRuntimeError, KeyError, TypeError, ValueError):
            raise CommandRuntimeError("history_author_ref_invalid_or_expired") from None
    if subscription and len(targets) != 1:
        raise CommandRuntimeError("channel_selection_required")
    reverse = query.order == "oldest_first"
    streams = []
    channel_text_reason = "content_not_granted"
    # Individual reads are deliberately bounded. Merge only as long as the next
    # candidate of every active stream is known.
    budget = min(_SCAN_PAGE, _SCAN_LIMIT - scanned)
    for index, target in enumerate(targets):
        if index < len(positions) and positions[index].exhausted:
            continue
        try:
            if subscription:
                dialog = await _resolve_subscription(
                    client, target, owner_id, by_id, bot_id, channel_grant,
                )
                calls += dialog.rpc_count
                channel_text_reason = dialog.channel_text_reason
            elif boundary_dialog is not None and target.peer_id == boundary_dialog.target.peer_id:
                dialog = boundary_dialog
            else:
                if not query.owner_view and _is_control_group(target, group_peer_id, by_id):
                    calls += 1
                dialog = await resolve_history_target(
                    client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
                    owner_view=query.owner_view,
                )
                if query.owner_view:
                    calls += dialog.rpc_count
            if owner_account != "ru":
                dialog = replace(dialog, owner_account=owner_account)
            if sources is not None:
                sources[index].chat = dialog.target.entry
            if query.text is not None and (
                not (dialog.share_text or dialog.owner_view) or dialog.restricted
            ):
                raise CommandRuntimeError("history_search_requires_control_dialog")
            first_rows = None
            if index == len(positions):
                calls += 1
                # Subscription queries reuse the first history response as the snapshot anchor.
                initial = await _history_rows(
                    client, dialog.peer, offset=0,
                    limit=budget if subscription and not reverse else 1,
                    date=_telegram_date(query.until),
                )
                top, _ = initial
                if subscription and not reverse:
                    first_rows = initial
                snapshot = top[0].id if top else 0
                if not 0 <= snapshot <= _MAX_ID:
                    raise CommandRuntimeError("history_provider_response_invalid")
                boundary = 0 if reverse else snapshot + 1
                lower_date = _telegram_date(query.from_at)
                if reverse and snapshot and lower_date is not None:
                    calls += 1
                    prior, _ = await _history_rows(
                        client, dialog.peer, offset=0, limit=1, date=lower_date,
                    )
                    boundary = prior[0].id if prior else 0
                exhausted = not snapshot or (reverse and boundary >= snapshot)
                positions.append(HistoryPosition(snapshot, boundary, exhausted))
            position = positions[index]
            if not position.exhausted and budget > 0:
                if first_rows is None:
                    calls += 1
                streams.append(await _stream(
                    client, dialog, position, query=query, reverse=reverse, limit=budget,
                    first_rows=first_rows,
                ))
        except (RPCError, CommandRuntimeError) as error:
            if sources is None:
                raise
            if isinstance(error, CommandRuntimeError) and str(error) in _SOURCE_ERRORS:
                reason = str(error)
            elif isinstance(error, RPCError) and _is_access_error(error):
                reason = "history_dialog_unavailable"
            else:
                raise
            sources[index].coverage = "no_access"
            sources[index].reason = reason
            if sources[index].chat.kind == "group":
                sources[index].chat = target.entry.model_copy(update={"label": None})
            if index == len(positions):
                positions.append(HistoryPosition(0, 0, True))
            else:
                positions[index].exhausted = True

    items: list[HistoryItem] = []
    source_refs = {
        target.peer_id: source.peer_ref
        for target, source in zip(targets, sources, strict=True)
    } if sources is not None else {}
    cap = min(query.page_size, query.count - emitted)
    while scanned < _SCAN_LIMIT and budget > 0 and len(items) < cap:
        active = [stream for stream in streams if not stream.position.exhausted]
        if not active or any(stream.head() is None for stream in active):
            break

        def key(stream: HistoryStream) -> MessageOrder:
            row = stream.head()
            assert row is not None
            return row.date, stream.dialog.target.peer_id, row.id

        # An empty row has no timestamp. Consume it before comparing streams
        # so that it cannot hide a candidate that sorts before another chat.
        missing = next(
            (stream for stream in active if getattr(stream.head(), "date", None) is None), None,
        )
        selected = missing if missing is not None else (min if reverse else max)(active, key=key)
        row = selected.head()
        assert row is not None
        selected.advance(row.id)
        budget -= 1
        scanned += 1
        if subscription and not getattr(row, "post", False):
            continue
        item = _project(selected.dialog, row, tokens)
        if (
            item is not None and (not subscription or item.kind != "service")
            and _matches_metadata(item, query)
            and (author_id is None or _sender_id(selected.dialog, row, item.author) == author_id)
            and (
                inbox is None or inbox.after is None
                or (item.sent_at, selected.dialog.target.peer_id, item.message_id) > inbox.after
            )
        ):
            if query.text is not None:
                if item._limited:
                    visibility = "limited"
                if normalize(query.text) not in normalize(item.text or item.caption or ""):
                    continue
            items.append(item)
            if inbox is not None:
                inbox.item_refs.append(source_refs[selected.dialog.target.peer_id])

    emitted += len(items)
    remaining = any(not position.exhausted for position in positions)
    pending = emitted < query.count and remaining
    coverage: _COVERAGE = "count_limit" if remaining else "complete"
    cursor = None
    if inbox is not None and sources is not None:
        inbox.matched = emitted
        for source, position in zip(sources, positions, strict=True):
            if source.coverage != "no_access":
                source.coverage = "complete" if position.exhausted else "partial"
    if pending:
        coverage = "scan_limit" if scanned >= _SCAN_LIMIT else "more"
        if coverage == "more" or query.continue_scan:
            data: dict[str, Any] = {
                "purpose": purpose,
                "at": now,
                "targets": [target.dump() for target in targets],
                "positions": [
                    [position.snapshot, position.boundary, position.exhausted]
                    for position in positions
                ],
                "scanned": scanned, "emitted": emitted, "size": query.page_size,
                "filter": query.filters(),
            }
            if inbox is not None:
                data["inbox"] = inbox.dump()
            if query.text is not None:
                data["visibility"] = visibility
            if query.continue_scan:
                resume = coverage == "scan_limit"
                data.update(purpose=purpose.removesuffix("v1") + "v2",
                            step="resume" if resume else "page",
                            previous=previous + (scanned if resume else 0),
                            scanned=0 if resume else scanned)
            cursor = tokens.encode(data)
            if len(cursor) > 18000:
                raise CommandRuntimeError("history_cursor_capacity")
    state: Literal["ok", "empty", "partial"] = (
        "partial" if pending and len(items) < cap else "ok" if items else "empty"
    )
    page = HistoryPage(
        state=state, items=items, coverage=coverage, scanned=scanned,
        next_cursor=cursor if coverage == "more" else None,
        resume_cursor=cursor if coverage == "scan_limit" else None,
        scanned_total=previous + scanned if query.continue_scan else None,
        history_rpc_count=calls, applied={
            **query.filters(), **({"text_coverage": visibility} if query.text else {}),
        },
    )
    page._channel_text_reason = channel_text_reason
    return page


async def read_dialog_history(
    client: Any, query: HistoryQuery, tokens: RxTokens, *, owner_id: int,
    by_id: int | None, bot_id: int | None, group_peer_id: int | None = None,
    subscription: bool = False,
    channel_grant: ChannelGrant | None = None,
    owner_account: OwnerAccount = "ru",
) -> HistoryPage:
    from telethon.errors import RPCError

    try:
        return await _read_history(
            client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id, subscription=subscription, channel_grant=channel_grant,
            owner_account=owner_account,
        )
    except RPCError as error:
        if _is_access_error(error):
            raise CommandRuntimeError("history_dialog_unavailable") from None
        raise


read_ru_history = read_dialog_history


async def read_ru_inbox(
    client: Any, requested: InboxQuery, tokens: RxTokens, *, owner_id: int,
    by_id: int | None, bot_id: int | None, group_peer_id: int | None = None,
    owner_account: OwnerAccount = "ru", owner_view: bool = False,
) -> InboxPage:
    from telethon.errors import RPCError

    snapshot_at = datetime.now(UTC)
    try:
        query = requested.history_query(snapshot_at)
        if owner_view and not query.cursor:
            query = query.model_copy(update={"owner_view": True})
    except ValueError:
        raise CommandRuntimeError("inbox_period_invalid") from None
    inbox = InboxScan(snapshot_at, requested.timezone, requested.after_message_ref)
    try:
        history = await _read_history(
            client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id, inbox=inbox, owner_account=owner_account,
        )
    except RPCError as error:
        if _is_access_error(error):
            raise CommandRuntimeError("inbox_boundary_unavailable") from None
        raise
    assert inbox.sources is not None
    coverage: _INBOX_COVERAGE = history.coverage
    inaccessible = sum(source.coverage == "no_access" for source in inbox.sources)
    if inaccessible and coverage == "complete":
        coverage = "access_limited"
    state: Literal["ok", "empty", "partial", "no_access"]
    if inaccessible == len(inbox.sources):
        state = "no_access"
    elif coverage != "complete":
        state = "partial"
    else:
        state = "ok" if inbox.matched else "empty"
    return InboxPage(
        state=state,
        items=[
            InboxItem.model_validate({**item.model_dump(), "peer_ref": ref})
            for item, ref in zip(history.items, inbox.item_refs, strict=True)
        ],
        sources=inbox.sources,
        next_cursor=history.next_cursor, coverage=coverage,
        resume_cursor=history.resume_cursor, scanned_total=history.scanned_total,
        from_at=history.applied["from_at"], until=history.applied["until"],
        timezone=inbox.timezone, snapshot_at=inbox.snapshot_at, after_message_ref=inbox.after_ref,
        matched=inbox.matched, scanned=history.scanned,
        history_rpc_count=history.history_rpc_count,
    )
