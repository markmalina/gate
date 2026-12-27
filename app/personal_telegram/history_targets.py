"""Resolve a selected Telegram peer and check exact message ownership."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import ModuleType
from typing import Any, Literal

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    CONTROL_GROUP_TITLE,
    CatalogEntry,
    decode_dialog_ref,
)
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.history_contract import (
    _ACCESS_ERRORS,
    _MAX_ID,
    ChannelGrant,
    HistoryTarget,
    ResolvedHistory,
)
from app.personal_telegram.rx_operations import RxTokens


def history_telegram() -> tuple[ModuleType, ModuleType, type[Exception]]:
    """One lazy dependency boundary for the optional, untyped Telegram client."""
    from telethon import utils  # type: ignore[import-untyped]
    from telethon.errors import RPCError  # type: ignore[import-untyped]
    from telethon.tl import types  # type: ignore[import-untyped]

    return utils, types, RPCError


async def resolve_group_target(client: Any, selector: int | str) -> HistoryTarget:
    from telethon import utils
    from telethon.errors import (
        ChannelPrivateError,
        UsernameInvalidError,
        UsernameNotOccupiedError,
    )
    from telethon.tl import types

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
