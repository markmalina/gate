"""Prepare, send and reconcile Work documents using the owner RU session."""

import asyncio
import hashlib
import re
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4, uuid5

import httpx

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import _utc
from app.personal_telegram.ru_document_journal import RuDocumentJournal
from app.personal_telegram.ru_document_telegram import TelegramRuDocuments
from app.personal_telegram.ru_history import HistoryTarget, target_from_peer_ref
from app.personal_telegram.ru_text_bridge import _DENIAL_TYPES, _SEND_DENIALS, WithTelegramText
from app.personal_telegram.ru_text_contract import DocumentExecute, DocumentPrepare, DocumentResult
from app.personal_telegram.ru_text_telegram import TelegramRuText, text_peer
from app.personal_telegram.rx_bridge import safe_code
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxTokens,
    canonical,
    load_work_files,
)

_APPROVAL_PURPOSE = "ru-documents-v1"
_DOCUMENT_DENIALS = {
    "CHAT_SEND_DOCS_FORBIDDEN", "CHAT_SEND_MEDIA_FORBIDDEN", "FILE_REFERENCE_EXPIRED",
    "MEDIA_CAPTION_TOO_LONG", "MEDIA_INVALID", "MEDIA_EMPTY", "PEER_ID_INVALID",
}
_DOCUMENT_DENIAL_TYPES = {
    "".join(part.title() for part in code.split("_")) + "Error" for code in _DOCUMENT_DENIALS
}


class RuDocumentBridge:
    def __init__(
        self, journal: RuDocumentJournal, refs: RxTokens, with_telegram: WithTelegramText,
        *, rx_id: int | None, file_hosts: tuple[str, ...],
    ) -> None:
        self.journal = journal
        self.refs = refs
        self.with_telegram = with_telegram
        self.rx_key = f"user:{rx_id}" if rx_id is not None else None
        self.file_hosts = file_hosts

    async def call(
        self, query: DocumentPrepare | DocumentExecute | DocumentResult,
    ) -> dict[str, Any]:
        if isinstance(query, DocumentPrepare):
            return await self.prepare(query)
        if isinstance(query, DocumentExecute):
            return await self.execute(query)
        return await self.result(query)

    async def prepare(self, query: DocumentPrepare) -> dict[str, Any]:
        target = target_from_peer_ref(query.peer_ref, self.refs)
        if target.entry.kind != "bot":
            raise CommandRuntimeError("ru_document_bot_required")
        if any(
            not file.file_name or file.file_name in {".", ".."}
            or re.search(r"[/\\\x00-\x1f\x7f]", file.file_name)
            for file in query.files
        ):
            raise CommandRuntimeError("rx_work_file_name_invalid")
        peer_key = text_peer(target).key
        captions = query.captions if query.captions is not None else [""] * len(query.files)
        operation = uuid5(
            self.journal.store.scope.binding_id,
            f"ru-documents:{self.journal.namespace}:{query.request_key}",
        )
        row = await self.journal.lookup(operation)
        if row is None:
            files = await load_work_files(query.files, self.file_hosts)

            async def resolve(telegram: TelegramRuText) -> dict[str, Any]:
                _, recipient = await TelegramRuDocuments(telegram).resolve(target)
                return recipient

            recipient = await self.with_telegram(resolve)
            manifest = [file.public() for file in files]
            fingerprint = hashlib.sha256(canonical([peer_key, captions, manifest])).hexdigest()
            row = await self.journal.prepare_draft(operation, fingerprint, peer_key, {
                "target": target.dump(),
                "documents": [
                    {"file": file, "caption": caption, "status": "pending"}
                    for file, caption in zip(manifest, captions, strict=True)
                ],
                "receipt": {
                    "action": "documents", "account": "RU", "target_ref": query.peer_ref,
                    "peer_kind": "bot", "recipient": recipient,
                },
            })
            if row.fingerprint != fingerprint:
                raise CommandRuntimeError("request_key_payload_conflict")
        documents = self.journal.meta(row)["documents"]
        if (
            row.peer_key != peer_key or [item["caption"] for item in documents] != captions
            or [item["file"]["filename"] for item in documents] != [
                file.file_name for file in query.files
            ]
        ):
            raise CommandRuntimeError("request_key_payload_conflict")
        if _utc(row.expires_at) <= utc_now():
            row = await self.journal.renew_preview(operation)
        receipt = await self.journal.result(operation)
        if receipt["state"] == "prepared" or receipt["retryable"]:
            expires_at = _utc(row.expires_at).isoformat()
            receipt.update(
                approval=self.journal.tokens.encode({
                    "purpose": _APPROVAL_PURPOSE, "operation": operation.hex,
                    "digest": row.fingerprint, "expires_at": expires_at,
                }),
                expires_at=expires_at,
            )
        return receipt

    async def execute(self, query: DocumentExecute) -> dict[str, Any]:
        from telethon.errors import (  # type: ignore[import-untyped]
            FloodWaitError,
            RPCError,
            SlowModeWaitError,
        )

        try:
            ticket = self.journal.tokens.decode(query.approval)
            if ticket["purpose"] != _APPROVAL_PURPOSE or not isinstance(ticket["digest"], str):
                raise ValueError("Wrong ticket")
            operation = UUID(hex=ticket["operation"])
        except (CommandRuntimeError, KeyError, TypeError, ValueError):
            raise CommandRuntimeError("ru_text_approval_invalid") from None
        previous = await self.journal.lookup(operation)
        if previous is None or previous.fingerprint != ticket["digest"]:
            raise CommandRuntimeError("ru_text_approval_invalid")
        data = self.journal.meta(previous)
        # Work uploads local paths anew for each tool call. Names check the
        # requested slots, and each pending file is checked by content below.
        if [item["file"]["filename"] for item in data["documents"]] != [
            file.file_name for file in query.files
        ]:
            raise CommandRuntimeError("ru_document_files_changed")

        claim = uuid4()
        row, existing = await self.journal.claim(
            operation, ticket["digest"], self.rx_key, document_claim=claim,
            approval_expires_at=ticket.get("expires_at"),
        )
        if existing is not None:
            if existing.get("state") == "unknown":
                return await self.reconcile(operation, existing)
            return existing
        data = self.journal.meta(row)
        target = HistoryTarget.load(data["target"])
        random_ids = self.journal.random_ids(operation, len(query.files))
        index = next(
            index for index, item in enumerate(data["documents"]) if item["status"] != "delivered"
        )
        in_send = False

        async def dispatch(telegram: TelegramRuText) -> None:
            nonlocal index, in_send
            api = TelegramRuDocuments(telegram)
            dialog, _ = await api.resolve(target)
            last_delivered = 0
            for position, item in enumerate(data["documents"]):
                if item["status"] == "delivered":
                    last_delivered = item["message_id"]
                    continue
                index = position
                file, = await load_work_files([query.files[index]], self.file_hosts)
                if file.public() != item["file"]:
                    raise CommandRuntimeError("ru_document_files_changed")
                document = await api.upload(dialog, file)
                head = max(last_delivered, await api.head(dialog))
                await self.journal.arm_document(operation, claim, index, document.id, head)
                in_send = True
                message_id = await api.send(dialog, document, item["caption"], random_ids[index])
                in_send = False
                if message_id is not None:
                    await self.journal.acknowledge(operation, claim, index, message_id)
                found = await api.verify(dialog, {
                    **item, "after_id": head, "document_id": document.id, "message_id": message_id,
                })
                if found is None:
                    raise CommandRuntimeError("ru_document_delivery_unknown")
                await self.journal.delivered(operation, claim, index, *found)
                last_delivered = found[0]

        try:
            await self.with_telegram(dispatch)
        except (FloodWaitError, SlowModeWaitError) as exc:
            code = RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError) else RU_TEXT_FLOOD_WAIT
            await self.journal.stopped(
                operation, claim, index, code, definite=in_send, wait=(code, exc.seconds),
            )
        except RPCError as exc:
            denied = in_send and (
                exc.message in (_SEND_DENIALS | _DOCUMENT_DENIALS)
                or type(exc).__name__ in (_DENIAL_TYPES | _DOCUMENT_DENIAL_TYPES)
            )
            await self.journal.stopped(
                operation, claim, index, "ru_document_telegram_error", definite=denied,
            )
        except (CommandRuntimeError, httpx.HTTPError, TimeoutError, OSError) as exc:
            code = (
                safe_code(exc) if isinstance(exc, CommandRuntimeError) else "ru_document_io_error"
            )
            await self.journal.stopped(operation, claim, index, code, definite=False)
        except asyncio.CancelledError:
            await self.journal.stopped(
                operation, claim, index, "ru_document_dispatch_interrupted", definite=False,
            )
            raise
        receipt = await self.journal.result(operation)
        if receipt["state"] == "unknown":
            return await self.reconcile(operation, receipt)
        return receipt

    async def reconcile(self, operation: UUID, receipt: dict[str, Any]) -> dict[str, Any]:
        from telethon.errors import RPCError

        row = await self.journal.lookup(operation)
        if row is None or row.state != "unknown" or self.journal.waiting(row):
            return await self.journal.result(operation)
        data = self.journal.meta(row)
        index, item = next(
            (index, item) for index, item in enumerate(data["documents"])
            if item["status"] == "unknown"
        )

        async def readback(telegram: TelegramRuText) -> tuple[int, datetime] | None:
            api = TelegramRuDocuments(telegram)
            dialog, _ = await api.resolve(HistoryTarget.load(data["target"]))
            return await api.verify(dialog, item)

        try:
            found = await self.with_telegram(readback)
        except (CommandRuntimeError, RPCError, OSError, TimeoutError):
            return receipt
        if found is not None:
            await self.journal.delivered(operation, None, index, *found)
        return await self.journal.result(operation)

    async def result(self, query: DocumentResult) -> dict[str, Any]:
        from telethon.errors import RPCError

        operation = UUID(hex=query.operation_id.removeprefix("ru_text_"))
        row = await self.journal.lookup(operation)
        if row is None or self.journal.meta(row)["receipt"].get("action") != "documents":
            raise CommandRuntimeError("ru_text_operation_not_found")
        receipt = await self.journal.result(operation)
        if query.reconcile and receipt["state"] == "unknown":
            receipt = await self.reconcile(operation, receipt)
        identifiers = receipt["telegram_message_ids"]
        if not query.check_bot_replies or not identifiers:
            return receipt
        target = HistoryTarget.load(self.journal.meta(row)["target"])

        async def read_replies(telegram: TelegramRuText) -> dict[str, Any]:
            api = TelegramRuDocuments(telegram)
            dialog, _ = await api.resolve(target)
            return await api.bot_replies(dialog, identifiers)

        try:
            replies = await self.with_telegram(read_replies)
        except (CommandRuntimeError, RPCError, OSError, TimeoutError):
            replies = {"status": "unavailable", "messages": []}
        return {**receipt, "bot_replies": replies}
