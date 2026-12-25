"""An owner-selected bot button, using the existing per-account media fence."""

import asyncio
from hashlib import sha256
from typing import Any
from uuid import uuid5

from app.personal_telegram.bot_content import ordinary_callback, visible_text
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import _utc
from app.personal_telegram.mtproto_contract import MediaExecute, MediaPrepare
from app.personal_telegram.ru_history import (
    HistoryTarget,
    _resolve_owner_history,
    exact_message,
    matches_message,
    message_protection_reason,
    target_from_peer_ref,
)
from app.personal_telegram.ru_text_bridge import WithTelegramText
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText, TextDraft, text_peer
from app.personal_telegram.rx_operations import RU_TEXT_FLOOD_WAIT, RxTokens, canonical

_WINDOW = 20


def _version(row: Any) -> str:
    # Only the sealed journal sees the digest. Never return button data or a URL.
    return sha256(canonical([
        row.id, row.message, str(row.edit_date), str(row.date),
        bytes(row.reply_markup).hex() if row.reply_markup else None,
    ])).hexdigest()


def _incoming(dialog: Any, row: Any) -> bool:
    from telethon.tl import types  # type: ignore[import-untyped]

    return bool(
        isinstance(row, types.Message) and matches_message(dialog, row, row.id)
        and not row.out and row.sender_id == dialog.target.peer_id
        and not row.fwd_from and not row.via_bot_id and not message_protection_reason(dialog, row)
    )


async def _select(
    tg: TelegramRuText, target: HistoryTarget, query: MediaPrepare,
) -> tuple[Any, Any, dict[str, Any], int]:
    from telethon.tl import types

    dialog, _ = await tg.check_destination(target)
    dialog = await _resolve_owner_history(tg.client, dialog)
    p = query.payload
    assert p.button_message_id is not None
    row = await exact_message(tg.client, dialog, p.button_message_id)
    if not _incoming(dialog, row):
        raise CommandRuntimeError("bot_button_source_denied")
    try:
        btn = row.reply_markup.rows[p.button_row].buttons[p.button_column]
    except (AttributeError, IndexError):
        raise CommandRuntimeError("bot_button_missing") from None
    if (type(btn) is types.KeyboardButtonCallback
            and isinstance(row.reply_markup, types.ReplyInlineMarkup)
            and ordinary_callback(btn)):
        kind = "callback"
    elif type(btn) is types.KeyboardButton and isinstance(
        row.reply_markup, types.ReplyKeyboardMarkup
    ):
        kind = "send_label"
    else:
        raise CommandRuntimeError("bot_button_separate_action_required")
    if btn.text != p.text or visible_text(btn.text) != btn.text:
        raise CommandRuntimeError("bot_button_label_changed")
    recent = await tg.client.get_messages(dialog.peer, limit=_WINDOW)
    if (not recent or not all(matches_message(dialog, r, r.id) for r in recent)
            or not any(r.id == row.id and _incoming(dialog, r)
                       and _version(r) == _version(row) for r in recent)
            or any(r.id > row.id and (getattr(r, "reply_markup", None)
                                       or r.out) for r in recent)):
        raise CommandRuntimeError("bot_button_menu_changed")
    return dialog, btn, {
        "keyboard": _version(row), "bot": dialog.bot_username, "name": dialog.display_name,
        "effect": kind,
    }, max(r.id for r in recent)


async def _observe(tg: TelegramRuText, dialog: Any, source: int, version: str,
                   floor: int, sent: int | None) -> dict[str, Any]:
    """Report observable events separately. A callback ACK is not a changed menu."""
    try:
        dialog = await _resolve_owner_history(tg.client, dialog)
        row = await exact_message(tg.client, dialog, source)
        if not _incoming(dialog, row):
            return {"status": "unavailable"}
        rows = await tg.client.get_messages(dialog.peer, limit=_WINDOW + 1, min_id=floor)
        if len(rows) > _WINDOW or any(
            r.id <= floor or not matches_message(dialog, r, r.id)
            or (r.out and r.id != sent) for r in rows
        ):
            return {"status": "ambiguous"}
        fresh = [r for r in rows if _incoming(dialog, r) and r.id > (sent or floor)]
        changed = _version(row) != version
        return {
            "status": "observed" if changed or fresh else "not_observed",
            "source_changed": changed, "incoming_ids": sorted(r.id for r in fresh),
            "menu_ids": sorted(r.id for r in fresh if getattr(r, "reply_markup", None)),
            "reply_ids": sorted(r.id for r in fresh
                                if sent and getattr(r, "reply_to_msg_id", None) == sent),
        }
    except Exception as exc:
        wait = getattr(exc, "seconds", None)
        return {"status": "unavailable", **({"retry_after": wait} if type(wait) is int else {})}


async def button(
    query: MediaPrepare, journal: RuTextJournal, refs: RxTokens,
    connect: WithTelegramText, rx_id: int | None,
) -> dict[str, Any]:
    from telethon.errors import (  # type: ignore[import-untyped]
        FloodPremiumWaitError,
        FloodWaitError,
    )
    from telethon.tl import functions, types

    target = target_from_peer_ref(query.peer_ref, refs)
    if target.entry.kind != "bot":
        raise CommandRuntimeError("bot_button_private_bot_required")
    op = uuid5(journal.store.scope.binding_id, f"media:{journal.namespace}:{query.request_key}")
    payload = query.payload.model_dump(mode="json", exclude_defaults=True)
    intent = [target.peer_id, target.entry.kind, payload]
    row = await journal.lookup(op)
    if row is None:
        if isinstance(query, MediaExecute):
            raise CommandRuntimeError("media_approval_changed")
        _, _, selected, _ = await connect(lambda tg: _select(tg, target, query))
        fingerprint = sha256(canonical([intent, selected])).hexdigest()
        row = await journal.prepare_draft(op, fingerprint, text_peer(target).key, {
            "target": target.dump(), "selection": selected,
            "receipt": {
                "action": "bot_button", "account": journal.account, "target_ref": query.peer_ref,
                "peer_kind": "bot", "display_name": selected["name"], "bot": selected["bot"],
                "effect": selected["effect"], "payload": payload, "telegram_message_ids": [],
                "source_message_id": query.payload.button_message_id,
                "row": query.payload.button_row, "column": query.payload.button_column,
                "label": query.payload.text, "retryable": False,
            },
        })
    data = journal.meta(row)
    expected = data.get("selection")
    if (not expected or row.fingerprint != sha256(canonical([intent, expected])).hexdigest()
            or data["receipt"]["target_ref"] != query.peer_ref):
        raise CommandRuntimeError("request_key_payload_conflict")
    ticket = {"purpose": "mtproto-button-v1", "operation": op.hex, "digest": row.fingerprint}
    if not isinstance(query, MediaExecute):
        receipt = await journal.result(op)
        if receipt["state"] == "prepared":
            receipt.update(approval=journal.tokens.encode(ticket),
                           expires_at=_utc(row.expires_at).isoformat())
        return receipt
    if journal.tokens.decode(query.approval) != ticket:
        raise CommandRuntimeError("media_approval_changed")
    _, existing = await journal.claim(op, row.fingerprint, f"user:{rx_id}" if rx_id else None)
    if existing is not None:
        return existing

    armed = False
    nonce = journal.random_ids(op, 1)[0]
    source = query.payload.button_message_id
    assert source is not None

    async def dispatch(tg: TelegramRuText) -> dict[str, Any]:
        nonlocal armed
        dialog, btn, selected, floor = await _select(tg, target, query)
        if selected != expected:
            raise CommandRuntimeError("bot_button_menu_changed")
        if tg.before_publish is not None:
            await tg.before_publish()
        await journal.arm(op, nonce, media_floor=floor)
        armed = True
        sent = None
        stamp = None
        effect: dict[str, Any] = {}
        if selected["effect"] == "callback":
            answer = await tg.client(functions.messages.GetBotCallbackAnswerRequest(
                peer=dialog.peer, msg_id=source, data=btn.data,
            ))
            if not isinstance(answer, types.messages.BotCallbackAnswer):
                raise CommandRuntimeError("bot_button_ack_unknown")
            effect.update(callback_acknowledged=True, notice_present=bool(answer.message),
                          url_withheld=bool(answer.url))
        else:
            draft = TextDraft(target, btn.text, None, None)
            sent = await tg.send(dialog, draft, None, nonce)
            if not sent or sent <= floor:
                raise CommandRuntimeError("bot_button_ack_unknown")
            await journal.checkpoint(op, sent)
            stamp = await tg.verify(dialog, draft, None, sent)
        await asyncio.sleep(.5)
        effect["observation"] = await _observe(
            tg, dialog, source, selected["keyboard"], floor, sent,
        )
        effect["checked_at"] = utc_now().isoformat()
        return await journal.settle(op, state="succeeded", telegram_id=sent, sent_at=stamp,
                                    button_outcome=effect)

    try:
        return await connect(dispatch)
    except Exception as exc:
        wait = isinstance(exc, (FloodWaitError, FloodPremiumWaitError))
        code = str(exc) if isinstance(exc, CommandRuntimeError) else ""
        return await journal.settle(
            op, state="unknown" if armed else "rejected",
            code=("bot_button_effect_unknown" if armed else code if code.startswith("bot_button_")
                  else "bot_button_not_dispatched"),
            wait_code=RU_TEXT_FLOOD_WAIT if wait else None,
            wait_seconds=getattr(exc, "seconds", None) if wait else None,
        )
