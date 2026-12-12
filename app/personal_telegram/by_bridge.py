"""Prepare, execute and read one scoped owner BY text pilot."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID, uuid4

from app.personal_telegram.by_contract import DIRECTION, ByExecute, ByRead, ByResult, BySend
from app.personal_telegram.by_telegram import OwnerTelegramDialog
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.group_contract import GROUP_DIRECTION
from app.personal_telegram.owner_dialog_history import read_owner_history
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxOperations,
    canonical,
)


class ByCall(Protocol):
    def __call__[T](
        self, function: Callable[[OwnerTelegramDialog], Awaitable[T]], /
    ) -> Awaitable[T]: ...


def fingerprint(query: BySend) -> str:
    body = query.model_dump(mode="json", exclude={"approval"})
    return hashlib.sha256(canonical(body)).hexdigest()


class ByBridge:
    error_prefix = "by"
    recipient = "BY"
    direction = DIRECTION
    pre_send_errors = frozenset({"by_peer_mismatch", "by_message_not_found"})

    def __init__(self, peer_id: int, journal: RxOperations, with_telegram: ByCall):
        self.peer_id = peer_id
        self.journal = journal
        self.with_telegram = with_telegram

    async def call(self, query: BySend | ByRead | ByResult) -> dict[str, Any]:
        if query.peer_id != self.peer_id:
            raise CommandRuntimeError(f"{self.error_prefix}_peer_mismatch")
        if isinstance(query, ByRead):
            if query.message_id is not None or query.after_id is not None:
                return await self.with_telegram(lambda tg: tg.read(query, self.journal.tokens))
            try:
                return await self.with_telegram(
                    lambda tg: read_owner_history(tg, query, self.journal.tokens),
                )
            except CommandRuntimeError as exc:
                if str(exc) not in self.pre_send_errors:
                    raise
                return {
                    "state": "unavailable", "reason": str(exc), "peer_id": self.peer_id,
                    "messages": [], "next_cursor": None, "snapshot_id": None,
                }
        if isinstance(query, ByResult):
            reference = query.operation_id.removeprefix(self.journal.dialog.operation_prefix)
            receipt = await self.journal.get(UUID(hex=reference))
            return self.render_receipt(receipt)
        if isinstance(query, ByExecute):
            return await self.execute(query)
        await self.with_telegram(lambda tg: tg.check_reply(query))
        operation = uuid4()
        return {
            "state": "prepared",
            "operation_id": self.journal.dialog.operation_prefix + operation.hex,
            "approval": self.journal.tokens.encode({
                "purpose": f"{self.error_prefix}-text",
                "operation": operation.hex, "digest": fingerprint(query),
            }),
            "from": "RU",
            "to": self.recipient,
            "peer_id": self.peer_id,
            "payload": query.model_dump(mode="json", exclude={"peer_id"}),
        }

    def render_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        if receipt["state"] == "running" or receipt.get("error") == "rx_delivery_unknown":
            receipt = {
                **receipt, "state": "unknown", "error": f"{self.error_prefix}_delivery_unknown",
            }
        return {**receipt, "peer_id": self.peer_id}

    async def execute(self, query: ByExecute) -> dict[str, Any]:
        from telethon.errors import (  # type: ignore[import-untyped]
            FloodWaitError,
            RPCError,
            SlowModeWaitError,
        )

        ticket = self.journal.tokens.decode(query.approval)
        if (
            ticket.get("purpose") != f"{self.error_prefix}-text"
            or ticket.get("digest") != fingerprint(query)
        ):
            raise CommandRuntimeError(f"{self.error_prefix}_approval_payload_changed")
        operation = UUID(hex=ticket["operation"])
        existing = await self.journal.reserve(
            operation, ticket["digest"], self.direction, 1, "text",
        )
        if existing is not None:
            return self.render_receipt(existing)
        retry_after = None
        state = "unknown"
        code: str | None = f"{self.error_prefix}_delivery_unknown"
        details = None
        try:
            message = await self.with_telegram(
                lambda tg: tg.send(
                    query, self.journal.random_ids(operation, 1)[0],
                    lambda ids: self.journal.acknowledge_ids(operation, ids),
                )
            )
            state, code = "succeeded", None
            details = {
                "telegram_message_ids": [message["message_id"]],
                "telegram_sent_at": message["sent_at"],
                "reply_to": message["reply_to"],
                "sender_id": message["sender_id"],
            }
        except CommandRuntimeError as error:
            if str(error) in self.pre_send_errors or str(error) == "session_owner_unavailable":
                state, code = "rejected", str(error)
        except (FloodWaitError, SlowModeWaitError) as wait:
            retry_after = wait.seconds
            state = "rejected"
            code = RU_TEXT_SLOW_MODE if isinstance(wait, SlowModeWaitError) else RU_TEXT_FLOOD_WAIT
        except RPCError as error:
            if error.message in {
                "CHAT_WRITE_FORBIDDEN", "USER_IS_BLOCKED", "YOU_BLOCKED_USER",
                "REPLY_MESSAGE_ID_INVALID", "USER_PRIVACY_RESTRICTED",
            }:
                state, code = "rejected", f"{self.error_prefix}_telegram_send_denied"
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            result = await self.journal.finish(
                operation, state=state, code=code, details=details, retry_after=retry_after,
            )
        return self.render_receipt(result)


class GroupBridge(ByBridge):
    error_prefix = "group"
    recipient = "private_group"
    direction = GROUP_DIRECTION
    pre_send_errors = frozenset({
        "group_peer_mismatch", "group_message_not_found", "group_write_forbidden",
        "group_peer_type_unsupported", "group_peer_migrated", "group_membership_unavailable",
        "group_membership_changed",
    })
