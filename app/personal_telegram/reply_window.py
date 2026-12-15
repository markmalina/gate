"""Bounded descending scans. A page of outgoing messages is not a negative answer."""

import hashlib
from collections.abc import Callable
from typing import Any

from app.personal_telegram.command_scope import CommandRuntimeError

_PAGE = 100


async def replies(
    dialog: Any, *, peer_id: int, after: int, limit: int, cursor: str | None,
    encode: Callable[[dict[str, Any]], str], decode: Callable[[str], dict[str, Any]],
    project: Callable[[Any], dict[str, Any]], search: str | None = None,
) -> dict[str, Any]:
    scope = {
        "purpose": "reply-window-v1", "owner": dialog.owner_id, "peer": peer_id,
        "after": after, "search": hashlib.sha256(search.encode()).hexdigest() if search else None,
    }

    async def head() -> int:
        top = await dialog.client.get_messages(dialog.peer, limit=1)
        if not top or top[0].id < after:
            raise CommandRuntimeError("reply_snapshot_unavailable")
        return int(top[0].id)

    await dialog.get(after)
    if cursor:
        saved = decode(cursor)
        snapshot, before = saved.get("snapshot"), saved.get("before")
        if (
            any(saved.get(key) != value for key, value in scope.items())
            or type(snapshot) is not int or type(before) is not int
            or not after < before <= snapshot < 2**31
        ):
            raise CommandRuntimeError("reply_cursor_invalid")
        found = saved.get("found") is True
    else:
        snapshot = await head()
        before, found = snapshot + 1, False

    rows = await dialog.client.get_messages(
        dialog.peer, limit=_PAGE + 1, offset_id=before, min_id=after, search=search,
    ) if before > after + 1 else []
    messages = []
    consumed = 0
    for row in rows[:_PAGE]:
        if not after < row.id < before:
            raise CommandRuntimeError("reply_provider_order_invalid")
        before = row.id
        consumed += 1
        if dialog.verify(row) and not row.out:
            messages.append(project(row))
            found = True
            if len(messages) == limit:
                break
    continuation = None
    if consumed < len(rows):
        continuation = encode({**scope, "snapshot": snapshot, "before": before, "found": found})
    elif not found and await head() != snapshot:
        # A concurrent arrival invalidates the negative answer. Freeze a fresh
        # window on the next call rather than mixing it into this snapshot.
        return {
            "state": "partial", "messages": [], "snapshot_id": snapshot,
            "next_cursor": None, "restart_after_id": after,
        }
    state = "ok" if found else "awaiting_reply"
    if continuation and not messages:
        state = "partial"
    return {
        "state": state,
        "messages": messages, "snapshot_id": snapshot, "next_cursor": continuation,
    }
