"""Read a bounded snapshot of one verified owner Telegram dialog."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from app.personal_telegram.by_contract import ByRead
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.rx_operations import RxTokens

if TYPE_CHECKING:
    from app.personal_telegram.by_telegram import OwnerTelegramDialog

_SCAN_LIMIT = 40


def _filters(query: ByRead) -> str:
    raw = json.dumps(query.history_filters(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _cursor_bounds(
    token: str, query: ByRead, tokens: RxTokens,
) -> tuple[int, int]:
    try:
        cursor = tokens.decode(token)
        snapshot, before = cursor.get("snapshot"), cursor.get("before")
        if (
            cursor.get("purpose") == "owner-dialog-history-v1"
            and cursor.get("peer_id") == query.peer_id
            and cursor.get("filters") in (_filters(query), query.history_filters())
            and type(snapshot) is int and type(before) is int
            and 0 < before <= snapshot < 2**31
        ):
            return snapshot, before
    except CommandRuntimeError:
        pass
    raise CommandRuntimeError("dialog_history_cursor_invalid_or_expired")


def _matches(message: Any, item: dict[str, Any], query: ByRead) -> bool:
    return (
        (query.search is None or not item["protected"])
        and (query.sender_id is None or item["sender_id"] == query.sender_id)
        and (query.kind is None or item["kind"] == query.kind)
        and (query.start_at is None or message.date >= query.start_at)
        and (query.end_at is None or message.date < query.end_at)
    )


async def read_owner_history(
    dialog: OwnerTelegramDialog, query: ByRead, tokens: RxTokens,
) -> dict[str, Any]:
    if query.sender_id not in (None, dialog.owner_id, dialog.incoming_sender_id):
        raise CommandRuntimeError("dialog_history_sender_mismatch")
    if query.cursor:
        snapshot, before = _cursor_bounds(query.cursor, query, tokens)
    else:
        top = await dialog.client.get_messages(dialog.peer, limit=1)
        snapshot = top[0].id if top else 0
        before = snapshot + 1

    rows = await dialog.client.get_messages(
        dialog.peer, limit=_SCAN_LIMIT + 1, offset_id=before, search=query.search,
    ) if snapshot else []
    messages: list[dict[str, Any]] = []
    next_before = before
    seen = 0
    for message in rows[:_SCAN_LIMIT]:
        seen += 1
        if not 0 < message.id < next_before:
            raise CommandRuntimeError("dialog_history_provider_order_invalid")
        next_before = message.id
        if dialog.verify(message):
            item = dialog.project(message)
            if _matches(message, item, query):
                messages.append(item)
        if len(messages) == query.limit:
            break

    next_cursor = None
    if len(rows) > seen and next_before > 1:
        next_cursor = tokens.encode({
            "purpose": "owner-dialog-history-v1", "peer_id": query.peer_id,
            "snapshot": snapshot, "before": next_before, "filters": _filters(query),
        })
    if next_cursor is not None and len(messages) < query.limit:
        state = "partial"
    else:
        state = "ok" if messages else "empty"
    return {
        "state": state, "peer_id": query.peer_id, "messages": messages,
        "snapshot_id": snapshot or None, "next_cursor": next_cursor,
    }
