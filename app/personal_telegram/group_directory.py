# mypy: disable-error-code=import-untyped
"""Read participants and common groups through exact, owner-scoped catalog targets."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal, cast

from pydantic import AwareDatetime, Field, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    CONTROL_GROUP_TITLE,
    SNAPSHOT_SECONDS,
    CatalogEntry,
    DialogCard,
    dialog_access_hash,
    make_dialog_card,
    read_dialog_peer,
)
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.rx_contract import RxInput
from app.personal_telegram.rx_operations import RxTokens, canonical

MEMBERS_TOOL = "gate_personal_ru_members"
COMMON_GROUPS_TOOL = "gate_personal_ru_common_groups"
GROUP_DIRECTORY_PATH = "/gate-m/personal/ru-group-directory"
GroupTool = Literal["gate_personal_ru_members", "gate_personal_ru_common_groups"]
GroupKind = Literal["group", "supergroup", "person"]
GroupCoverage = Literal[
    "complete", "more", "provider_limited", "telegram_changed", "scan_limit", "unavailable",
]
GroupState = Literal["ok", "empty", "participants_hidden", "access_denied", "group_migrated"]
MAX_SCAN = 400


class GroupLookup(RxInput):
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    cursor: str | None = Field(default=None, min_length=1, max_length=32000)
    page_size: int = Field(default=10, ge=1, le=20)

    @model_validator(mode="after")
    def exact_selector(self) -> GroupLookup:
        if (self.peer_ref is None) == (self.cursor is None):
            raise ValueError("Provide one catalog peer reference or one continuation cursor")
        return self


GROUP_DIRECTORY_INPUTS = {MEMBERS_TOOL: GroupLookup, COMMON_GROUPS_TOOL: GroupLookup}


class MemberCard(RxInput):
    account: Literal["RU", "BY"] | None = None
    role: Literal["creator", "admin", "member"] | None = None


class GroupDirectoryPage(RxInput):
    target_kind: GroupKind
    as_of: AwareDatetime
    state: GroupState
    coverage: GroupCoverage
    items: list[MemberCard | DialogCard] = Field(max_length=20)
    next_cursor: str | None = Field(max_length=32000)
    directory_rpc_count: int = Field(ge=0, le=2)


def _start_or_continue(
    tool: GroupTool, query: GroupLookup, tokens: RxTokens, now: int,
) -> dict[str, Any]:
    if query.cursor is not None:
        try:
            state = tokens.decode(query.cursor)
            if (state.get("purpose") == tool and 0 <= now - state["as_of"] <= SNAPSHOT_SECONDS):
                return state
        except (CommandRuntimeError, KeyError, TypeError):
            pass
        raise CommandRuntimeError("group_directory_cursor_invalid_or_expired")

    assert query.peer_ref is not None
    ref = read_dialog_peer(query.peer_ref, tokens, now)
    kind = ref["entry"]["kind"]
    if (tool == MEMBERS_TOOL and kind not in {"group", "supergroup"}) or (
        tool == COMMON_GROUPS_TOOL and kind != "person"
    ):
        raise CommandRuntimeError("group_directory_wrong_target_kind")
    if kind != "group" and type(ref.get("access_hash")) is not int:
        raise CommandRuntimeError("group_directory_reselect_target")
    return {
        "purpose": tool, "kind": kind, "peer": ref["peer"], "access_hash": ref.get("access_hash"),
        "as_of": now, "offset": 0, "seen": [], "scanned": 0, "signature": None, "omitted": False,
    }


def _page(
    state: dict[str, Any], tokens: RxTokens, calls: int, *,
    items: list[MemberCard | DialogCard] | None = None,
    status: GroupState = "ok", coverage: GroupCoverage = "complete",
) -> GroupDirectoryPage:
    rows = items or []
    if status == "ok" and not rows and coverage == "complete" and state["scanned"] == 0:
        status = "empty"
    if status in {"participants_hidden", "access_denied", "group_migrated"}:
        coverage = "unavailable"
    return GroupDirectoryPage(
        target_kind=state["kind"], as_of=datetime.fromtimestamp(state["as_of"], UTC),
        state=status, coverage=coverage, items=rows,
        next_cursor=tokens.encode(state) if coverage == "more" else None,
        directory_rpc_count=calls,
    )


def _member_card(member: Any, owner_id: int, by_id: int | None) -> MemberCard:
    from telethon.tl import types

    account: Literal["RU", "BY"]
    if member.user_id == owner_id:
        account = "RU"
    elif member.user_id == by_id:
        account = "BY"
    else:
        return MemberCard()
    role: Literal["creator", "admin", "member"] = "member"
    if isinstance(member, (types.ChatParticipantCreator, types.ChannelParticipantCreator)):
        role = "creator"
    elif isinstance(member, (types.ChatParticipantAdmin, types.ChannelParticipantAdmin)):
        role = "admin"
    return MemberCard(account=account, role=role)


async def _basic_members(
    client: Any, chat_id: int, state: dict[str, Any], tokens: RxTokens, page_size: int,
    owner_id: int, by_id: int | None,
) -> GroupDirectoryPage:
    from telethon import utils
    from telethon.errors import ChatAdminRequiredError, ChatIdInvalidError
    from telethon.tl import functions, types

    try:
        response = await client(functions.messages.GetFullChatRequest(chat_id))
    except (ChatAdminRequiredError, ChatIdInvalidError):
        return _page(state, tokens, 1, status="access_denied")
    if not isinstance(response, types.messages.ChatFull):
        raise CommandRuntimeError("group_directory_provider_response_invalid")
    chat = next((row for row in response.chats if row.id == chat_id), None)
    if isinstance(chat, types.Chat) and isinstance(chat.migrated_to, types.InputChannel):
        replacement = make_dialog_card(
            utils.get_peer_id(types.PeerChannel(chat.migrated_to.channel_id)),
            CatalogEntry(kind="supergroup", folder=None, label=None), tokens, state["as_of"],
            access_hash=chat.migrated_to.access_hash,
        )
        return _page(state, tokens, 1, status="group_migrated", items=[replacement])
    if not isinstance(chat, types.Chat) or chat.left or chat.deactivated:
        return _page(state, tokens, 1, status="access_denied")
    full = response.full_chat
    if not isinstance(full, types.ChatFull) or full.id != chat_id:
        raise CommandRuntimeError("group_directory_provider_response_invalid")
    roster = full.participants
    if isinstance(roster, types.ChatParticipantsForbidden) and roster.chat_id == chat_id:
        return _page(state, tokens, 1, status="participants_hidden")
    if not isinstance(roster, types.ChatParticipants) or roster.chat_id != chat_id:
        raise CommandRuntimeError("group_directory_provider_response_invalid")
    members = sorted(roster.participants, key=lambda member: member.user_id)
    ids = [member.user_id for member in members]
    signature = hashlib.sha256(canonical([(row.user_id, type(row).__name__) for row in members]))
    if len(set(ids)) != len(ids) or state["signature"] not in (None, signature.hexdigest()):
        return _page(state, tokens, 1, coverage="telegram_changed")
    state["signature"] = signature.hexdigest()
    consumed = state["offset"]
    selected = members[consumed:consumed + page_size]
    state["offset"] += len(selected)
    state["scanned"] += len(selected)
    return _page(
        state, tokens, 1, items=[_member_card(member, owner_id, by_id) for member in selected],
        coverage="more" if state["offset"] < len(members) else "complete",
    )


async def _supergroup_members(
    client: Any, channel_id: int, state: dict[str, Any], tokens: RxTokens, page_size: int,
    owner_id: int, by_id: int | None,
) -> GroupDirectoryPage:
    from telethon.errors import (
        ChannelInvalidError,
        ChannelPrivateError,
        ChatAdminRequiredError,
        UserNotParticipantError,
    )
    from telethon.tl import functions, types

    channel = types.InputChannel(channel_id, state["access_hash"])
    calls = 1
    try:
        response = await client(functions.channels.GetFullChannelRequest(channel))
        full = getattr(response, "full_chat", None)
        if not isinstance(full, types.ChannelFull) or full.id != channel_id:
            raise CommandRuntimeError("group_directory_provider_response_invalid")
        entity = next((
            row for row in response.chats if isinstance(row, types.Channel) and row.id == channel_id
        ), None)
        if entity is None or entity.left or not (entity.megagroup or entity.gigagroup):
            return _page(state, tokens, calls, status="access_denied")
        if full.participants_hidden and not (
            full.can_view_participants and (entity.creator or entity.admin_rights is not None)
        ):
            return _page(state, tokens, calls, status="participants_hidden")
        if not full.can_view_participants:
            return _page(state, tokens, calls, status="access_denied")
        limit = min(page_size, MAX_SCAN - state["offset"])
        calls += 1
        response = await client(functions.channels.GetParticipantsRequest(
            channel=channel, filter=types.ChannelParticipantsRecent(),
            offset=state["offset"], limit=limit, hash=0,
        ))
    except (
        ChannelInvalidError, ChannelPrivateError, ChatAdminRequiredError, UserNotParticipantError,
    ):
        return _page(state, tokens, calls, status="access_denied")
    if not isinstance(response, types.channels.ChannelParticipants) or response.count < 0:
        raise CommandRuntimeError("group_directory_provider_response_invalid")
    members = response.participants
    if len(members) > limit or any(
        type(getattr(row, "user_id", None)) is not int for row in members
    ):
        raise CommandRuntimeError("group_directory_provider_response_invalid")
    ids = [row.user_id for row in members]
    seen = set(state["seen"])
    if (
        (state["signature"] is not None and state["signature"] != response.count)
        or len(set(ids)) != len(ids) or seen.intersection(ids)
    ):
        return _page(state, tokens, calls, coverage="telegram_changed")
    state["signature"] = response.count
    state["seen"].extend(ids)
    state["offset"] += len(members)
    state["scanned"] += len(members)
    if state["offset"] > response.count:
        return _page(state, tokens, calls, coverage="telegram_changed")
    coverage: GroupCoverage = "complete"
    if state["offset"] < response.count:
        if not members:
            coverage = "provider_limited"
        else:
            coverage = "more" if state["offset"] < MAX_SCAN else "scan_limit"
    return _page(
        state, tokens, calls, coverage=coverage,
        items=[_member_card(member, owner_id, by_id) for member in members],
    )


async def _common_groups(
    client: Any, state: dict[str, Any], tokens: RxTokens, page_size: int,
    owner_id: int, by_id: int | None,
) -> GroupDirectoryPage:
    from telethon import utils
    from telethon.errors import (
        ChannelPrivateError,
        ChatAdminRequiredError,
        ChatIdInvalidError,
        UserIdInvalidError,
    )
    from telethon.tl import functions, types

    limit = min(page_size, MAX_SCAN - state["scanned"])
    try:
        result = await client(functions.messages.GetCommonChatsRequest(
            user_id=types.InputUser(state["peer"], state["access_hash"]),
            max_id=state["offset"], limit=limit + 1,
        ))
    except (ChannelPrivateError, UserIdInvalidError):
        return _page(state, tokens, 1, status="access_denied")
    if not isinstance(result, (types.messages.Chats, types.messages.ChatsSlice)):
        raise CommandRuntimeError("group_directory_provider_response_invalid")
    chats = result.chats
    ids = [row.id for row in chats]
    if (
        len(ids) > limit + 1
        or (state["offset"] and any(chat_id >= state["offset"] for chat_id in ids))
    ):
        return _page(state, tokens, 1, coverage="telegram_changed")
    rows = chats[:limit]
    state["scanned"] += len(rows)
    items: list[MemberCard | DialogCard] = []
    calls = 1
    for row in rows:
        if isinstance(row, types.Chat) and not (row.left or row.deactivated or row.migrated_to):
            kind: Literal["group", "supergroup"] = "group"
        elif isinstance(row, types.Channel) and not row.left and (row.megagroup or row.gigagroup):
            kind = "supergroup"
        else:
            state["omitted"] = True
            continue
        peer_id = utils.get_peer_id(row)
        label = None
        if (
            kind == "group" and by_id is not None and state["peer"] == by_id
            and row.title == CONTROL_GROUP_TITLE and calls == 1
        ):
            calls += 1
            try:
                await TelegramOwnerGroup(client, owner_id, peer_id, by_id).resolve()
            except (CommandRuntimeError, ChatAdminRequiredError, ChatIdInvalidError):
                pass
            else:
                label = CONTROL_GROUP_TITLE
        card = make_dialog_card(
            peer_id, CatalogEntry(kind=kind, folder=None, label=label), tokens, state["as_of"],
            access_hash=dialog_access_hash(row),
        )
        items.append(card)
    coverage: GroupCoverage = "provider_limited" if state["omitted"] else "complete"
    has_more = len(chats) > limit or (
        isinstance(result, types.messages.ChatsSlice) and result.count > state["scanned"]
    )
    if has_more:
        # Ordering matters only when the last raw ID must anchor another page.
        if ids != sorted(ids, reverse=True):
            coverage = "telegram_changed"
        elif not rows or (len(chats) > limit and ids[limit - 1] == ids[limit]):
            coverage = "provider_limited"
        elif state["scanned"] >= MAX_SCAN:
            coverage = "scan_limit"
        else:
            state["offset"] = rows[-1].id
            coverage = "more"
    return _page(state, tokens, calls, items=items, coverage=coverage)


async def read_group_directory(
    client: Any, tool: str, query: GroupLookup, tokens: RxTokens, *,
    owner_id: int, by_id: int | None,
) -> GroupDirectoryPage:
    from telethon import utils
    from telethon.tl import types

    if tool not in GROUP_DIRECTORY_INPUTS:
        raise CommandRuntimeError("group_directory_wrong_tool")
    now = int(datetime.now(UTC).timestamp())
    state = _start_or_continue(cast(GroupTool, tool), query, tokens, now)
    peer_id, peer_type = utils.resolve_id(state["peer"])
    if tool == COMMON_GROUPS_TOOL and peer_type is types.PeerUser and peer_id != owner_id:
        return await _common_groups(client, state, tokens, query.page_size, owner_id, by_id)
    if state["kind"] == "group" and peer_type is types.PeerChat:
        return await _basic_members(
            client, peer_id, state, tokens, query.page_size, owner_id, by_id,
        )
    if state["kind"] == "supergroup" and peer_type is types.PeerChannel:
        return await _supergroup_members(
            client, peer_id, state, tokens, query.page_size, owner_id, by_id,
        )
    raise CommandRuntimeError("group_directory_wrong_target_kind")
