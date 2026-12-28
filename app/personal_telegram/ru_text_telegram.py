"""Exact MTProto dispatch and readback for an owner-selected RU dialog."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from app.core.owner_trial_command import owner_approval
from app.personal_telegram.command_scope import CommandRuntimeError, PeerIdentity
from app.personal_telegram.dialog_catalog import CONTROL_GROUP_TITLE
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.local_runtime import _confirmed_message_id
from app.personal_telegram.ru_formatting import Entities, native, observed
from app.personal_telegram.ru_history import HistoryTarget, ResolvedHistory, _resolve, exact_message


def text_peer(target: HistoryTarget) -> PeerIdentity:
    from telethon import utils  # type: ignore[import-untyped]
    from telethon.tl import types  # type: ignore[import-untyped]

    peer_id, kind = utils.resolve_id(target.peer_id)
    return PeerIdentity(
        {types.PeerUser: "user", types.PeerChat: "chat", types.PeerChannel: "channel"}[kind],
        peer_id,
    )


@dataclass(frozen=True, slots=True)
class TextDraft:
    target: HistoryTarget
    text: str
    reply_id: int | None
    topic_root: int | None
    entities: Entities = ()
    require_owner_pair: bool = False

    @property
    def anchor(self) -> int | None:
        return self.reply_id or self.topic_root


def _topic_of(row: Any) -> int | None:
    from telethon.tl import types

    if isinstance(getattr(row, "action", None), types.MessageActionTopicCreate):
        return int(row.id)
    reply = getattr(row, "reply_to", None)
    if reply is not None and getattr(reply, "forum_topic", False):
        return int(reply.reply_to_top_id or reply.reply_to_msg_id)
    return None


class TelegramRuText:
    def __init__(
        self, client: Any, *, owner_id: int, by_id: int | None, group_id: int | None,
    ) -> None:
        self.client = client
        self.owner_id = owner_id
        self.by_id = by_id
        self.group_id = group_id
        self.before_publish: Callable[[], Awaitable[None]] | None = None
        self.excluded_id: int | None = None
        self.excluded_username = ""

    async def check_destination(
        self, target: HistoryTarget, *, require_owner_pair: bool = False,
    ) -> tuple[ResolvedHistory, bool]:
        from telethon import utils
        from telethon.tl import types
        if target.peer_id == self.excluded_id:
            raise CommandRuntimeError("by_sender_recipient_excluded")
        kind = target.entry.kind
        if require_owner_pair and kind != "group":
            raise CommandRuntimeError("ru_text_owner_pair_requires_basic_group")
        if kind == "group" and (
            require_owner_pair or target.peer_id == self.group_id
            or target.entry.label == CONTROL_GROUP_TITLE
        ):
            if self.by_id is None:
                raise CommandRuntimeError("group_membership_unavailable")
            group = TelegramOwnerGroup(self.client, self.owner_id, target.peer_id, self.by_id)
            await group.resolve()
            await group.check_write(None)
            dialog = ResolvedHistory(
                target, group.peer, self.owner_id, self.by_id, None, display_name=group.title,
            )
            forum = False
        else:
            # Do not use a catalog label to decide whether a peer is an enrolled control.
            dialog = await _resolve(self.client, target, self.owner_id, None, None)
            forum = False
            if kind != "saved":
                entity = await self.client.get_entity(dialog.peer)
                if self.excluded_username and (
                    "@" + (getattr(entity, "username", None) or "").casefold()
                ) == self.excluded_username.casefold():
                    raise CommandRuntimeError("by_sender_recipient_excluded")
                expected = {
                    "person": types.User, "bot": types.User, "group": types.Chat,
                    "supergroup": types.Channel, "channel": types.Channel,
                }[kind]
                if not isinstance(entity, expected) or utils.get_peer_id(entity) != target.peer_id:
                    raise CommandRuntimeError("ru_text_peer_unavailable")
                if isinstance(entity, types.User) and (
                    bool(entity.bot) != (kind == "bot") or entity.deleted
                ):
                    raise CommandRuntimeError("ru_text_peer_unavailable")
                if isinstance(entity, types.Chat) and entity.migrated_to is not None:
                    raise CommandRuntimeError("group_peer_migrated")
                if any(getattr(entity, flag, False) for flag in ("left", "deactivated")):
                    raise CommandRuntimeError("ru_text_write_forbidden")
                admin = getattr(entity, "admin_rights", None)
                creator = getattr(entity, "creator", False)
                if kind == "channel" and not (creator or getattr(admin, "post_messages", False)):
                    raise CommandRuntimeError("ru_text_write_forbidden")
                rights = [getattr(entity, "banned_rights", None)]
                if not (creator or admin):
                    rights.append(getattr(entity, "default_banned_rights", None))
                if any(right and (right.send_messages or right.send_plain) for right in rights):
                    raise CommandRuntimeError("ru_text_write_forbidden")
                if kind in {"channel", "supergroup"} and (
                    bool(entity.broadcast) != (kind == "channel")
                ):
                    raise CommandRuntimeError("ru_text_peer_unavailable")
                dialog = replace(
                    dialog, display_name=utils.get_display_name(entity) or target.entry.label,
                    bot_username=(getattr(entity, "username", None) or "").casefold()
                    if kind == "bot" else "",
                )
                forum = bool(getattr(entity, "forum", False))

        return dialog, forum

    async def check(self, draft: TextDraft) -> tuple[ResolvedHistory, int | None]:
        from telethon.tl import functions, types

        dialog, forum = await self.check_destination(
            draft.target, require_owner_pair=draft.require_owner_pair,
        )
        if draft.anchor is None:
            return dialog, None
        source = await exact_message(self.client, dialog, draft.anchor)
        if not forum:
            if draft.topic_root is not None:
                raise CommandRuntimeError("ru_text_topic_invalid")
            return dialog, None
        topic = _topic_of(source)
        if draft.topic_root is not None and topic != draft.topic_root:
            raise CommandRuntimeError("ru_text_topic_invalid")
        if topic is not None:
            listing = await self.client(functions.messages.GetForumTopicsByIDRequest(
                peer=dialog.peer, topics=[topic],
            ))
            found = next((item for item in listing.topics if item.id == topic), None)
            if not isinstance(found, types.ForumTopic) or found.closed:
                raise CommandRuntimeError("ru_text_topic_unavailable")
            dialog = replace(dialog, topic_title=found.title)
        return dialog, topic

    async def send(
        self, dialog: ResolvedHistory, draft: TextDraft, topic: int | None, random_id: int,
    ) -> int | None:
        from telethon.tl import functions, types

        # Also fence any old ticket issued before this check was installed.
        if owner_approval(draft.text.strip()):
            raise CommandRuntimeError("ru_text_write_forbidden")
        reply = None
        if draft.anchor is not None:
            reply = types.InputReplyToMessage(
                reply_to_msg_id=draft.anchor,
                top_msg_id=topic if topic != draft.anchor else None,
            )
        response = await self.client(functions.messages.SendMessageRequest(
            dialog.peer, draft.text, no_webpage=True, random_id=random_id, reply_to=reply,
            entities=native(draft.entities) or None,
        ))
        message_id = _confirmed_message_id(response, random_id)
        return message_id if message_id is not None and message_id < 2**31 - 1 else None

    async def reconcile(self, draft: TextDraft, topic: int | None, message_id: int) -> datetime:
        if draft.require_owner_pair:
            dialog, _ = await self.check_destination(draft.target, require_owner_pair=True)
        else:
            dialog = await self.resolve_readback(draft.target)
        return await self.verify(dialog, draft, topic, message_id)

    async def resolve_readback(self, target: HistoryTarget) -> ResolvedHistory:
        # Preserve the group verification used by existing outgoing operations.
        return await _resolve(
            self.client, target, self.owner_id, self.by_id, None,
            check_group=target.entry.label == CONTROL_GROUP_TITLE,
        )

    async def verify(
        self, dialog: ResolvedHistory, draft: TextDraft, topic: int | None, message_id: int,
    ) -> datetime:
        from telethon import utils
        from telethon.tl import types

        row = await exact_message(self.client, dialog, message_id)
        reply = getattr(row, "reply_to", None)
        reply_peer = getattr(reply, "reply_to_peer_id", None)
        outgoing = bool(row.out)
        if draft.target.entry.kind == "saved":
            saved_peer = getattr(row, "saved_peer_id", None)
            sender = getattr(row, "from_id", None)
            outgoing = (
                (outgoing and saved_peer is None
                 or isinstance(saved_peer, types.PeerUser) and saved_peer.user_id == self.owner_id)
                and (sender is None
                     or isinstance(sender, types.PeerUser) and sender.user_id == self.owner_id)
                and getattr(row, "fwd_from", None) is None
            )
        if (
            not isinstance(row, types.Message)
            or not outgoing
            or row.message != draft.text
            or observed(row) != draft.entities
            or getattr(reply, "reply_to_msg_id", None) != draft.anchor
            or (reply_peer is not None and utils.get_peer_id(reply_peer) != draft.target.peer_id)
            or (topic is not None and _topic_of(row) != topic)
            or not isinstance(row.date, datetime) or row.date.utcoffset() is None
        ):
            raise CommandRuntimeError("ru_text_delivery_unknown")
        return row.date.astimezone(UTC)
