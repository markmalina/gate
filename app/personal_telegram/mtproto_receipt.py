"""Read-only evidence for a sealed media intent. Never retry a Telegram send here."""

from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.command_store import RuntimeOperationRow, _utc
from app.personal_telegram.ru_document_telegram import document_matches
from app.personal_telegram.ru_history import (
    HistoryTarget,
    ResolvedHistory,
    exact_message,
    matches_message,
    message_protection_reason,
    resolve_history_target,
)
from app.personal_telegram.ru_text_telegram import TelegramRuText, TextDraft, text_peer
from app.personal_telegram.rx_operations import RxTokens, canonical

LIMIT = 100


def receipt_target(row: RuntimeOperationRow, data: dict[str, Any], refs: RxTokens) -> HistoryTarget:
    receipt = data["receipt"]
    if "target" in data:
        target = HistoryTarget.load(data["target"])
    else:
        # Old approvals only stored a short-lived dialog card in the sealed journal.
        old = refs.journal_dialog(receipt["target_ref"])
        target = HistoryTarget.load([old["peer"], old["entry"], old.get("access_hash")])
    fingerprint = sha256(canonical([
        target.peer_id, target.entry.kind, receipt["files"], receipt["payload"],
    ])).hexdigest()
    if (fingerprint != row.fingerprint or text_peer(target).key != row.peer_key
            or receipt["action"] != "media" or row.attempt_id != row.id):
        raise CommandRuntimeError("media_receipt_invalid")
    return target


def outgoing(dialog: ResolvedHistory, row: Any) -> bool:
    from telethon.tl import types  # type: ignore[import-untyped]

    if not isinstance(row, types.Message) or not matches_message(dialog, row, row.id):
        return False
    sender = row.from_id
    if row.fwd_from or row.via_bot_id:
        return False
    if dialog.target.entry.kind == "channel":
        return bool(row.out and row.post)
    if sender is not None and not (
        isinstance(sender, types.PeerUser) and sender.user_id == dialog.owner_id
    ):
        return False
    if dialog.target.entry.kind == "saved":
        saved = getattr(row, "saved_peer_id", None)
        if saved is not None:
            return isinstance(saved, types.PeerUser) and saved.user_id == dialog.owner_id
    return bool(row.out)


def fits(dialog: ResolvedHistory, rows: list[Any], receipt: dict[str, Any],
         floor: int, start: datetime, end: datetime, *, acknowledged: bool) -> bool:
    payload = receipt["payload"]
    files = receipt["files"]
    album = payload["kind"] == "album"
    items = payload["items"] if album else [payload]
    if len(rows) != len(items) or not rows:
        return False
    ids = [row.id for row in rows]
    if ids != sorted(set(ids)) or ids[0] <= floor:
        return False
    if album and (not rows[0].grouped_id or len({row.grouped_id for row in rows}) != 1):
        return False
    for i, (row, item) in enumerate(zip(rows, items, strict=True)):
        if (not outgoing(dialog, row) or not isinstance(row.date, datetime)
                or row.date.utcoffset() is None or not start <= row.date <= end
                or bool(row.grouped_id) != album
                or getattr(row.reply_to, "reply_to_msg_id", None) != payload.get("reply_to")):
            return False
        if not files:
            return acknowledged
        if (row.message or "") != item.get("caption" if album else "text", ""):
            return False
        if item["kind"] in {"photo", "live_photo"}:
            if not acknowledged or not getattr(row.media, "photo", None):
                return False
        elif item["kind"] == "document" or not acknowledged:
            if not document_matches(getattr(row.media, "document", None), files[i]):
                return False
        elif not getattr(row.media, "document", None):
            return False
    return True


async def same_bytes(client: Any, dialog: ResolvedHistory, rows: list[Any],
                     files: list[dict[str, Any]]) -> bool:
    if dialog.target.entry.kind == "channel" or len(rows) != len(files):
        return False
    dialog = await resolve_history_target(
        client, dialog.target, dialog.owner_id, dialog.by_id, dialog.bot_id,
        group_peer_id=None, owner_view=True,
    )
    for row, expected in zip(rows, files, strict=True):
        if (message_protection_reason(dialog, row)
                or not getattr(row.media, "document", None)):
            return False
        digest = sha256()
        size = 0
        stream = client.iter_download(row.media.document, request_size=512 * 1024)
        try:
            async for chunk in stream:
                size += len(chunk)
                if size > expected["size"]:
                    return False
                digest.update(chunk)
        finally:
            await stream.close()
        if size != expected["size"] or digest.hexdigest() != expected["sha256"]:
            return False
    return True


async def inspect_history(tg: TelegramRuText, target: HistoryTarget,
                          row: RuntimeOperationRow, data: dict[str, Any]) -> list[Any]:
    dialog = await tg.resolve_readback(target)
    receipt = data["receipt"]
    payload = receipt["payload"]
    if receipt.get("sequence"):
        intro = receipt.get("intro_message_id")
        if not intro or data.get("after_id", 0) < intro:
            raise CommandRuntimeError("media_intro_unconfirmed")
        await tg.verify(dialog, TextDraft(target, payload["text"], None, None), None, intro)
    count = len(payload["items"]) if payload["kind"] == "album" else 1
    ack = receipt.get("telegram_acknowledged_ids", [])
    floor = data.get("after_id", 0)
    armed = datetime.fromisoformat(data["armed_at"]) if "armed_at" in data else None
    start = (armed or _utc(row.created_at)) - timedelta(seconds=3)
    end = (armed or _utc(row.expires_at)) + timedelta(seconds=50)
    if len(ack) == count:
        exact = [await exact_message(tg.client, dialog, i) for i in ack]
        if fits(dialog, exact, receipt, floor, start, end, acknowledged=True):
            if row.state == "succeeded" and receipt["files"] and not await same_bytes(
                tg.client, dialog, exact, receipt["files"],
            ):
                raise CommandRuntimeError("media_content_unverified")
            return exact
        raise CommandRuntimeError("media_ack_mismatch")
    history = await tg.client.get_messages(
        dialog.peer, min_id=floor, offset_date=end + timedelta(seconds=1), limit=LIMIT + 1,
    )
    if len(history) > LIMIT and history[-1].date >= start:
        raise CommandRuntimeError("media_history_incomplete")
    groups: dict[tuple[bool, int], list[Any]] = defaultdict(list)
    for message in history:
        group = getattr(message, "grouped_id", None)
        groups[bool(group), group or message.id].append(message)
    candidates = []
    for group_rows in groups.values():
        group_rows.sort(key=lambda item: item.id)
        if (set(ack).issubset({item.id for item in group_rows})
                and fits(dialog, group_rows, receipt, floor, start, end, acknowledged=False)):
            candidates.append(group_rows)
    if not candidates:
        raise CommandRuntimeError("media_no_verified_match")
    if len(candidates) != 1:
        raise CommandRuntimeError("media_ambiguous")
    if not await same_bytes(tg.client, dialog, candidates[0], receipt["files"]):
        raise CommandRuntimeError("media_content_unverified")
    return candidates[0]
