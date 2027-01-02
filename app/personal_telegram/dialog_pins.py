"""Cross-check terminal, unlabelled pins without projecting extra Telegram data."""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


def _pin_map(rows: list[Any], folder: int) -> dict[int, int] | None:
    from telethon import utils  # type: ignore[import-untyped]
    from telethon.tl import types  # type: ignore[import-untyped]

    pins: dict[int, int] = {}
    for row in rows:
        # A main-folder shortcut to the archive isn't a conversation.
        if folder == 0 and isinstance(row, types.DialogFolder) and row.folder.id == 1:
            continue
        if not isinstance(row, types.Dialog) or not row.pinned:
            return None
        if row.folder_id is not None and (
            type(row.folder_id) is not int or row.folder_id != folder
        ):
            return None
        peer = utils.get_peer_id(row.peer)
        if peer in pins:
            return None
        pins[peer] = row.top_message
    return pins


async def _check_pins(client: Any, state: dict[str, Any]) -> None:
    """One read per continuation. All unproved exits remain terminal partial."""
    from telethon.tl import functions, types

    # Distinct keys ensure a previous worker never processes an archive-only
    # continuation as a combined one, or returns its unverified cards.
    separate = "archive_check" in state
    key = "archive_check" if separate else "pin_check"
    phase = state.pop(key)
    if phase == "ordinary":
        result = await client(functions.messages.GetDialogsRequest(
            offset_date=None, offset_id=0, offset_peer=types.InputPeerEmpty(),
            limit=1, hash=0, exclude_pinned=True, folder_id=1,
        ))
        if not isinstance(result, types.messages.Dialogs) or result.dialogs != []:
            log.warning("dialog_catalog_pins ordinary_unconfirmed")
            return
        if separate and state.pop("in_archive"):
            # Only original cards, subject to the original filters and paging.
            state["pending"] = state.pop("held_archive")
            state.pop("archive_pins")
            state["coverage"] = "more"
        else:
            state["coverage"] = "complete"
        return

    folder = 0 if phase == "main" else 1
    response = await client(functions.messages.GetPinnedDialogsRequest(folder_id=folder))
    if not isinstance(response, types.messages.PeerDialogs):
        log.warning("dialog_catalog_pins invalid_response")
        return
    pins = _pin_map(response.dialogs, folder)
    if pins is None:
        log.warning("dialog_catalog_pins conflict folder=%d", folder)
        return
    expected: dict[int, int] = dict(state["archive_pins" if separate else "main_pins"])
    if phase == "main":
        if separate:
            # There can be additional pins in main which the archive never echoed.
            if expected.items() <= pins.items():
                state["in_archive"] = False
            elif expected.keys().isdisjoint(pins):
                state["in_archive"] = True
            else:
                log.warning("dialog_catalog_pins ambiguous_main")
                return
        elif not pins or pins != expected:
            log.warning("dialog_catalog_pins main_changed")
            return
        state[key] = "archive"
    elif phase == "archive":
        required = expected if separate and state["in_archive"] else {}
        if pins == required:
            state[key] = "ordinary"
        else:
            log.warning("dialog_catalog_pins archive_changed")
