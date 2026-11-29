"""Prepare, execute and read one scoped owner BY text pilot."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID, uuid4

from app.personal_telegram.by_contract import DIRECTION, ByExecute, ByRead, ByResult, BySend
from app.personal_telegram.by_telegram import TelegramBy
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.rx_operations import RxOperations, canonical


class ByCall(Protocol):
    def __call__[T](self, function: Callable[[TelegramBy], Awaitable[T]], /) -> Awaitable[T]: ...


def fingerprint(query: BySend) -> str:
    body = query.model_dump(mode="json", exclude={"approval"})
    return hashlib.sha256(canonical(body)).hexdigest()


class ByBridge:
    def __init__(self, peer_id: int, journal: RxOperations, with_telegram: ByCall):
        self.peer_id = peer_id
        self.journal = journal
        self.with_telegram = with_telegram

    async def call(self, query: BySend | ByRead | ByResult) -> dict[str, Any]:
        if query.peer_id != self.peer_id:
            raise CommandRuntimeError("by_peer_mismatch")
        if isinstance(query, ByRead):
            return await self.with_telegram(lambda tg: tg.read(query))
        if isinstance(query, ByResult):
            receipt = await self.journal.get(UUID(hex=query.operation_id[3:]))
            return self.render_receipt(receipt)
        if isinstance(query, ByExecute):
            return await self.execute(query)
        await self.with_telegram(lambda tg: tg.check_reply(query))
        operation = uuid4()
        return {
            "state": "prepared",
            "operation_id": "by_" + operation.hex,
            "approval": self.journal.tokens.encode({
                "purpose": "by-text", "operation": operation.hex, "digest": fingerprint(query),
            }),
            "from": "RU",
            "to": "BY",
            "peer_id": self.peer_id,
            "payload": query.model_dump(mode="json", exclude={"peer_id"}),
        }

    def render_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        if receipt["state"] == "running" or receipt.get("error") == "rx_delivery_unknown":
            receipt = {**receipt, "state": "unknown", "error": "by_delivery_unknown"}
        return {**receipt, "peer_id": self.peer_id}

    async def execute(self, query: ByExecute) -> dict[str, Any]:
        from telethon.errors import RPCError  # type: ignore[import-untyped]

        ticket = self.journal.tokens.decode(query.approval)
        if ticket.get("purpose") != "by-text" or ticket.get("digest") != fingerprint(query):
            raise CommandRuntimeError("by_approval_payload_changed")
        operation = UUID(hex=ticket["operation"])
        existing = await self.journal.reserve(operation, ticket["digest"], DIRECTION, 1, "text")
        if existing is not None:
            return self.render_receipt(existing)
        state = "unknown"
        code: str | None = "by_delivery_unknown"
        details = None
        try:
            message = await self.with_telegram(
                lambda tg: tg.send(query, self.journal.random_ids(operation, 1)[0])
            )
            state, code = "succeeded", None
            details = {
                "telegram_message_ids": [message["message_id"]],
                "telegram_sent_at": message["sent_at"],
                "reply_to": message["reply_to"],
                "sender_id": message["sender_id"],
            }
        except CommandRuntimeError as error:
            if str(error) in {
                "by_peer_mismatch", "by_message_not_found", "session_owner_unavailable",
            }:
                state, code = "rejected", str(error)
        except RPCError as error:
            if error.message in {
                "CHAT_WRITE_FORBIDDEN", "USER_IS_BLOCKED", "YOU_BLOCKED_USER",
                "REPLY_MESSAGE_ID_INVALID", "USER_PRIVACY_RESTRICTED",
            }:
                state, code = "rejected", "by_telegram_send_denied"
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            result = await self.journal.finish(operation, state=state, code=code, details=details)
        return self.render_receipt(result)
