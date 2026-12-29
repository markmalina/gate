"""Owner-selected media, sharing the text dispatch fence and Telegram upload implementation."""

import asyncio
import logging
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid5

from app.personal_telegram import mtproto_large
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import _utc
from app.personal_telegram.mtproto_contract import MediaExecute, MediaPrepare, MediaResult
from app.personal_telegram.mtproto_receipt import (
    DocumentCopy,
    fits,
    inspect_history,
    receipt_target,
)
from app.personal_telegram.mtproto_transfer import download_work_files, upload_parts
from app.personal_telegram.ru_history import (
    ResolvedHistory,
    exact_message,
    matches_message,
    target_from_peer_ref,
)
from app.personal_telegram.ru_text_bridge import WithTelegramText
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText, TextDraft, text_peer
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RxTokens,
    canonical,
)
from app.personal_telegram.rx_telegram import TelegramRx, Upload


class SelectedMedia(TelegramRx):
    def __init__(self, telegram: TelegramRuText, dialog: ResolvedHistory, tokens: RxTokens):
        super().__init__(telegram.client, telegram.owner_id, dialog.target.peer_id,
                         tokens.encode, tokens.decode)
        self.dialog = dialog
        self.peer = dialog.peer
        self.readback: dict[int, Any] = {}

    async def upload_handle(self, file: Upload) -> Any:
        return await upload_parts(self.client, file)

    async def get(self, message_id: int) -> Any:
        row = await exact_message(self.client, self.dialog, message_id)
        self.readback[message_id] = row
        return row


def reason(exc: BaseException) -> str:
    from telethon.errors import RPCError  # type: ignore[import-untyped]

    if isinstance(exc, (TimeoutError, asyncio.CancelledError)):
        return "deadline_or_cancelled"
    if isinstance(exc, OSError):
        return "connection_lost"
    if isinstance(exc, RPCError):
        return type(exc).__name__[:60]
    if isinstance(exc, CommandRuntimeError) and str(exc) in {
        "media_intro_unconfirmed", "media_sequence_changed", "ru_text_delivery_unknown",
        "media_part_rejected", "media_destination_changed", "media_readback_failed",
        "media_history_incomplete", "media_no_verified_match", "media_content_unverified",
        "media_ack_mismatch", "media_ambiguous", "media_receipt_invalid",
        "ru_text_approval_expired", "history_message_not_found", "rx_delivery_unknown",
        "telegram_connection_unavailable", "by_sender_busy", "media_history_invalid",
        "session_owner_unavailable", "by_sender_disconnect_unconfirmed",
        "saved_messages_read_unavailable", "session_disconnect_unconfirmed",
    }:
        return str(exc)
    return "internal_error"


async def reconcile(operation: UUID, journal: RuTextJournal, refs: RxTokens,
                    connect: WithTelegramText) -> dict[str, Any]:
    row = await journal.lookup(operation)
    if row is None or row.state not in {"unknown", "succeeded"}:
        return await journal.result(operation)
    data = journal.meta(row)
    if data["receipt"].get("retry_at") and _utc(row.available_at) > utc_now():
        return await journal.result(operation)
    try:
        target = receipt_target(row, data, refs)
        rows = await connect(lambda tg: inspect_history(tg, target, row, data))
    except Exception as exc:
        from telethon.errors import FloodPremiumWaitError, FloodWaitError

        receipt = await journal.result(operation)
        if receipt["state"] in {"unknown", "succeeded"}:
            receipt["reconciliation"] = {"status": "unconfirmed", "reason": reason(exc)}
            if isinstance(exc, (FloodWaitError, FloodPremiumWaitError)):
                receipt["retry_after"] = exc.seconds
        return receipt
    if isinstance(rows, DocumentCopy):
        return await journal.close_replaced_document(row, rows.message_id, rows.date)
    if row.state == "succeeded":
        receipt = await journal.result(operation)
        receipt["reconciliation"] = {
            "status": "verified", "sha256_verified": bool(receipt["files"]),
        }
        return receipt
    return await journal.settle(
        operation, state="succeeded", telegram_id=rows[-1].id, sent_at=rows[-1].date,
        media_ids=[item.id for item in rows],
    )


def purpose(query: MediaPrepare) -> str:
    # Old album approvals covered captions only. An old worker must also reject the new intent.
    return ("mtproto-sequence-v1" if query.payload.kind == "album" and query.payload.text
            else "mtproto-media-v1")


async def work_failure(
    query: MediaExecute, operation: UUID, journal: RuTextJournal, code: str,
) -> dict[str, Any]:
    # No claim or dispatch in this invocation. A prior invocation might have sent.
    # Only the sealed operation can distinguish these cases.
    row = await journal.lookup(operation)
    if row is None or journal.tokens.decode(query.approval) != {
        "purpose": purpose(query), "operation": operation.hex, "digest": row.fingerprint,
    }:
        raise CommandRuntimeError("media_approval_changed")
    receipt = await journal.result(operation)
    if (receipt.get("action") != "media" or receipt["target_ref"] != query.peer_ref
            or receipt["payload"] != query.payload.model_dump(mode="json", exclude_defaults=True)
            or len(receipt["files"]) != len(query.files)):
        raise CommandRuntimeError("media_approval_changed")
    if receipt["state"] != "prepared" and not receipt["retryable"]:
        return receipt
    # Keep the draft and expiry intact. A fresh Work URL must pass the same
    # exact host allowlist, and the complete manifest is rehashed before claim.
    refresh = code in {"rx_untrusted_work_file", "rx_work_file_unavailable",
                       "media_work_download_timeout"}
    receipt.update(error=code, diagnostic={"stage": "work_download", "reason": code},
                   retryable=refresh, sent=bool(receipt.get("intro_message_id")),
                   expires_at=_utc(row.expires_at).isoformat())
    if refresh:
        receipt["next"] = (
            "Reattach the identical originals via Work once with the same account, "
            "request_key, payload and approval. Never supply or rewrite a URL."
        )
    return receipt


async def send_media(
    query: MediaPrepare | MediaResult, journal: RuTextJournal, refs: RxTokens,
    connect: WithTelegramText, hosts: tuple[str, ...], rx_id: int | None,
) -> dict[str, Any]:
    from telethon.errors import FloodPremiumWaitError, FloodWaitError

    if isinstance(query, MediaResult):
        operation = UUID(hex=query.operation_id.removeprefix("ru_text_"))
        receipt = await journal.result(operation, inspect_peer=query.reconcile)
        if receipt.get("action") == "bot_button":
            return receipt
        if query.reconcile and receipt["state"] in {"unknown", "succeeded"}:
            return await mtproto_large.verify(
                (journal.store.scope.binding_id, journal.namespace, operation), receipt,
                lambda: reconcile(operation, journal, refs, connect),
            )
        return receipt

    if query.payload.kind == "button":
        from app.personal_telegram.mtproto_button import button
        return await button(query, journal, refs, connect, rx_id)
    target = target_from_peer_ref(query.peer_ref, refs)
    operation = uuid5(journal.store.scope.binding_id,
                      f"media:{journal.namespace}:{query.request_key}")
    try:
        files = await download_work_files(query, hosts)
    except CommandRuntimeError as exc:
        if not isinstance(query, MediaExecute) or str(exc) not in {
            "rx_work_file_unavailable", "rx_untrusted_work_file", "rx_work_file_size_limit",
            "rx_work_file_name_invalid", "rx_work_file_empty", "rx_work_file_host_unconfigured",
            "media_work_download_timeout",
        }:
            raise
        return await work_failure(query, operation, journal, str(exc))
    manifest = [file.public() for file in files]
    payload = query.payload.model_dump(mode="json", exclude_defaults=True)
    digest = sha256(canonical([target.peer_id, target.entry.kind, manifest, payload])).hexdigest()
    sequence = purpose(query) == "mtproto-sequence-v1"
    if sequence and target.entry.kind == "channel":
        raise CommandRuntimeError("media_sequence_unsupported")
    ticket = {"purpose": purpose(query), "operation": operation.hex, "digest": digest}
    if not isinstance(query, MediaExecute):
        async def preview(tg: TelegramRuText) -> tuple[str | None, bool]:
            dialog, _ = await tg.check_destination(target)
            if query.payload.reply_to:
                await exact_message(tg.client, dialog, query.payload.reply_to)
            return dialog.display_name, target.peer_id == tg.by_id

        name, owner_pair = await connect(preview)
        row = await journal.prepare_draft(operation, digest, text_peer(target).key, {
            "target": target.dump(),
            "receipt": {
                "account": journal.account, "target_ref": query.peer_ref,
                "peer_kind": target.entry.kind, "display_name": name, "label": target.entry.label,
                "action": "media", "files": manifest, "payload": payload,
                "verified_owner_pair": owner_pair,
                **({"sequence": ["text", "album"]} if sequence else {}),
                "telegram_message_ids": [],
            },
        })
        if sequence != bool(journal.meta(row)["receipt"].get("sequence")):
            raise CommandRuntimeError("request_key_payload_conflict")
        if row.fingerprint != digest:
            raise CommandRuntimeError("request_key_payload_conflict")
        receipt = await journal.result(operation)
        if receipt["state"] == "prepared":
            receipt.update(approval=journal.tokens.encode(ticket),
                           expires_at=_utc(row.expires_at).isoformat())
        return receipt

    if journal.tokens.decode(query.approval) != ticket:
        raise CommandRuntimeError("media_approval_changed")
    row, existing = await journal.claim(operation, digest, f"user:{rx_id}" if rx_id else None)
    if existing is not None:
        return existing
    if mtproto_large.large(journal.meta(row)["receipt"]):
        mtproto_large.publish(journal.public(row))
    armed = False
    count = len(query.payload.items) if query.payload.kind == "album" else 1
    random_ids = journal.random_ids(operation, count + int(sequence))
    intro_nonce = random_ids.pop() if sequence else None

    stage = "connect"
    failure: str | None = None

    async def dispatch(tg: TelegramRuText) -> tuple[list[int], datetime]:
        nonlocal stage, armed, failure
        stage = "destination"
        try:
            dialog, _ = await tg.check_destination(target)
            receipt = journal.meta(row)["receipt"]
            if dialog.display_name != receipt["display_name"]:
                raise CommandRuntimeError("media_destination_changed")
            media = SelectedMedia(tg, dialog, refs)
            floor = 0
            start = utc_now()

            async def before_send() -> None:
                nonlocal armed, stage, floor, start
                stage = "history_boundary"
                latest = await tg.client.get_messages(dialog.peer, limit=1)
                if latest:
                    floor = latest[0].id
                    if not matches_message(dialog, latest[0], floor):
                        raise CommandRuntimeError("media_history_invalid")
                if mtproto_large.extended() or sequence:
                    current, _ = await tg.check_destination(target)
                    if current.display_name != receipt["display_name"]:
                        raise CommandRuntimeError("media_destination_changed")
                    if tg.before_publish is not None:
                        await tg.before_publish()
                if intro_nonce is not None:
                    draft = TextDraft(target, query.payload.text, None, None)
                    intro = receipt.get("intro_message_id")
                    if intro is None:
                        stage = "text_arm"
                        await journal.arm(operation, intro_nonce, media_floor=floor, intro=True)
                        armed = True
                        stage = "text"
                        intro = await tg.send(dialog, draft, None, intro_nonce)
                        if not intro or intro <= floor:
                            raise CommandRuntimeError("media_intro_unconfirmed")
                        await tg.verify(dialog, draft, None, intro)
                        await journal.confirm_intro(operation, intro)
                        armed = False
                        await asyncio.sleep(1)
                    stage = "text_recheck"
                    current, _ = await tg.check_destination(target)
                    if current.display_name != receipt["display_name"]:
                        raise CommandRuntimeError("media_destination_changed")
                    await tg.verify(current, draft, None, intro)
                    floor = max(floor, intro)
                    if tg.before_publish is not None:
                        await tg.before_publish()
                stage = "journal_arm"
                start = utc_now()
                await journal.arm(operation, random_ids[0], media_floor=floor)
                armed = True
                stage = "send"

            async def acknowledge(ids: list[int]) -> None:
                nonlocal stage
                stage = "checkpoint"
                await journal.checkpoint_media(operation, ids)
                stage = "readback"

            stage = "upload"
            ids, _ = await media.send(
                query.payload, files, random_ids, None, acknowledge, before_send,
            )
            rows = [media.readback[i] for i in ids]
            if not fits(dialog, rows, receipt, floor, start - timedelta(seconds=3),
                        utc_now() + timedelta(seconds=3), acknowledged=True):
                raise CommandRuntimeError("media_readback_failed")
            stage = "disconnect"
            return ids, rows[-1].date
        except (Exception, asyncio.CancelledError) as error:
            failure = reason(error.__cause__ or error)
            raise

    try:
        ids, stamp = await connect(dispatch)
        stage = "journal_commit"
        return await journal.settle(operation, state="succeeded", telegram_id=ids[-1],
                                    sent_at=stamp, media_ids=ids)
    except Exception as exc:
        wait = isinstance(exc, (FloodWaitError, FloodPremiumWaitError))
        cause = failure or reason(exc)
        safe = not armed and (wait or cause in {
            "deadline_or_cancelled", "connection_lost", "by_sender_busy",
            "session_owner_unavailable", "telegram_connection_unavailable",
        })
        logging.getLogger(__name__).warning(
            "media op=ru_text_%s account=%s stage=%s cause=%s armed=%s",
            operation.hex, journal.account, stage, cause, armed,
        )
        return await journal.settle(
            operation, state="unknown" if armed else "rejected",
            code="media_delivery_unknown" if armed else "media_not_dispatched",
            wait_code=RU_TEXT_FLOOD_WAIT if wait else None,
            wait_seconds=getattr(exc, "seconds", None) if wait else None,
            diagnostic={"stage": stage, "reason": cause}, safe_retry=safe,
        )
