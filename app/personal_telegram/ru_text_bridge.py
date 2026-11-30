"""Prepare and execute immutable owner text drafts without repeating a send."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID, uuid5

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import RuntimeOperationRow, _utc
from app.personal_telegram.ru_history import (
    HistoryTarget,
    target_from_message_ref,
    target_from_peer_ref,
)
from app.personal_telegram.ru_text_contract import TextExecute, TextPrepare, TextResult
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText, TextDraft, text_peer
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxTokens,
    canonical,
)

_SEND_DENIALS = frozenset({
    "CHAT_WRITE_FORBIDDEN", "CHAT_SEND_PLAIN_FORBIDDEN", "USER_IS_BLOCKED", "YOU_BLOCKED_USER",
    "REPLY_MESSAGE_ID_INVALID", "USER_PRIVACY_RESTRICTED", "TOPIC_CLOSED", "TOPIC_DELETED",
    "ALLOW_PAYMENT_REQUIRED", "CHAT_ADMIN_REQUIRED", "PEER_ID_INVALID", "CHANNEL_PRIVATE",
    "USER_BANNED_IN_CHANNEL", "MESSAGE_TOO_LONG",
})
_DENIAL_TYPES = {"".join(piece.title() for piece in code.split("_")) + "Error"
                 for code in _SEND_DENIALS}


class WithTelegramText(Protocol):
    def __call__[T](self, action: Callable[[TelegramRuText], Awaitable[T]], /) -> Awaitable[T]: ...


class RuTextBridge:
    def __init__(
        self, journal: RuTextJournal, refs: RxTokens, with_telegram: WithTelegramText,
        *, rx_id: int | None,
    ) -> None:
        self.journal = journal
        self.refs = refs
        self.with_telegram = with_telegram
        self.rx_key = f"user:{rx_id}" if rx_id is not None else None

    async def call(self, query: TextPrepare | TextExecute | TextResult) -> dict[str, Any]:
        if isinstance(query, TextResult):
            operation = UUID(hex=query.operation_id.removeprefix("ru_text_"))
            receipt = await self.journal.result(operation)
            if query.reconcile and receipt["state"] == "unknown":
                return await self.reconcile(operation, receipt)
            return receipt
        if isinstance(query, TextExecute):
            return await self.execute(query.approval)
        return await self.prepare(query)

    def anchor_id(self, ref: str | None, target: HistoryTarget) -> int | None:
        if ref is None:
            return None
        anchor, message_id = target_from_message_ref(ref, self.refs)
        if (anchor.peer_id, anchor.entry.kind) != (target.peer_id, target.entry.kind):
            raise CommandRuntimeError("ru_text_reply_peer_mismatch")
        return message_id

    async def prepare(self, query: TextPrepare) -> dict[str, Any]:
        target = target_from_peer_ref(query.peer_ref, self.refs)
        draft = TextDraft(
            target, query.text, self.anchor_id(query.reply_to, target),
            self.anchor_id(query.topic_ref, target),
        )
        operation = uuid5(
            self.journal.store.scope.binding_id,
            f"ru-text:{self.journal.namespace}:{query.request_key}",
        )
        peer_key = text_peer(target).key
        fingerprint = hashlib.sha256(canonical([
            peer_key, target.entry.kind, draft.text, draft.reply_id, draft.topic_root,
        ])).hexdigest()
        row = await self.journal.lookup(operation)
        if row is None:
            _, topic = await self.with_telegram(lambda telegram: telegram.check(draft))
            row = await self.journal.prepare_draft(operation, fingerprint, peer_key, {
                "target": target.dump(), "text": draft.text, "topic_root": draft.topic_root,
                "receipt": {
                    "account": "RU", "target_ref": query.peer_ref, "peer_kind": target.entry.kind,
                    "label": target.entry.label, "reply_to": draft.reply_id, "topic_id": topic,
                    "telegram_message_ids": [],
                },
            })
        return await self.preview(row, fingerprint)

    async def preview(self, row: RuntimeOperationRow, fingerprint: str) -> dict[str, Any]:
        if row.fingerprint != fingerprint:
            raise CommandRuntimeError("request_key_payload_conflict")
        if row.state != "prepared" or _utc(row.expires_at) <= utc_now():
            return await self.journal.result(row.id)
        return {
            **self.journal.public(row),
            "approval": self.journal.tokens.encode({
                "purpose": "ru-text-v1", "operation": row.id.hex, "digest": fingerprint,
            }),
            "expires_at": _utc(row.expires_at).isoformat(),
            "text": self.journal.meta(row)["text"],
        }

    async def reconcile(self, operation: UUID, receipt: dict[str, Any]) -> dict[str, Any]:
        from telethon.errors import RPCError  # type: ignore[import-untyped]

        row = await self.journal.lookup(operation)
        if row is None or row.state != "unknown":
            return await self.journal.result(operation)
        if row.error_code in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE}:
            if _utc(row.available_at) > utc_now():
                return receipt
        data = self.journal.meta(row)
        message_id = data.get("provider_message_id")
        if type(message_id) is not int:
            return receipt
        draft = restore_draft(data)

        async def readback(telegram: TelegramRuText) -> datetime:
            return await telegram.reconcile(draft, receipt["topic_id"], message_id)

        try:
            sent_at = await self.with_telegram(readback)
        except (CommandRuntimeError, OSError, TimeoutError, RPCError):
            return receipt
        return await self.journal.settle(
            operation, state="succeeded", telegram_id=message_id, sent_at=sent_at,
        )

    async def execute(self, approval: str) -> dict[str, Any]:
        from telethon.errors import (
            FloodWaitError,
            RPCError,
            SlowModeWaitError,
        )

        try:
            ticket = self.journal.tokens.decode(approval)
            if ticket["purpose"] != "ru-text-v1" or not isinstance(ticket["digest"], str):
                raise ValueError("Wrong ticket")
            operation = UUID(hex=ticket["operation"])
        except (CommandRuntimeError, KeyError, TypeError, ValueError):
            raise CommandRuntimeError("ru_text_approval_invalid") from None
        row, existing = await self.journal.claim(operation, ticket["digest"], self.rx_key)
        if existing is not None:
            return existing
        data = self.journal.meta(row)
        receipt = data["receipt"]
        draft = restore_draft(data)
        in_send_rpc = False
        armed = False
        telegram_id: int | None = None
        sent_at: datetime | None = None
        state = "rejected"
        code: str | None = "ru_text_dispatch_interrupted"
        wait_code, wait_seconds = None, None

        async def dispatch(telegram: TelegramRuText) -> None:
            nonlocal armed, in_send_rpc, telegram_id, sent_at
            dialog, topic = await telegram.check(draft)
            if topic != receipt["topic_id"]:
                raise CommandRuntimeError("ru_text_topic_changed")
            random_id = self.journal.random_ids(operation, 1)[0]
            await self.journal.arm(operation, random_id)
            armed = in_send_rpc = True
            telegram_id = await telegram.send(dialog, draft, topic, random_id)
            in_send_rpc = False
            if telegram_id is None:
                raise CommandRuntimeError("ru_text_delivery_unknown")
            await self.journal.checkpoint(operation, telegram_id)
            sent_at = await telegram.verify(dialog, draft, topic, telegram_id)

        try:
            await self.with_telegram(dispatch)
        except (FloodWaitError, SlowModeWaitError) as exc:
            if not in_send_rpc and armed:
                state, code = "unknown", "ru_text_delivery_unknown"
            wait_code = (
                RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError) else RU_TEXT_FLOOD_WAIT
            )
            wait_seconds = exc.seconds
        except RPCError as exc:
            denied = exc.message in _SEND_DENIALS or type(exc).__name__ in _DENIAL_TYPES
            if denied and (in_send_rpc or not armed):
                code = "ru_text_write_forbidden"
            elif armed:
                state, code = "unknown", "ru_text_delivery_unknown"
        except CommandRuntimeError as exc:
            if armed:
                state, code = "unknown", "ru_text_delivery_unknown"
            else:
                code = str(exc)
        except (OSError, TimeoutError, ValueError):
            if armed:
                state, code = "unknown", "ru_text_delivery_unknown"
        finally:
            if sent_at is not None:
                state, code = "succeeded", None
            elif armed and state == "rejected" and code == "ru_text_dispatch_interrupted":
                if wait_code is None or not in_send_rpc:
                    state, code = "unknown", "ru_text_delivery_unknown"
            result = await self.journal.settle(
                operation, state=state, code=code, telegram_id=telegram_id, sent_at=sent_at,
                wait_code=wait_code, wait_seconds=wait_seconds,
            )
        return result


def restore_draft(data: dict[str, Any]) -> TextDraft:
    return TextDraft(
        HistoryTarget.load(data["target"]), data["text"], data["receipt"]["reply_to"],
        data["topic_root"],
    )
