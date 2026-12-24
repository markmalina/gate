"""C24. One optional command + one fresh matching URL, under the same journal claim."""

import asyncio
from dataclasses import astuple
from datetime import datetime
from hashlib import sha256
from typing import Any

from app.personal_telegram.bot_link_browser import POLICIES, LoginPolicy, accepted_link
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.ru_history import (
    ResolvedHistory,
    _history_rows,
    _resolve_owner_history,
    exact_message,
    message_protection_reason,
)
from app.personal_telegram.rx_operations import canonical


def policy_id(policy: LoginPolicy) -> str:
    return sha256(canonical(astuple(policy))).hexdigest()


def match_policy(account: str, username: str, text: str) -> LoginPolicy | None:
    for policy in POLICIES:
        if (policy.account, policy.bot, policy.command) == (account, username.casefold(), text):
            return policy
    return None


async def check_context(
    client: Any, dialog: ResolvedHistory, policy: LoginPolicy, deadline: int,
) -> ResolvedHistory:
    if (dialog.target.entry.kind != "bot" or dialog.bot_username != policy.bot
            or utc_now().timestamp() >= deadline):
        raise CommandRuntimeError("bot_link_context_changed")
    current = await _resolve_owner_history(client, dialog)
    if current.restricted:
        raise CommandRuntimeError("bot_link_protected")
    return current


def _candidate(
    row: Any, dialog: ResolvedHistory, policy: LoginPolicy, sent_at: datetime, command_id: int,
) -> str | None:
    from telethon.tl import types  # type: ignore[import-untyped]

    if (not isinstance(row, types.Message) or row.out or row.id <= command_id
            or row.peer_id != types.PeerUser(dialog.target.peer_id)
            or row.from_id not in (None, row.peer_id) or row.fwd_from or row.via_bot_id
            or getattr(row, "saved_peer_id", None)
            or message_protection_reason(dialog, row)
            or not isinstance(row.date, datetime) or row.date < sent_at
            or not isinstance(row.reply_markup, types.ReplyInlineMarkup)):
        return None
    if row.reply_to and (getattr(row.reply_to, "reply_to_peer_id", None) is not None
                         or getattr(row.reply_to, "reply_to_msg_id", None) != command_id):
        return None
    buttons = [b for line in row.reply_markup.rows for b in line.buttons if b.text == policy.label]
    if len(buttons) != 1 or not isinstance(buttons[0], types.KeyboardButtonUrl):
        return None
    url = buttons[0].url
    return str(url) if accepted_link(policy, url) else None


async def fresh_link(
    client: Any, dialog: ResolvedHistory, policy: LoginPolicy, sent_at: datetime,
    command_id: int, deadline: int,
) -> str | None:
    """Bound polling by ID and time. Reject concurrent user messages and edits."""
    for pause in (0.25, 0.6, 1.0, 1.5, 2.0):
        await asyncio.sleep(pause)
        if utc_now().timestamp() >= deadline:
            return None
        rows, _ = await _history_rows(client, dialog.peer, offset=0, limit=3)
        if not rows or rows[0].id < command_id:
            continue
        if rows[0].id == command_id:
            continue
        if (len(rows) < 2 or rows[1].id != command_id or not rows[1].out
                or rows[1].message != policy.command or rows[1].edit_date is not None):
            return None
        response = rows[0]
        link = _candidate(response, dialog, policy, sent_at, command_id)
        if not link:
            return None
        current = await check_context(client, dialog, policy, deadline)
        confirmed = await exact_message(client, current, response.id)
        if (response.edit_date != confirmed.edit_date or response.message != confirmed.message
                or response.reply_markup != confirmed.reply_markup
                or _candidate(confirmed, current, policy, sent_at, command_id) != link):
            return None
        return link
    return None
