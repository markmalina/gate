"""Use the RU send fence and encrypted journal for an ordered document batch."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import RuntimeOperationRow, _utc
from app.personal_telegram.ru_text_journal import _TICKET_TTL, FILE_SEND_ACTIONS, RuTextJournal
from app.personal_telegram.rx_operations import RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE


class RuDocumentJournal(RuTextJournal):
    def public(self, row: RuntimeOperationRow) -> dict[str, Any]:
        data = self.meta(row)
        items = [
            {
                **item["file"], **item.get("video", {}), "caption": item["caption"], "index": index,
                "delivery_status": item["status"], "error": item.get("error"),
                "telegram_message_id": (
                    item.get("message_id") if item["status"] == "delivered" else None
                ),
                "telegram_sent_at": item.get("sent_at"),
                "acknowledged_message_id": item.get("message_id"),
            }
            for index, item in enumerate(data["documents"])
        ]
        return {
            **data["receipt"], "operation_id": "ru_text_" + row.id.hex,
            "state": row.state, "error": row.error_code,
            "items": items,
            "telegram_message_ids": [
                item["telegram_message_id"] for item in items
                if item["delivery_status"] == "delivered"
            ],
            "retryable": row.state == "rejected" and _utc(row.expires_at) > utc_now(),
            "retry_at": (
                _utc(row.available_at).isoformat()
                if row.error_code in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE} else None
            ),
            **({"bot_replies": {"status": "not_checked", "messages": []}}
               if data["receipt"]["action"] == "documents" else {}),
        }

    @asynccontextmanager
    async def edit(
        self, operation: UUID,
    ) -> AsyncIterator[tuple[RuntimeOperationRow, dict[str, Any]]]:
        async with self.store.sessions.begin() as db:
            row = await self.lock(db, operation)
            data = self.meta(row)
            if data["receipt"].get("action") not in FILE_SEND_ACTIONS:
                raise CommandRuntimeError("ru_text_operation_not_found")
            yield row, data
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)

    async def lock(self, db: AsyncSession, operation: UUID) -> RuntimeOperationRow:
        row: RuntimeOperationRow | None = await db.scalar(
            self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
        )
        if row is None:
            raise CommandRuntimeError("ru_text_operation_not_found")
        return row

    async def renew_preview(self, operation: UUID) -> RuntimeOperationRow:
        async with self.edit(operation) as (row, _):
            now = utc_now()
            self.expire(row, now)
            if row.state in {"expired", "rejected"} and _utc(row.expires_at) <= now:
                row.expires_at = now + _TICKET_TTL
                if row.state == "expired":
                    row.state, row.error_code = "prepared", None
            return row

    @staticmethod
    def owns(row: RuntimeOperationRow, data: dict[str, Any], claim: UUID) -> bool:
        return row.state == "running" and data.get("active_claim") == claim.hex

    async def arm_document(
        self, operation: UUID, claim: UUID, index: int, document_id: int, after_id: int,
    ) -> None:
        async with self.edit(operation) as (row, data):
            now = utc_now()
            if (
                not self.owns(row, data, claim) or row.attempt_id is not None
                or min(_utc(row.expires_at), _utc(row.available_at)) <= now
            ):
                raise CommandRuntimeError("ru_text_approval_expired")
            item = data["documents"][index]
            if item["status"] not in {"pending", "failed"}:
                raise CommandRuntimeError("ru_text_reconciliation_required")
            item.update(
                status="unknown", document_id=document_id, after_id=after_id,
                message_id=None, error=None,
            )
            row.attempt_id = claim

    async def acknowledge(
        self, operation: UUID, claim: UUID, index: int, message_id: int,
    ) -> None:
        async with self.edit(operation) as (row, data):
            if self.owns(row, data, claim) and row.attempt_id == claim:
                data["documents"][index]["message_id"] = message_id

    async def delivered(
        self, operation: UUID, claim: UUID | None, index: int,
        message_id: int, sent_at: datetime,
    ) -> None:
        async with self.edit(operation) as (row, data):
            if claim is None:
                if row.state != "unknown" or data["documents"][index]["status"] != "unknown":
                    return
                if self.waiting(row):
                    return
            elif not self.owns(row, data, claim) or row.attempt_id != claim:
                return
            data["documents"][index].update(
                status="delivered", message_id=message_id, sent_at=sent_at.isoformat(), error=None,
            )
            row.attempt_id = None
            if all(item["status"] == "delivered" for item in data["documents"]):
                row.state, row.error_code = "succeeded", None
                row.telegram_sent_at = sent_at
                row.receipt_ref = f"telegram_{message_id}"
                row.available_at = utc_now() + timedelta(seconds=1)
            elif claim is None:
                row.state, row.error_code = "rejected", "ru_document_batch_incomplete"
                row.available_at = utc_now()

    @staticmethod
    def waiting(row: RuntimeOperationRow) -> bool:
        return (
            row.error_code in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE}
            and _utc(row.available_at) > utc_now()
        )

    async def pause_readback(self, operation: UUID, code: str, seconds: int) -> None:
        async with self.edit(operation) as (row, data):
            until = utc_now() + timedelta(seconds=max(1, seconds))
            if row.state == "unknown":
                if self.waiting(row):
                    until = max(until, _utc(row.available_at))
                row.available_at, row.error_code = until, code
            elif row.state == "succeeded":
                previous = data["receipt"].get("bot_reply_retry_at")
                if previous:
                    until = max(until, datetime.fromisoformat(previous))
                data["receipt"]["bot_reply_retry_at"] = until.isoformat()

    async def stopped(
        self, operation: UUID, claim: UUID, index: int, error: str,
        *, definite: bool, wait: tuple[str, int] | None = None,
    ) -> None:
        async with self.edit(operation) as (row, data):
            if not self.owns(row, data, claim):
                return
            item = data["documents"][index]
            unknown = item["status"] == "unknown" and not definite
            item.update(status="unknown" if unknown else "failed", error=error)
            row.state = "unknown" if unknown else "rejected"
            row.error_code = error
            if not unknown:
                row.attempt_id = None
            row.available_at = utc_now()
            if wait is not None:
                row.error_code, seconds = wait
                row.available_at += timedelta(seconds=max(1, seconds))
