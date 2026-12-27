"""Shared history requests, results and immutable target identities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, AwareDatetime, Field, PrivateAttr, model_validator

from app.personal_telegram.bot_content import BotContent
from app.personal_telegram.dialog_catalog import (
    CatalogEntry,
    normalize,
)
from app.personal_telegram.ru_formatting import TextEntity
from app.personal_telegram.rx_contract import RxInput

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
