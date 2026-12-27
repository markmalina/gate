"""Bounded, read-only queries against the enrolled owner's Telegram Saved Messages."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.personal_telegram.command_scope import CommandRuntimeError

SEARCH_TOOL = "gate_personal_search_saved_messages"
READ_TOOL = "gate_personal_read_saved_message"
SAVED_READ_SCOPE = "gate:personal:saved:read"
MAX_RESULTS = 20
MAX_RADIUS = 3
MAX_TEXT = 512
MessageId = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]


class SavedSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[
        str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=160)
    ]
    limit: int = Field(default=10, strict=True, ge=1, le=MAX_RESULTS)


class SavedRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: MessageId
    radius: int = Field(default=0, strict=True, ge=0, le=MAX_RADIUS)


READ_INPUTS: dict[str, type[SavedSearch] | type[SavedRead]] = {
    SEARCH_TOOL: SavedSearch,
    READ_TOOL: SavedRead,
}


class SavedMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    telegram_message_id: MessageId
    telegram_sent_at: AwareDatetime
    kind: Literal["owned", "saved_copy"]
    text: str | None = Field(max_length=MAX_TEXT)
    text_truncated: bool = Field(strict=True)


class SavedReadResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: Literal["RU"]
    dialog: Literal["saved_messages"]
    anchor_id: MessageId | None
    messages: list[SavedMessage] = Field(max_length=MAX_RESULTS)

    def validate_for(self, query: SavedSearch | SavedRead) -> None:
        ids = [message.telegram_message_id for message in self.messages]
        if ids != sorted(set(ids), reverse=True) or any(
            m.kind == "saved_copy" and (m.text is not None or m.text_truncated)
            for m in self.messages
        ):
            raise CommandRuntimeError("saved_messages_response_invalid")
        if isinstance(query, SavedSearch):
            if self.anchor_id is None and len(ids) <= query.limit:
                return
        elif self.anchor_id == query.message_id and (
            not ids or (
                query.message_id in ids
                and sum(i > query.message_id for i in ids) <= query.radius
                and sum(i < query.message_id for i in ids) <= query.radius
            )
        ):
            return
        raise CommandRuntimeError("saved_messages_response_invalid")


def is_owned_saved_message(message: Any, owner_id: int) -> bool:
    from telethon.tl import types  # type: ignore[import-untyped]

    def is_owner(peer: Any) -> bool:
        return isinstance(peer, types.PeerUser) and bool(peer.user_id == owner_id)

    return (
        isinstance(message, types.Message)
        and is_owner(message.peer_id)
        and message.fwd_from is None
        and (message.saved_peer_id is None or is_owner(message.saved_peer_id))
        and (message.from_id is None or is_owner(message.from_id))
    )


def saved_message_protected(message: object) -> bool:
    """Check policy before reading any text, including a caption or its length."""
    return bool(
        getattr(message, "noforwards", True)
        or getattr(message, "ttl_period", None)
        or getattr(getattr(message, "media", None), "ttl_seconds", None)
    )


def _project_messages(
    response: Any, owner_id: int, limit: int, *, search: bool
) -> list[SavedMessage]:
    from telethon.tl import types

    messages = getattr(response, "messages", None)
    if not isinstance(messages, list) or len(messages) > limit:
        raise CommandRuntimeError("saved_messages_response_invalid")

    def is_owner(peer: Any) -> bool:
        return isinstance(peer, types.PeerUser) and peer.user_id == owner_id

    results: dict[int, SavedMessage] = {}
    for message in messages:
        if isinstance(message, (types.MessageEmpty, types.MessageService)):
            continue
        if not isinstance(message, types.Message) or not is_owner(message.peer_id):
            raise CommandRuntimeError("saved_messages_response_invalid")
        protected = saved_message_protected(message)
        if protected and search:
            # Even an ID-only search hit would expose a protected match.
            continue
        owned = is_owned_saved_message(message, owner_id)
        content = message.message if owned and not protected else None
        results[message.id] = SavedMessage(
            telegram_message_id=message.id,
            telegram_sent_at=message.date,
            kind="owned" if owned else "saved_copy",
            text=content[:MAX_TEXT] if content is not None else None,
            text_truncated=content is not None and len(content) > MAX_TEXT,
        )
    return sorted(results.values(), key=lambda message: message.telegram_message_id, reverse=True)


async def read_saved_messages(
    invoke: Callable[[Any], Awaitable[Any]], *, owner_id: int, query: SavedSearch | SavedRead
) -> SavedReadResult:
    from telethon.tl import functions, types

    self_peer = types.InputPeerSelf()
    request: functions.messages.SearchRequest | functions.messages.GetHistoryRequest
    if isinstance(query, SavedSearch):
        limit = query.limit
        request = functions.messages.SearchRequest(
            peer=self_peer,
            q=query.query,
            filter=types.InputMessagesFilterEmpty(),
            min_date=None,
            max_date=None,
            offset_id=0,
            add_offset=0,
            limit=limit,
            max_id=0,
            min_id=0,
            hash=0,
        )
        anchor = None
    else:
        anchor = query.message_id
        limit = 2 * query.radius + 1
        request = functions.messages.GetHistoryRequest(
            peer=self_peer,
            offset_id=anchor,
            offset_date=None,
            add_offset=-(query.radius + 1),
            limit=limit,
            min_id=0,
            max_id=0,
            hash=0,
        )
    messages = _project_messages(
        await invoke(request), owner_id, limit, search=isinstance(query, SavedSearch)
    )
    if isinstance(query, SavedRead):
        newer = [m for m in messages if m.telegram_message_id > query.message_id]
        center = [m for m in messages if m.telegram_message_id == query.message_id]
        older = [m for m in messages if m.telegram_message_id < query.message_id]
        start = max(0, len(newer) - query.radius)
        messages = newer[start:] + center + older[:query.radius] if center else []
    result = SavedReadResult(
        account="RU", dialog="saved_messages", anchor_id=anchor, messages=messages
    )
    result.validate_for(query)
    return result
