"""MTProto operations for the one configured owner BY user."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.personal_telegram.by_contract import DIRECTION, ByRead, BySend
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.local_runtime import _confirmed_message_id
from app.personal_telegram.reply_window import replies
from app.personal_telegram.rx_telegram import _entities, _file, _stamp

if TYPE_CHECKING:
    from app.personal_telegram.rx_operations import RxTokens


class OwnerTelegramDialog(ABC):
    error_prefix = "by"
    outgoing_direction = DIRECTION
    incoming_direction = "by_to_ru"

    def __init__(self, client: Any, owner_id: int, peer_id: int, incoming_sender_id: int):
        self.client = client
        self.owner_id = owner_id
        self.peer_id = peer_id
        self.incoming_sender_id = incoming_sender_id
        self.peer: Any = None
        self.restricted_history = False

    @abstractmethod
    def verify(self, message: Any) -> bool:
        """Check the exact peer and expected sender before projecting a message."""

    async def get(self, message_id: int) -> Any:
        message = await self.client.get_messages(self.peer, ids=message_id)
        if not self.verify(message) or message.id != message_id:
            raise CommandRuntimeError(f"{self.error_prefix}_message_not_found")
        return message

    def project(self, message: Any) -> dict[str, Any]:
        protected = bool(
            self.restricted_history
            or getattr(message, "noforwards", False)
            or getattr(message, "ttl_period", None)
            or getattr(getattr(message, "media", None), "ttl_seconds", None)
        )
        attachment = _file(message) if not protected else None
        return {
            "message_id": message.id,
            "peer_id": self.peer_id,
            "sender_id": self.owner_id if message.out else self.incoming_sender_id,
            "direction": self.outgoing_direction if message.out else self.incoming_direction,
            "sent_at": _stamp(message.date),
            "reply_to": getattr(message.reply_to, "reply_to_msg_id", None),
            "kind": attachment[0] if attachment else "text" if not message.media else "media",
            "protected": protected,
            "text": None if protected else message.message,
        }

    async def read(self, query: ByRead, tokens: RxTokens | None = None) -> dict[str, Any]:
        if query.message_id is not None:
            message = await self.get(query.message_id)
            return {"state": "ok", "peer_id": self.peer_id, "messages": [self.project(message)]}
        assert query.after_id is not None

        if query.cursor and tokens is None:
            raise CommandRuntimeError("reply_cursor_unavailable")

        def encode(data: dict[str, Any]) -> str:
            if tokens is None:
                raise CommandRuntimeError("reply_cursor_unavailable")
            return str(tokens.encode(data))

        page = await replies(
            self, peer_id=self.peer_id, after=query.after_id, limit=query.limit,
            cursor=query.cursor, encode=encode, decode=tokens.decode if tokens else lambda _: {},
            project=self.project,
        )
        return {**page, "peer_id": self.peer_id}

    async def check_reply(self, query: BySend) -> None:
        await self.check_write(query.reply_to)

    async def check_write(self, reply_to: int | None) -> None:
        if reply_to is not None:
            await self.get(reply_to)

    async def send(
        self, query: BySend, random_id: int,
        acknowledge: Callable[[list[int]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        from telethon.tl import functions, types  # type: ignore[import-untyped]

        await self.check_reply(query)
        reply = types.InputReplyToMessage(query.reply_to) if query.reply_to is not None else None
        response = await self.client(functions.messages.SendMessageRequest(
            self.peer, query.text, no_webpage=not query.link_preview, random_id=random_id,
            reply_to=reply, entities=_entities(query.entities),
        ))
        message_id = _confirmed_message_id(response, random_id)
        unknown = f"{self.error_prefix}_delivery_unknown"
        if message_id is None:
            raise CommandRuntimeError(unknown)
        if acknowledge is not None:
            await acknowledge([message_id])
        try:
            message = await self.get(message_id)
        except CommandRuntimeError as exc:
            raise CommandRuntimeError(unknown) from exc
        result = self.project(message)
        if not message.out or message.message != query.text or result["reply_to"] != query.reply_to:
            raise CommandRuntimeError(unknown)
        return result


class TelegramBy(OwnerTelegramDialog):
    def __init__(self, client: Any, owner_id: int, peer_id: int, username: str):
        super().__init__(client, owner_id, peer_id, incoming_sender_id=peer_id)
        self.username = username

    async def resolve(self) -> None:
        from telethon.tl import functions, types

        if self.owner_id == self.peer_id:
            raise CommandRuntimeError("by_peer_mismatch")
        response = await self.client(functions.contacts.ResolveUsernameRequest(self.username))
        user = next(
            (u for u in response.users if isinstance(u, types.User) and u.id == self.peer_id),
            None,
        )
        if (
            user is None or user.bot or user.deleted or user.access_hash is None
            or not isinstance(response.peer, types.PeerUser)
            or response.peer.user_id != self.peer_id
        ):
            raise CommandRuntimeError("by_peer_mismatch")
        self.peer = types.InputPeerUser(self.peer_id, user.access_hash)

    def verify(self, message: Any) -> bool:
        from telethon.tl import types

        if (
            not isinstance(message, types.Message)
            or not isinstance(message.peer_id, types.PeerUser)
            or message.peer_id.user_id != self.peer_id
        ):
            return False
        sender = message.from_id
        return sender is None or (
            isinstance(sender, types.PeerUser)
            and sender.user_id == (self.owner_id if message.out else self.peer_id)
        )
