"""Native Telegram forwarding with exact source and destination readback."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.ru_history import (
    HistoryTarget,
    ResolvedHistory,
    _resolve,
    matches_message,
)
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import canonical


def _text_digest(row: Any) -> str:
    return hashlib.sha256(row.message.encode()).hexdigest()


def _snapshot(row: Any) -> str:
    return hashlib.sha256(canonical([
        _text_digest(row), str(row.date), str(row.edit_date), str(row.from_id),
        str(row.fwd_from), str(row.post_author), [str(entity) for entity in row.entities or []],
    ])).hexdigest()


class TelegramRuForward:
    def __init__(self, telegram: TelegramRuText) -> None:
        self.telegram = telegram
        self.client = telegram.client

    async def exact_rows(self, dialog: ResolvedHistory, ids: list[int]) -> dict[int, Any]:
        received = await self.client.get_messages(dialog.peer, ids=ids)
        rows = {}
        duplicates = set()
        for row in received:
            identifier = getattr(row, "id", None)
            if identifier in ids and matches_message(dialog, row, identifier):
                if identifier in rows:
                    duplicates.add(identifier)
                rows[identifier] = row
        return {identifier: row for identifier, row in rows.items() if identifier not in duplicates}

    async def source(
        self, target: HistoryTarget, ids: list[int],
    ) -> tuple[ResolvedHistory, list[dict[str, Any]]]:
        from telethon import utils  # type: ignore[import-untyped]
        from telethon.tl import types  # type: ignore[import-untyped]

        dialog = await _resolve(
            self.client, target, self.telegram.owner_id, self.telegram.by_id, None,
        )
        if dialog.restricted:
            raise CommandRuntimeError("ru_forward_protected")
        if target.entry.kind in {"group", "supergroup", "channel"} and not dialog.rpc_count:
            entity = await self.client.get_entity(dialog.peer)
            if (
                not isinstance(entity, (types.Chat, types.Channel))
                or utils.get_peer_id(entity) != target.peer_id
                or getattr(entity, "migrated_to", None) is not None
                or getattr(entity, "left", False) or getattr(entity, "deactivated", False)
            ):
                raise CommandRuntimeError("ru_forward_source_unavailable")
            if entity.noforwards:
                raise CommandRuntimeError("ru_forward_protected")

        rows = await self.exact_rows(dialog, ids)
        if len(rows) != len(ids):
            raise CommandRuntimeError("history_message_not_found")
        snapshots = []
        for identifier in ids:
            row = rows[identifier]
            if getattr(row, "noforwards", False) or getattr(row, "ttl_period", None):
                raise CommandRuntimeError("ru_forward_protected")
            if (
                not isinstance(row, types.Message) or not row.message.strip()
                or not isinstance(row.media, (type(None), types.MessageMediaEmpty,
                                              types.MessageMediaWebPage))
            ):
                raise CommandRuntimeError("ru_forward_text_required")
            snapshots.append({"snapshot": _snapshot(row), "text_digest": _text_digest(row)})
        return dialog, snapshots

    async def forward(
        self, source: ResolvedHistory, destination: ResolvedHistory, ids: list[int],
        random_ids: list[int],
    ) -> dict[int, int]:
        from telethon.tl import functions, types

        response = await self.client(functions.messages.ForwardMessagesRequest(
            from_peer=source.peer, id=ids, to_peer=destination.peer, random_id=random_ids,
        ))
        mappings: dict[int, set[int]] = {}
        for update in getattr(response, "updates", ()):
            if (
                isinstance(update, types.UpdateMessageID)
                and update.random_id in random_ids and 0 < update.id < 2**31 - 1
            ):
                mappings.setdefault(update.random_id, set()).add(update.id)
        assigned = [value for values in mappings.values() for value in values]
        return {
            key: identifier
            for key, values in mappings.items() if len(values) == 1
            for identifier in values if assigned.count(identifier) == 1
        }

    async def verify(
        self, dialog: ResolvedHistory, candidates: list[tuple[int, str]],
    ) -> dict[int, datetime]:
        from telethon.tl import types

        if not candidates:
            return {}
        rows = await self.exact_rows(dialog, [identifier for identifier, _ in candidates])
        confirmed = {}
        for identifier, digest in candidates:
            row = rows.get(identifier)
            if (
                isinstance(row, types.Message)
                and (row.out or dialog.target.entry.kind == "saved")
                and isinstance(row.fwd_from, types.MessageFwdHeader)
                and _text_digest(row) == digest
                and isinstance(row.date, datetime) and row.date.utcoffset() is not None
            ):
                confirmed[identifier] = row.date.astimezone(UTC)
        return confirmed

    async def reconcile(
        self, target: HistoryTarget, candidates: list[tuple[int, str]],
    ) -> dict[int, datetime]:
        dialog = await _resolve(
            self.client, target, self.telegram.owner_id, self.telegram.by_id, None,
        )
        return await self.verify(dialog, candidates)
