"""Owner-selected media, sharing the text dispatch fence and Telegram upload implementation."""

from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid5

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.command_store import _utc
from app.personal_telegram.mtproto_contract import MediaExecute, MediaPrepare, MediaResult
from app.personal_telegram.ru_history import (
    ResolvedHistory,
    exact_message,
    target_from_peer_ref,
)
from app.personal_telegram.ru_text_bridge import WithTelegramText
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText, text_peer
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RxTokens,
    canonical,
    download_work_files,
)
from app.personal_telegram.rx_telegram import TelegramRx


class SelectedMedia(TelegramRx):
    def __init__(self, telegram: TelegramRuText, dialog: ResolvedHistory, tokens: RxTokens):
        super().__init__(telegram.client, telegram.owner_id, dialog.target.peer_id,
                         tokens.encode, tokens.decode)
        self.dialog = dialog
        self.peer = dialog.peer

    async def get(self, message_id: int) -> Any:
        return await exact_message(self.client, self.dialog, message_id)

    async def verify_sent(self, ids: list[int]) -> datetime:
        rows = [await self.get(identifier) for identifier in ids]
        if not rows or any(not row.out and self.dialog.target.entry.kind != "saved"
                           for row in rows):
            raise CommandRuntimeError("media_readback_failed")
        stamp = rows[-1].date
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            raise CommandRuntimeError("media_readback_failed")
        return stamp


async def send_media(
    query: MediaPrepare | MediaResult, journal: RuTextJournal, refs: RxTokens,
    connect: WithTelegramText, hosts: tuple[str, ...], rx_id: int | None,
) -> dict[str, Any]:
    from telethon.errors import FloodWaitError  # type: ignore[import-untyped]

    if isinstance(query, MediaResult):
        operation = UUID(hex=query.operation_id.removeprefix("ru_text_"))
        return await journal.result(operation)

    target = target_from_peer_ref(query.peer_ref, refs)
    operation = uuid5(journal.store.scope.binding_id,
                      f"media:{journal.namespace}:{query.request_key}")
    files = await download_work_files(query, hosts)
    manifest = [file.public() for file in files]
    payload = query.payload.model_dump(mode="json", exclude_defaults=True)
    digest = sha256(canonical([target.peer_id, target.entry.kind, manifest, payload])).hexdigest()
    ticket = {"purpose": "mtproto-media-v1", "operation": operation.hex, "digest": digest}
    if not isinstance(query, MediaExecute):
        async def preview(tg: TelegramRuText) -> str | None:
            dialog, _ = await tg.check_destination(target)
            if query.payload.reply_to:
                await exact_message(tg.client, dialog, query.payload.reply_to)
            return dialog.display_name

        name = await connect(preview)
        row = await journal.prepare_draft(operation, digest, text_peer(target).key, {
            "receipt": {
                "account": journal.account, "target_ref": query.peer_ref,
                "peer_kind": target.entry.kind, "display_name": name, "label": target.entry.label,
                "action": "media", "files": manifest, "payload": payload,
                "telegram_message_ids": [],
            },
        })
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
    armed = False
    count = len(query.payload.items) if query.payload.kind == "album" else 1
    random_ids = journal.random_ids(operation, count)

    async def dispatch(tg: TelegramRuText) -> tuple[list[int], datetime]:
        nonlocal armed
        dialog, _ = await tg.check_destination(target)
        if dialog.display_name != journal.meta(row)["receipt"]["display_name"]:
            raise CommandRuntimeError("media_destination_changed")
        media = SelectedMedia(tg, dialog, refs)
        await journal.arm(operation, random_ids[0])
        armed = True

        async def acknowledge(ids: list[int]) -> None:
            await journal.checkpoint_media(operation, ids)

        ids, _ = await media.send(query.payload, files, random_ids, None, acknowledge)
        return ids, await media.verify_sent(ids)

    try:
        ids, stamp = await connect(dispatch)
    except Exception as exc:
        wait = isinstance(exc, FloodWaitError)
        return await journal.settle(
            operation, state="unknown" if armed else "rejected",
            code="media_delivery_unknown" if armed else "media_not_dispatched",
            wait_code=RU_TEXT_FLOOD_WAIT if wait else None,
            wait_seconds=exc.seconds if isinstance(exc, FloodWaitError) else None,
        )
    return await journal.settle(operation, state="succeeded", telegram_id=ids[-1], sent_at=stamp)
