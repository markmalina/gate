"""Prepare and execute immutable owner text drafts without repeating a send."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID, uuid5

from app.personal_telegram.bot_link_browser import (
    LoginPolicy,
    browser_ready,
    preflight_login,
    verify_login,
)
from app.personal_telegram.bot_link_check import (
    check_context,
    fresh_link,
    match_policy,
    policy_id,
)
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import RuntimeOperationRow, _utc
from app.personal_telegram.ru_forward_telegram import TelegramRuForward
from app.personal_telegram.ru_history import (
    HistoryTarget,
    message_reference,
    target_from_message_ref,
    target_from_peer_ref,
)
from app.personal_telegram.ru_text_contract import (
    ForwardPrepare,
    TextExecute,
    TextPrepare,
    TextResult,
)
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText, TextDraft, text_peer
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxTokens,
    canonical,
)

_SEND_DENIALS = frozenset({
    "CHAT_WRITE_FORBIDDEN", "CHAT_SEND_PLAIN_FORBIDDEN", "USER_IS_BLOCKED", "YOU_BLOCKED_USER",
    "REPLY_MESSAGE_ID_INVALID", "USER_PRIVACY_RESTRICTED", "TOPIC_CLOSED", "TOPIC_DELETED",
    "ALLOW_PAYMENT_REQUIRED", "CHAT_ADMIN_REQUIRED", "PEER_ID_INVALID", "CHANNEL_PRIVATE",
    "USER_BANNED_IN_CHANNEL", "MESSAGE_TOO_LONG",
})
_DENIAL_TYPES = {"".join(piece.title() for piece in code.split("_")) + "Error"
                 for code in _SEND_DENIALS}


class WithTelegramText(Protocol):
    def __call__[T](self, action: Callable[[TelegramRuText], Awaitable[T]], /) -> Awaitable[T]: ...


class RuTextBridge:
    def __init__(
        self, journal: RuTextJournal, refs: RxTokens, with_telegram: WithTelegramText,
        *, rx_id: int | None, preview_destination: bool = False,
    ) -> None:
        self.journal = journal
        self.preview_destination = preview_destination
        self.refs = refs
        self.with_telegram = with_telegram
        self.rx_key = f"user:{rx_id}" if rx_id is not None else None

    async def call(
        self, query: TextPrepare | ForwardPrepare | TextExecute | TextResult,
    ) -> dict[str, Any]:
        if isinstance(query, TextResult):
            operation = UUID(hex=query.operation_id.removeprefix("ru_text_"))
            receipt = await self.journal.result(operation, inspect_peer=query.reconcile)
            if receipt.get("action") == "video":
                raise CommandRuntimeError("ru_text_operation_not_found")
            if query.reconcile and receipt["state"] == "unknown":
                return await self.reconcile(operation, receipt)
            return receipt
        if isinstance(query, TextExecute):
            return await self.execute(query.approval)
        if isinstance(query, ForwardPrepare):
            return await self.prepare_forward(query)
        return await self.prepare(query)

    def operation_id(self, request_key: str) -> UUID:
        return uuid5(
            self.journal.store.scope.binding_id,
            f"ru-text:{self.journal.namespace}:{request_key}",
        )

    def anchor_id(self, ref: str | None, target: HistoryTarget) -> int | None:
        if ref is None:
            return None
        anchor, message_id = target_from_message_ref(ref, self.refs)
        if (anchor.peer_id, anchor.entry.kind) != (target.peer_id, target.entry.kind):
            raise CommandRuntimeError("ru_text_reply_peer_mismatch")
        return message_id

    async def prepare(self, query: TextPrepare) -> dict[str, Any]:
        target = target_from_peer_ref(query.peer_ref, self.refs)
        text, entities = query.rendered
        draft = TextDraft(
            target, text, self.anchor_id(query.reply_to, target),
            self.anchor_id(query.topic_ref, target), entities, query.require_owner_pair,
        )
        operation = self.operation_id(query.request_key)
        peer_key = text_peer(target).key
        intent: list[Any] = [
            peer_key, target.entry.kind, draft.text, draft.reply_id, draft.topic_root,
        ]
        if query.text_format != "plain" or draft.require_owner_pair:
            intent.extend([query.text_format, entities, draft.require_owner_pair])
        fingerprint = hashlib.sha256(canonical(intent)).hexdigest()
        row = await self.journal.lookup(operation)
        if row is None:
            dialog, topic = await self.with_telegram(lambda telegram: telegram.check(draft))
            row = await self.journal.prepare_draft(operation, fingerprint, peer_key, {
                "target": target.dump(), "text": draft.text, "topic_root": draft.topic_root,
                "entities": list(entities),
                "link_bot": getattr(dialog, "bot_username", "") if (
                    self.preview_destination and target.entry.kind == "bot"
                    and query.text_format == "plain" and draft.anchor is None
                ) else "",
                "receipt": {
                    "text_format": query.text_format,
                    "require_owner_pair": draft.require_owner_pair,
                    "display_name": dialog.display_name, "topic_title": dialog.topic_title,
                    "account": self.journal.account,
                    "target_ref": query.peer_ref, "peer_kind": target.entry.kind,
                    "label": target.entry.label, "reply_to": draft.reply_id, "topic_id": topic,
                    "telegram_message_ids": [],
                },
            })
        return await self.preview(row, fingerprint)

    async def prepare_forward(self, query: ForwardPrepare) -> dict[str, Any]:
        destination = target_from_peer_ref(query.peer_ref, self.refs)
        sources = [target_from_message_ref(ref, self.refs) for ref in query.message_refs]
        source = sources[0][0]
        if any((target.peer_id, target.entry.kind) != (source.peer_id, source.entry.kind)
               for target, _ in sources):
            raise CommandRuntimeError("ru_forward_source_peer_mismatch")
        ids = [identifier for _, identifier in sources]
        if len(set(ids)) != len(ids):
            raise CommandRuntimeError("ru_forward_duplicate_source")
        operation = self.operation_id(query.request_key)
        peer_key = text_peer(destination).key
        fingerprint = hashlib.sha256(canonical([
            "forward", peer_key, destination.entry.kind, source.peer_id, source.entry.kind, ids,
        ])).hexdigest()
        row = await self.journal.lookup(operation)
        if row is None:
            destination_details: dict[str, Any] = {}

            async def check(telegram: TelegramRuText) -> list[dict[str, Any]]:
                if self.preview_destination:
                    selected, _ = await telegram.check_destination(destination)
                    destination_details["display_name"] = selected.display_name
                _, snapshots = await TelegramRuForward(telegram).source(
                    source, ids, documents=self.preview_destination,
                )
                return snapshots

            snapshots = await self.with_telegram(check)
            row = await self.journal.prepare_draft(operation, fingerprint, peer_key, {
                "target": destination.dump(),
                "source": source.dump(),
                "elements": [
                    {"source_message_id": identifier, **snapshot}
                    for identifier, snapshot in zip(ids, snapshots, strict=True)
                ],
                "receipt": {
                    "action": "forward", "account": self.journal.account, **destination_details,
                    "target_ref": query.peer_ref,
                    "peer_kind": destination.entry.kind, "label": destination.entry.label,
                    "source_kind": source.entry.kind, "source_label": source.entry.label,
                },
            })
        return await self.preview(row, fingerprint)

    async def preview(self, row: RuntimeOperationRow, fingerprint: str) -> dict[str, Any]:
        if row.fingerprint != fingerprint:
            raise CommandRuntimeError("request_key_payload_conflict")
        if row.state != "prepared" or _utc(row.expires_at) <= utc_now():
            return await self.journal.result(row.id)
        data = self.journal.meta(row)
        # A previous worker cannot consume a formatted approval and send plain text.
        version = "ru-text-v2" if "entities" in data else "ru-text-v1"
        options: dict[str, Any] = {}
        policy = match_policy(self.journal.account, data.get("link_bot", ""), data.get("text", ""))
        if self.preview_destination and policy is not None:
            deadline = int(_utc(row.created_at).timestamp()) + 300
            if not browser_ready():
                options["link_check_status"] = "browser_unavailable"
            elif utc_now().timestamp() < deadline:
                # The optional ticket and the ordinary one compete for the same single claim.
                options["link_check"] = {
                    "bot": policy.bot, "button": policy.label, "origin": policy.origin,
                    "effect": "Send the displayed command once and verify one fresh login. "
                              "Only for an explicit owner request. No page content returned.",
                    "expires_unix": deadline,
                    "approval": self.journal.tokens.encode({
                        "purpose": "bot-link-v1", "operation": row.id.hex, "digest": fingerprint,
                        "policy": policy_id(policy), "deadline": deadline,
                    }),
                }
        return {
            **self.journal.public(row), **options,
            "approval": self.journal.tokens.encode({
                "purpose": version, "operation": row.id.hex, "digest": fingerprint,
            }),
            "expires_at": _utc(row.expires_at).isoformat(),
            **({"text": data["text"], "entities": data.get("entities", [])}
               if "text" in data else {}),
        }

    async def reconcile(self, operation: UUID, receipt: dict[str, Any]) -> dict[str, Any]:
        from telethon.errors import (  # type: ignore[import-untyped]
            FloodWaitError,
            RPCError,
            SlowModeWaitError,
        )

        row = await self.journal.lookup(operation)
        if row is None or row.state != "unknown":
            return await self.journal.result(operation)
        if await self.journal.readback_paused(row.peer_key, self.rx_key):
            return receipt
        data = self.journal.meta(row)
        if receipt.get("action") == "forward":
            return await self.reconcile_forward(operation, data, receipt)
        message_id = data.get("provider_message_id")
        if type(message_id) is not int:
            return receipt
        draft = restore_draft(data)

        async def readback(telegram: TelegramRuText) -> datetime:
            return await telegram.reconcile(draft, receipt["topic_id"], message_id)

        try:
            sent_at = await self.with_telegram(readback)
        except (FloodWaitError, SlowModeWaitError) as exc:
            return await self.journal.settle(
                operation, state="unknown", code="ru_text_delivery_unknown",
                wait_code=(RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError)
                           else RU_TEXT_FLOOD_WAIT),
                wait_seconds=exc.seconds,
            )
        except (CommandRuntimeError, OSError, TimeoutError, RPCError):
            return receipt
        return await self.journal.settle(
            operation, state="succeeded", telegram_id=message_id, sent_at=sent_at,
            message_ref=message_reference(self.refs, draft.target, message_id),
        )

    async def execute(self, approval: str) -> dict[str, Any]:
        from telethon.errors import (
            FloodWaitError,
            RPCError,
            SlowModeWaitError,
        )

        try:
            ticket = self.journal.tokens.decode(approval)
            if (ticket["purpose"] not in ("ru-text-v1", "ru-text-v2", "bot-link-v1")
                    or not isinstance(ticket["digest"], str)):
                raise ValueError("Wrong ticket")
            operation = UUID(hex=ticket["operation"])
        except (CommandRuntimeError, KeyError, TypeError, ValueError):
            raise CommandRuntimeError("ru_text_approval_invalid") from None
        policy: LoginPolicy | None = None
        deadline = 0
        if ticket["purpose"] == "bot-link-v1":
            saved = await self.journal.lookup(operation)
            if not self.preview_destination or saved is None:
                raise CommandRuntimeError("bot_link_approval_invalid")
            original = self.journal.meta(saved)
            policy = match_policy(
                self.journal.account, original.get("link_bot", ""), original.get("text", ""),
            )
            deadline = int(_utc(saved.created_at).timestamp()) + 300
            if (policy is None or policy_id(policy) != ticket["policy"]
                    or deadline != ticket["deadline"]):
                raise CommandRuntimeError("bot_link_approval_invalid")
            if saved.state == "prepared" and utc_now().timestamp() >= deadline:
                raise CommandRuntimeError("bot_link_approval_expired")
        row, existing = await self.journal.claim(operation, ticket["digest"], self.rx_key)
        if existing is not None:
            return existing
        data = self.journal.meta(row)
        receipt = data["receipt"]
        if receipt.get("action") == "forward":
            return await self.execute_forward(operation, data)
        draft = restore_draft(data)
        pending_url: str | None = None
        link_status = "not_attempted" if policy else None
        in_send_rpc = False
        armed = False
        telegram_id: int | None = None
        sent_at: datetime | None = None
        state = "rejected"
        code: str | None = "ru_text_dispatch_interrupted"
        wait_code, wait_seconds = None, None

        async def dispatch(telegram: TelegramRuText) -> None:
            nonlocal armed, in_send_rpc, telegram_id, sent_at, pending_url, link_status
            dialog, topic = await telegram.check(draft)
            if "display_name" in receipt and dialog.display_name != receipt["display_name"]:
                raise CommandRuntimeError("ru_text_destination_changed")
            if topic != receipt["topic_id"] or (
                "topic_title" in receipt and dialog.topic_title != receipt["topic_title"]
            ):
                raise CommandRuntimeError("ru_text_topic_changed")
            if policy is not None:
                dialog = await check_context(telegram.client, dialog, policy, deadline)
                readiness = await preflight_login(policy, deadline)
                if readiness != "ready":
                    link_status = readiness
                    raise CommandRuntimeError("bot_link_preflight_failed")
                # The public page may take time. Revalidate the recipient before arming.
                dialog, topic = await telegram.check(draft)
                if (dialog.display_name != receipt["display_name"]
                        or topic != receipt["topic_id"]
                        or dialog.topic_title != receipt["topic_title"]):
                    raise CommandRuntimeError("bot_link_context_changed")
                dialog = await check_context(telegram.client, dialog, policy, deadline)
            random_id = self.journal.random_ids(operation, 1)[0]
            await self.journal.arm(operation, random_id)
            armed = in_send_rpc = True
            telegram_id = await telegram.send(dialog, draft, topic, random_id)
            in_send_rpc = False
            if telegram_id is None:
                raise CommandRuntimeError("ru_text_delivery_unknown")
            await self.journal.checkpoint(operation, telegram_id)
            sent_at = await telegram.verify(dialog, draft, topic, telegram_id)
            if policy is not None:
                link_status = "no_unique_verified_button"
                pending_url = await fresh_link(
                    telegram.client, dialog, policy, sent_at, telegram_id, deadline,
                )

        try:
            await self.with_telegram(dispatch)
            if policy is not None and pending_url is not None:
                link_status = "unknown"
                link_status = await verify_login(policy, pending_url, deadline)
        except (FloodWaitError, SlowModeWaitError) as exc:
            if not in_send_rpc and armed:
                state, code = "unknown", "ru_text_delivery_unknown"
            wait_code = (
                RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError) else RU_TEXT_FLOOD_WAIT
            )
            wait_seconds = exc.seconds
        except RPCError as exc:
            denied = exc.message in _SEND_DENIALS or type(exc).__name__ in _DENIAL_TYPES
            if denied and (in_send_rpc or not armed):
                code = "ru_text_write_forbidden"
            elif armed:
                state, code = "unknown", "ru_text_delivery_unknown"
        except CommandRuntimeError as exc:
            if armed:
                state, code = "unknown", "ru_text_delivery_unknown"
            else:
                code = str(exc)
        except (OSError, TimeoutError, ValueError):
            if armed:
                state, code = "unknown", "ru_text_delivery_unknown"
        finally:
            if sent_at is not None:
                state, code = "succeeded", None
            elif armed and state == "rejected" and code == "ru_text_dispatch_interrupted":
                if wait_code is None or not in_send_rpc:
                    state, code = "unknown", "ru_text_delivery_unknown"
            result = await self.journal.settle(
                operation, state=state, code=code, telegram_id=telegram_id, sent_at=sent_at,
                link_status=link_status,
                message_ref=(message_reference(self.refs, draft.target, telegram_id)
                             if sent_at and telegram_id else None),
                wait_code=wait_code, wait_seconds=wait_seconds,
            )
        return result

    async def execute_forward(self, operation: UUID, data: dict[str, Any]) -> dict[str, Any]:
        from telethon.errors import (
            ChatForwardsRestrictedError,
            FloodWaitError,
            MessageIdInvalidError,
            RPCError,
            SlowModeWaitError,
        )

        source = HistoryTarget.load(data["source"])
        destination = HistoryTarget.load(data["target"])
        elements = data["elements"]
        ids = [element["source_message_id"] for element in elements]
        random_ids = self.journal.random_ids(operation, len(ids))
        armed = False
        sending = False
        confirmed: dict[int, datetime] = {}
        state, code = "rejected", "ru_forward_dispatch_interrupted"
        wait_code, wait_seconds = None, None

        async def dispatch(telegram: TelegramRuText) -> None:
            nonlocal armed, sending, confirmed
            forward = TelegramRuForward(telegram)
            source_dialog, snapshots = await forward.source(
                source, ids, documents=self.preview_destination,
            )
            if [item["snapshot"] for item in snapshots] != [item["snapshot"] for item in elements]:
                raise CommandRuntimeError("ru_forward_source_changed")
            destination_dialog, _ = await telegram.check_destination(destination)
            if ("display_name" in data["receipt"] and
                    destination_dialog.display_name != data["receipt"]["display_name"]):
                raise CommandRuntimeError("ru_text_destination_changed")
            await self.journal.arm(operation, random_ids)
            armed = sending = True
            mappings = await forward.forward(source_dialog, destination_dialog, ids, random_ids)
            sending = False
            await self.journal.checkpoint(operation, mappings)
            candidates = [
                (mappings[key], element)
                for key, element in zip(random_ids, elements, strict=True) if key in mappings
            ]
            confirmed = await forward.verify(
                destination_dialog, candidates, source=source,
            )

        try:
            await self.with_telegram(dispatch)
        except (FloodWaitError, SlowModeWaitError) as exc:
            wait_code = (
                RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError) else RU_TEXT_FLOOD_WAIT
            )
            wait_seconds = exc.seconds
        except (ChatForwardsRestrictedError, MessageIdInvalidError) as exc:
            if sending or not armed:
                code = (
                    "ru_forward_protected" if isinstance(exc, ChatForwardsRestrictedError)
                    else "history_message_not_found"
                )
        except RPCError as exc:
            if (sending or not armed) and (
                exc.message in _SEND_DENIALS or type(exc).__name__ in _DENIAL_TYPES
            ):
                code = "ru_text_write_forbidden"
        except CommandRuntimeError as exc:
            if not armed:
                code = str(exc)
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            if armed and code == "ru_forward_dispatch_interrupted":
                if wait_code is None or not sending:
                    state, code = "unknown", "ru_text_delivery_unknown"
            result = await self.journal.settle(
                operation, state=state, code=code, wait_code=wait_code,
                wait_seconds=wait_seconds, forward_confirmed=confirmed,
            )
        return result

    async def reconcile_forward(
        self, operation: UUID, data: dict[str, Any], receipt: dict[str, Any],
    ) -> dict[str, Any]:
        from telethon.errors import FloodWaitError, RPCError, SlowModeWaitError

        candidates = forward_candidates(data)
        if not candidates:
            return receipt
        destination = HistoryTarget.load(data["target"])
        try:
            confirmed = await self.with_telegram(
                lambda telegram: TelegramRuForward(telegram).reconcile(
                    destination, candidates, source=HistoryTarget.load(data["source"]),
                ),
            )
        except (FloodWaitError, SlowModeWaitError) as exc:
            return await self.journal.settle(
                operation, state="unknown", code="ru_text_delivery_unknown",
                wait_code=(RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError)
                           else RU_TEXT_FLOOD_WAIT),
                wait_seconds=exc.seconds,
            )
        except (CommandRuntimeError, OSError, TimeoutError, RPCError):
            return receipt
        if not confirmed:
            return receipt
        return await self.journal.settle(
            operation, state="unknown", code="ru_text_delivery_unknown",
            forward_confirmed=confirmed,
        )


def forward_candidates(data: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    return [
        (element["provider_message_id"], element)
        for element in data["elements"]
        if "provider_message_id" in element and "confirmed_at" not in element
    ]


def restore_draft(data: dict[str, Any]) -> TextDraft:
    return TextDraft(
        HistoryTarget.load(data["target"]), data["text"], data["receipt"]["reply_to"],
        data["topic_root"], tuple(data.get("entities", ())),
        data["receipt"].get("require_owner_pair", False),
    )
