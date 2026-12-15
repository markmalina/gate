"""Owner product workflow for direct RU and independent Rich operator sends."""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

import httpx

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.rx_contract import (
    RX_CHUNK,
    RX_EXECUTE,
    RX_HISTORY,
    RX_OPEN,
    RX_PREPARE,
    RxExecute,
    RxHistory,
    RxInput,
    RxOpen,
    RxResult,
    RxSend,
)
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxOperations,
    download_work_files,
    request_digest,
)
from app.personal_telegram.rx_telegram import TelegramRx, Upload

if TYPE_CHECKING:
    from app.personal_telegram.product_bridge import ProductSettings


class RxCall(Protocol):
    def __call__[T](self, function: Callable[[TelegramRx], Awaitable[T]], /) -> Awaitable[T]: ...


REMOTE_STATES = {"succeeded", "rejected", "unknown", "rate_limited"}
KNOWN_RPC = {
    "CHAT_WRITE_FORBIDDEN": "rx_dialog_write_forbidden",
    "USER_IS_BLOCKED": "rx_dialog_blocked",
    "YOU_BLOCKED_USER": "rx_dialog_blocked",
    "BOT_INVALID": "rx_peer_mismatch",
    "POLL_UNSUPPORTED": "rx_telegram_poll_unsupported",
    "CHAT_SEND_POLL_FORBIDDEN": "rx_telegram_poll_forbidden",
    "POLL_ANSWER_INVALID": "rx_telegram_poll_answer_invalid",
    "MEDIA_INVALID": "rx_telegram_media_invalid",
    "MEDIA_CAPTION_TOO_LONG": "rx_telegram_caption_too_long",
    "MEDIA_EMPTY": "rx_telegram_media_empty",
    "STICKER_INVALID": "rx_telegram_sticker_invalid",
    "REPLY_MESSAGE_ID_INVALID": "rx_telegram_reply_invalid",
    "BUTTON_DATA_INVALID": "rx_telegram_button_invalid",
    "USER_PRIVACY_RESTRICTED": "rx_telegram_privacy_restricted",
    "CHAT_SEND_MEDIA_FORBIDDEN": "rx_telegram_media_forbidden",
}
KNOWN_PRE_SEND = {
    "rx_button_changed",
    "rx_button_not_found",
    "rx_message_not_found",
    "rx_peer_mismatch",
    "rx_button_separate_action_required",
    "rx_button_wrong_sender",
    "rx_reply_id_unmapped",
    "session_owner_unavailable",
}


class RxBridge:
    def __init__(self, config: ProductSettings, journal: RxOperations, with_telegram: RxCall):
        self.config = config
        self.journal = journal
        self.with_telegram = with_telegram

    async def call(self, tool: str, query: RxInput) -> dict[str, Any]:
        if tool == RX_HISTORY and isinstance(query, RxHistory):
            return await self.with_telegram(lambda tg: tg.history(query))
        if tool in {RX_OPEN, RX_CHUNK} and isinstance(query, RxOpen):
            return await self.with_telegram(lambda tg: tg.open(query, read_bytes=tool == RX_CHUNK))
        if isinstance(query, RxResult):
            operation = UUID(hex=query.operation_id[3:])
            previous = await self.journal.get(operation)
            if previous["state"] == "unknown":
                retry_at = previous.get("retry_at")
                if retry_at and datetime.fromisoformat(retry_at) > utc_now():
                    return previous
                if await self.journal.readback_paused(
                    self.journal.dialog.peer_key, self.journal.physical_peer_key,
                ):
                    return previous
                if previous["direction"] == "rx_to_ru":
                    return await self.reconcile_rich(operation, previous)
                if previous.get("transfer_state") == "accepted":
                    return await self.reconcile_outgoing(operation, previous)
            if previous["state"] == "running":
                return {**previous, "state": "unknown", "error": "rx_delivery_unknown"}
            return previous
        if not isinstance(query, RxSend):
            raise CommandRuntimeError("rx_invalid_arguments")
        if query.direction == "rx_to_ru" and not self.config.rx_operator_url:
            raise CommandRuntimeError("rx_operator_unavailable")
        if tool == RX_EXECUTE and isinstance(query, RxExecute):
            ticket = self.journal.tokens.decode(query.approval)
            if ticket.get("purpose") != "approval":
                raise CommandRuntimeError("rx_approval_invalid")
            if ticket.get("request_digest") != request_digest(query):
                raise CommandRuntimeError("rx_approval_payload_changed")
            operation = UUID(hex=ticket["operation"])
            try:
                existing = await self.journal.get(operation)
            except CommandRuntimeError as error:
                if str(error) != "rx_operation_not_found":
                    raise
            else:
                return existing
        files = await download_work_files(query, self.config.rx_file_hosts)
        if tool == RX_PREPARE:
            button = None
            if query.payload.kind == "button":
                _, _, button = await self.with_telegram(lambda tg: tg.button(query.payload))
            return self.journal.preview(query, files, button)
        if not isinstance(query, RxExecute):
            raise CommandRuntimeError("rx_invalid_arguments")
        operation, approved = self.journal.validate(query.approval, query, files)
        return await self.deliver(operation, query, files, approved)

    async def deliver(
        self,
        operation: UUID,
        query: RxSend,
        uploads: list[Upload],
        approved: dict[str, Any],
    ) -> dict[str, Any]:
        from telethon.errors import RPCError, SlowModeWaitError  # type: ignore[import-untyped]

        kind = query.payload.kind
        count = len(query.payload.items) if kind == "album" else 1
        snapshot: dict[str, Any] | None = None
        if query.direction == "rx_to_ru":
            snapshot = await self.with_telegram(lambda tg: tg.history(RxHistory(limit=1)))
        context = None
        if snapshot is not None:
            context = {
                "after_id": max((m["message_id"] for m in snapshot["messages"]), default=0),
                "kind": kind,
                "count": count,
                "text_digest": _text_digest(query.payload.text),
                "captions": [_text_digest(m.caption) for m in query.payload.items],
                "kinds": [m.kind for m in query.payload.items],
                "reply_to": query.payload.reply_to,
            }
        previous = await self.journal.reserve(
            operation,
            approved["digest"],
            query.direction,
            count,
            kind,
            context,
        )
        if previous is not None:
            return previous
        finished: dict[str, Any] = {}
        try:
            if query.direction == "ru_to_rx":
                ids, extra = await self.with_telegram(
                    lambda tg: tg.send(
                        query.payload,
                        uploads,
                        self.journal.random_ids(operation, count),
                        approved["button"],
                        lambda ids: self.journal.acknowledge_ids(operation, ids),
                    )
                )
                finished = {"state": "succeeded", "details": {"telegram_message_ids": ids, **extra}}
            else:
                assert context is not None
                result = await self.rich_call(operation, query, uploads)
                finished = await self.rich_result(result, context=context, operation=operation)
        except RPCError as error:
            retry = getattr(error, "seconds", None)
            if type(retry) is int and retry > 0:
                wait = (
                    RU_TEXT_SLOW_MODE if isinstance(error, SlowModeWaitError)
                    else RU_TEXT_FLOOD_WAIT
                )
                finished = {"state": "rejected", "code": wait, "retry_after": retry}
            elif error.message in KNOWN_RPC:
                finished = {"state": "rejected", "code": KNOWN_RPC[error.message]}
            else:
                finished = {"state": "unknown", "code": "rx_delivery_unknown"}
        except CommandRuntimeError as error:
            code = str(error)
            if code in KNOWN_PRE_SEND:
                finished = {"state": "rejected", "code": code}
            else:
                finished = {"state": "unknown", "code": "rx_delivery_unknown"}
        except (TimeoutError, OSError, ValueError, httpx.HTTPError):
            finished = {"state": "unknown", "code": "rx_delivery_unknown"}
        finally:
            if not finished:
                finished = {"state": "unknown", "code": "rx_delivery_unknown"}
            final = await self.journal.finish(operation, **finished)
        return final

    async def rich_call(
        self,
        operation: UUID,
        query: RxSend | None,
        uploads: list[Upload] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "operation_id": "rx_" + operation.hex,
            "bot_id": self.config.rx_bot_id,
            "owner_id": self.config.expected_provider_owner,
        }
        path = "/rx/operator/result"
        if query is not None:
            path = "/rx/operator/deliver"
            body["payload"] = query.payload.model_dump(mode="json")
            if query.payload.reply_to:
                body["payload"]["reply_to"] = await self.journal.rich_reply_id(
                    query.payload.reply_to
                )
            body["uploads"] = [
                {**item.public(), "data": base64.b64encode(item.data).decode()}
                for item in (uploads or [])
            ]
        async with httpx.AsyncClient(timeout=21, follow_redirects=False, trust_env=False) as http:
            response = await http.post(
                self.config.rx_operator_url + path,
                headers={
                    "Authorization": "Bearer " + self.config.rx_operator_token.get_secret_value()
                },
                json=body,
            )
            result = response.json()
            if response.status_code != 200 and (
                not isinstance(result, dict)
                or result.get("error")
                not in {
                    "rx_operator_peer_mismatch",
                    "rx_operator_denied",
                    "rx_upload_limit",
                    "rx_operator_input_invalid",
                }
            ):
                response.raise_for_status()
        if not isinstance(result, dict) or (
            "error" not in result
            and (
                result.get("operation_id") != body["operation_id"]
                or result.get("state") not in REMOTE_STATES
            )
        ):
            raise CommandRuntimeError("rx_operator_response_invalid")
        return result

    async def reconcile_outgoing(
        self, operation: UUID, previous: dict[str, Any],
    ) -> dict[str, Any]:
        from telethon.errors import FloodWaitError, RPCError, SlowModeWaitError

        ids = previous.get("telegram_acknowledged_ids")
        if not ids:
            return previous

        async def verify(tg: TelegramRx) -> bool:
            for identifier in ids:
                if not (await tg.get(identifier)).out:
                    return False
            return True

        try:
            if await self.with_telegram(verify):
                return await self.journal.finish(
                    operation, state="succeeded", details={"telegram_message_ids": ids},
                )
        except (FloodWaitError, SlowModeWaitError) as exc:
            return await self.journal.finish(
                operation, state="unknown", retry_after=exc.seconds,
                code=(RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError)
                      else RU_TEXT_FLOOD_WAIT),
            )
        except (CommandRuntimeError, RPCError, OSError, ValueError):
            pass
        return previous

    async def reconcile_rich(self, operation: UUID, previous: dict[str, Any]) -> dict[str, Any]:
        from telethon.errors import FloodWaitError, RPCError, SlowModeWaitError

        context = previous.get("verification")
        if not isinstance(context, dict):
            return previous
        try:
            result = await self.rich_call(operation, None)
            # Refusal to look up a receipt says nothing about the original send.
            if result.get("error"):
                return previous
            finished = await self.rich_result(result, context=context, operation=operation)
        except (FloodWaitError, SlowModeWaitError) as exc:
            return await self.journal.finish(
                operation, state="unknown", retry_after=exc.seconds,
                code=(RU_TEXT_SLOW_MODE if isinstance(exc, SlowModeWaitError)
                      else RU_TEXT_FLOOD_WAIT),
            )
        except (CommandRuntimeError, httpx.HTTPError, RPCError, OSError, ValueError):
            return previous
        return await self.journal.finish(operation, **finished)

    async def rich_result(
        self, result: dict[str, Any], *, context: dict[str, Any], operation: UUID,
    ) -> dict[str, Any]:
        error = result.get("error")
        if error in {
            "rx_acceptance_session_closed",
            "rx_acceptance_limit",
            "rx_operator_input_invalid",
            "rx_operator_peer_mismatch",
            "rx_operator_denied",
            "rx_upload_limit",
        }:
            return {"state": "rejected", "code": error}
        if result.get("state") == "rate_limited" and type(result.get("retry_at")) is int:
            return {
                "state": "rejected",
                "code": "rx_rate_limited",
                "retry_after": max(1, result["retry_at"] - int(time.time())),
            }
        if result.get("state") == "rejected":
            return {"state": "rejected", "code": "rx_bot_api_rejected"}
        details: dict[str, Any] = {"verification": context}
        ids = result.get("telegram_message_ids")
        if (
            result.get("state") == "succeeded"
            and isinstance(ids, list)
            and len(ids) == context["count"]
            and all(type(i) is int and i > 0 for i in ids)
            and len(set(ids)) == len(ids)
        ):
            await self.journal.acknowledge_ids(operation, ids, bot=True)
            details["bot_api_message_ids"] = ids
            # Bot API message IDs are in the bot's own namespace. A media
            # object ID from the trusted operator is independent of that ID.
            media_ids = result.get("telegram_media_ids")
            if (
                isinstance(media_ids, list) and len(media_ids) == len(ids)
                and all(type(value) is int and value != 0 for value in media_ids)
            ):
                context = {**context, "media_ids": media_ids}
            try:
                history = await self.with_telegram(
                    lambda tg: tg.history(RxHistory(after_id=context["after_id"] or None, limit=10))
                )
                matched = (
                    self.match_rich(history["messages"], context)
                    if history["state"] == "ok" and not history.get("next_cursor") else []
                )
            except CommandRuntimeError:
                matched = []
            if len(matched) == context["count"]:
                return {
                    "state": "succeeded",
                    "details": {
                        **details,
                        "telegram_message_ids": matched,
                        "sender_verified": True,
                    },
                }
        return {"state": "unknown", "code": "rx_delivery_readback_pending", "details": details}

    @staticmethod
    def match_rich(history: list[dict[str, Any]], context: dict[str, Any]) -> list[int]:
        kind = context["kind"]
        incoming = [
            msg
            for msg in reversed(history)
            if msg["message_id"] > context["after_id"] and msg["direction"] == "rx_to_ru"
            and msg.get("reply_to") == context.get("reply_to")
            and not msg.get("protected") and not msg.get("forwarded")
        ]
        media_ids = context.get("media_ids")
        if kind != "text" and not media_ids:
            return []
        if kind == "album":
            groups: dict[str, list[dict[str, Any]]] = {}
            for msg in incoming:
                if msg["album_id"]:
                    groups.setdefault(msg["album_id"], []).append(msg)
            matches = [
                group
                for group in groups.values()
                if [_text_digest(m["text"]) for m in group] == context["captions"]
                and [m["kind"] for m in group] == context.get("kinds")
                and [m.get("media_id") for m in group] == media_ids
            ]
        else:
            matches = [
                [msg]
                for msg in incoming
                if msg["kind"] == kind and not msg.get("album_id")
                and _text_digest(msg["text"]) == context["text_digest"]
                and (kind == "text" or [msg.get("media_id")] == media_ids)
            ]
        return [msg["message_id"] for msg in matches[0]] if len(matches) == 1 else []


def _text_digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def safe_code(error: Exception) -> str:
    text = str(error)
    return text if re.fullmatch(r"[a-z][a-z0-9_]{0,95}", text) else "rx_worker_unavailable"
