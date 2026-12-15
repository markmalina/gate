"""Check the exact Telegram basic group and its two enrolled participants."""

from __future__ import annotations

from typing import Any

from app.personal_telegram.by_telegram import OwnerTelegramDialog
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.group_contract import GROUP_DIRECTION


class TelegramOwnerGroup(OwnerTelegramDialog):
    error_prefix = "group"
    outgoing_direction = GROUP_DIRECTION
    incoming_direction = "by_in_group"

    def __init__(self, client: Any, owner_id: int, peer_id: int, by_id: int):
        super().__init__(client, owner_id, peer_id, incoming_sender_id=by_id)
        self.can_write = False
        self.title = ""

    async def resolve(self) -> None:
        from telethon import utils  # type: ignore[import-untyped]
        from telethon.tl import functions, types  # type: ignore[import-untyped]

        chat_id, peer_type = utils.resolve_id(self.peer_id)
        if peer_type is not types.PeerChat:
            raise CommandRuntimeError("group_peer_type_unsupported")
        response = await self.client(functions.messages.GetFullChatRequest(chat_id))
        chat = next((item for item in response.chats if item.id == chat_id), None)
        if isinstance(chat, types.Chat) and chat.migrated_to is not None:
            raise CommandRuntimeError("group_peer_migrated")
        if (
            not isinstance(chat, types.Chat) or chat.left or chat.deactivated
            or not isinstance(response.full_chat, types.ChatFull)
            or response.full_chat.id != chat_id
        ):
            raise CommandRuntimeError("group_membership_unavailable")
        participants = response.full_chat.participants
        if not isinstance(participants, types.ChatParticipants) or participants.chat_id != chat_id:
            raise CommandRuntimeError("group_membership_unavailable")
        users = {member.user_id: member for member in participants.participants}
        if (
            len(participants.participants) != 2
            or users.keys() != {self.owner_id, self.incoming_sender_id}
            or not isinstance(users[self.incoming_sender_id], types.ChatParticipantCreator)
            or not isinstance(users[self.owner_id], types.ChatParticipant)
        ):
            raise CommandRuntimeError("group_membership_changed")
        self.title = chat.title
        rights = chat.default_banned_rights
        self.can_write = not (rights and (rights.send_messages or rights.send_plain))
        self.restricted_history = bool(chat.noforwards or response.full_chat.ttl_period)
        self.peer = types.InputPeerChat(chat_id)

    def verify(self, message: Any) -> bool:
        from telethon.tl import types

        return (
            isinstance(message, types.Message)
            and isinstance(message.peer_id, types.PeerChat)
            and message.peer_id.chat_id == self.peer.chat_id
            and isinstance(message.from_id, types.PeerUser)
            and message.from_id.user_id == (
                self.owner_id if message.out else self.incoming_sender_id
            )
        )

    async def check_write(self, reply_to: int | None) -> None:
        if not self.can_write:
            raise CommandRuntimeError("group_write_forbidden")
        await super().check_write(reply_to)
