"""Durable confirmation and receipts for the RX route, on the existing RU journal."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import mimetypes
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import and_, or_, select

from app.personal_telegram.by_journal import ByStore
from app.personal_telegram.command_scope import RU_TEXT_CAPABILITY, CommandRuntimeError, utc_now
from app.personal_telegram.command_store import (
    RuntimeBindingRow,
    RuntimeOperationRow,
    SqlCommandStore,
    _utc,
)
from app.personal_telegram.rx_contract import (
    MAX_UPLOAD,
    RX,
    MediaSend,
    RxSend,
    WorkFile,
    valid_work_file_host,
)
from app.personal_telegram.rx_telegram import Upload

_CAPABILITY = "rx_acceptance"
_PEER_KEY = "fixed:erexobot"
_LIMIT = {"ru_to_rx": 50, "rx_to_ru": 80}
_TICKET_TTL = 1800
_DEFAULT_WORK_FILE_HOST = "files.oaiusercontent.com"


class WorkFileOriginError(CommandRuntimeError):
    def __init__(self, code: str, host: str):
        super().__init__(code)
        self.host = host


def check_work_file_origin(download_url: str, admitted_hosts: tuple[str, ...]) -> None:
    try:
        url = urlsplit(download_url)
    except ValueError:
        raise CommandRuntimeError("rx_untrusted_work_file") from None
    host = url.hostname
    if (
        url.scheme != "https"
        or not host
        or url.netloc != host
        or not url.path
        or url.fragment
        or not url.query
        or not valid_work_file_host(host)
    ):
        raise CommandRuntimeError("rx_untrusted_work_file")
    if host not in (admitted_hosts or (_DEFAULT_WORK_FILE_HOST,)):
        code = "rx_untrusted_work_file" if admitted_hosts else "rx_work_file_host_unconfigured"
        raise WorkFileOriginError(code, host)


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


class RxTokens:
    def __init__(self, key: bytes, bot_id: int, client_namespace: str):
        self.cipher = Fernet(base64.urlsafe_b64encode(key))
        self.audience = f"{bot_id}:{client_namespace}"

    def encode(self, payload: dict[str, Any]) -> str:
        return self.cipher.encrypt(canonical([self.audience, payload])).decode()

    def decode(self, token: str) -> dict[str, Any]:
        return self._decode(token, ttl=_TICKET_TTL)

    def journal_dialog(self, token: str) -> dict[str, Any]:
        # Only for a sealed historic receipt, never for a new selection or dispatch.
        data = self._decode(token, ttl=None)
        if data.get("purpose") != "ru-dialog-peer-v1":
            raise CommandRuntimeError("media_receipt_invalid")
        return data

    def decode_owner_attachment(self, token: str) -> dict[str, Any]:
        # An old card identifies the original. The caller must still authorize
        # the current owner and verify the live Telegram attachment on each read.
        payload = self._decode(token, ttl=None)
        if payload.get("purpose") != "attachment" or type(payload.get("media_id")) is not int:
            raise CommandRuntimeError("rx_attachment_invalid")
        return payload

    def _decode(self, token: str, *, ttl: int | None) -> dict[str, Any]:
        try:
            decoded_aud, payload = json.loads(self.cipher.decrypt(token.encode(), ttl=ttl))
            if decoded_aud != self.audience or not isinstance(payload, dict):
                raise ValueError
            return payload
        except (InvalidToken, TypeError, ValueError):
            raise CommandRuntimeError("rx_reference_invalid_or_expired") from None


async def download_work_files(query: MediaSend, admitted_hosts: tuple[str, ...]) -> list[Upload]:
    return await load_work_files(query.files, admitted_hosts)


async def load_work_files(
    items: Sequence[WorkFile], admitted_hosts: tuple[str, ...], *, limit: int = MAX_UPLOAD,
) -> list[Upload]:
    if not items:
        return []
    for item in items:
        check_work_file_origin(item.download_url, admitted_hosts)
    files = []
    total = 0
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as http:
        for item in items:
            # BytesIO.getvalue shares its immutable buffer on CPython. Avoid an
            # extra full-size copy while finalizing a large Work document.
            buffer = io.BytesIO()
            digest = hashlib.sha256()
            async with http.stream("GET", item.download_url) as response:
                if response.status_code != 200:
                    raise CommandRuntimeError("rx_work_file_unavailable")
                mime = (
                    (item.mime_type or response.headers.get("Content-Type", ""))
                    .split(";")[0]
                    .lower()
                )
                if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime):
                    mime = "application/octet-stream"
                async for part in response.aiter_bytes(64 * 1024):
                    total += len(part)
                    if total > limit:
                        raise CommandRuntimeError("rx_work_file_size_limit")
                    buffer.write(part)
                    digest.update(part)
            data = buffer.getvalue()
            if not data:
                raise CommandRuntimeError("rx_work_file_empty")
            ext = mimetypes.guess_extension(mime) or ".bin"
            filename = PurePosixPath((item.file_name or f"work{ext}").replace("\\", "/")).name
            if not filename or re.search(r"[\x00-\x1f\x7f]", filename):
                raise CommandRuntimeError("rx_work_file_name_invalid")
            files.append(Upload(filename, mime, digest.hexdigest(), data))
    return files


def request_digest(query: RxSend) -> str:
    return hashlib.sha256(
        canonical(
            {
                "direction": query.direction,
                "payload": query.payload.model_dump(mode="json"),
                "files": [item.model_dump(exclude={"download_url"}) for item in query.files],
            }
        )
    ).hexdigest()


def digest(query: RxSend, files: list[Upload]) -> str:
    return hashlib.sha256(
        canonical(
            {
                "direction": query.direction,
                "payload": query.payload.model_dump(mode="json"),
                "files": [item.public() for item in files],
            }
        )
    ).hexdigest()


@dataclass(frozen=True)
class DialogJournalScope:
    capability: str
    peer_key: str
    operation_prefix: str
    direction_limits: dict[str, int]


RU_TEXT_FLOOD_WAIT = "ru_text_flood_wait"
RU_TEXT_SLOW_MODE = "ru_text_slow_mode"


def text_fence_query(
    binding_id: UUID, peer_keys: set[str], now: datetime,
) -> Any:
    row = RuntimeOperationRow
    return select(row).where(
        row.binding_id == binding_id,
        or_(
            and_(row.peer_key.in_(peer_keys), row.state.in_(("running", "unknown"))),
            and_(row.available_at > now, or_(
                row.state == "running",
                row.error_code == RU_TEXT_FLOOD_WAIT,
                and_(row.peer_key.in_(peer_keys), row.error_code == RU_TEXT_SLOW_MODE),
                and_(row.capability == RU_TEXT_CAPABILITY, row.state == "succeeded"),
                and_(row.peer_key.in_(peer_keys), row.error_code == "rx_rate_limited"),
            )),
        ),
    )


def blocks_dispatch(row: RuntimeOperationRow, peers: set[str], now: datetime) -> bool:
    return row.peer_key in peers and (
        row.state == "unknown"
        or (row.state == "running" and _utc(row.available_at) <= now
            and (row.capability != RU_TEXT_CAPABILITY or row.attempt_id is not None))
    )


def check_text_fence(
    rows: list[RuntimeOperationRow], peer_keys: set[str], now: datetime,
) -> dict[str, Any] | None:
    deadlines = []
    for row in rows:
        same_peer = row.peer_key in peer_keys
        until = _utc(row.available_at)
        if blocks_dispatch(row, peer_keys, now):
            raise CommandRuntimeError("ru_text_reconciliation_required")
        if until > now and (
            row.state == "running"
            or row.error_code == RU_TEXT_FLOOD_WAIT
            or (same_peer and row.error_code in {RU_TEXT_SLOW_MODE, "rx_rate_limited"})
            or (row.capability == RU_TEXT_CAPABILITY and row.state == "succeeded")
        ):
            deadlines.append(until if row.state != "running" else min(
                until, now + timedelta(seconds=1),
            ))
    if not deadlines:
        return None
    return {"error": "ru_text_rate_limited", "retry_at": max(deadlines).isoformat()}


def legacy_text_peer_keys(peer_key: str, rx_key: str | None = None) -> set[str]:
    if peer_key == _PEER_KEY and rx_key is not None:
        return {peer_key, rx_key}
    if peer_key.startswith("chat:"):
        chat_id = peer_key.removeprefix("chat:").removeprefix("-")
        return {f"chat:{chat_id}", f"chat:-{chat_id}"}
    return {peer_key}


class RxOperations:
    def __init__(
        self, store: SqlCommandStore | ByStore, tokens: RxTokens, signing_key: bytes,
        namespace: str,
        dialog: DialogJournalScope | None = None, *, physical_peer_key: str | None = None,
    ):
        self.store = store
        self.tokens = tokens
        self.signing_key = signing_key
        self.namespace = namespace
        self.dialog = dialog or DialogJournalScope(_CAPABILITY, _PEER_KEY, "rx_", _LIMIT)
        self.physical_peer_key = physical_peer_key

    def preview(
        self, query: RxSend, files: list[Upload], button: dict[str, str] | None
    ) -> dict[str, Any]:
        operation = uuid4()
        token = self.tokens.encode(
            {
                "purpose": "approval",
                "operation": operation.hex,
                "digest": digest(query, files),
                "request_digest": request_digest(query),
                "button": button,
            }
        )
        return {
            "operation_id": self.dialog.operation_prefix + operation.hex,
            "approval": token,
            "state": "prepared",
            "from": "RU" if query.direction == "ru_to_rx" else RX,
            "to": RX if query.direction == "ru_to_rx" else "RU",
            "payload": query.payload.model_dump(mode="json", exclude_defaults=True),
            "files": [file.public() for file in files],
            "button": button,
        }

    def validate(
        self, approval: str, query: RxSend, files: list[Upload]
    ) -> tuple[UUID, dict[str, Any]]:
        token = self.tokens.decode(approval)
        if token.get("purpose") != "approval" or token.get("digest") != digest(query, files):
            raise CommandRuntimeError("rx_approval_payload_changed")
        return UUID(hex=token["operation"]), token

    def random_ids(self, operation: UUID, count: int) -> list[int]:
        return [
            int.from_bytes(
                hmac.digest(self.signing_key, operation.bytes + bytes([i]), "sha256")[:8],
                "little",
                signed=True,
            )
            or 1
            for i in range(count)
        ]

    def scope_query(self) -> Any:
        return select(RuntimeOperationRow).where(
            RuntimeOperationRow.binding_id == self.store.scope.binding_id,
            RuntimeOperationRow.owner_subject == self.store.scope.owner_subject,
            RuntimeOperationRow.client_namespace == self.namespace,
            RuntimeOperationRow.capability == self.dialog.capability,
            RuntimeOperationRow.peer_key == self.dialog.peer_key,
        )

    def meta(self, row: RuntimeOperationRow) -> dict[str, Any]:
        return self.store._cipher.unseal(self.store.scope, row.id, row.payload_ciphertext)

    def receipt(self, row: RuntimeOperationRow) -> dict[str, Any]:
        return {
            "operation_id": self.dialog.operation_prefix + row.id.hex,
            "state": row.state,
            "error": row.error_code,
            **self.meta(row)["receipt"],
        }

    async def get(self, operation: UUID) -> dict[str, Any]:
        async with self.store.sessions() as db:
            row = await db.scalar(self.scope_query().where(RuntimeOperationRow.id == operation))
            if row is None:
                raise CommandRuntimeError("rx_operation_not_found")
            if row.state != "running" or _utc(row.available_at) > utc_now():
                return self.receipt(row)
        return await self.finish(operation, state="unknown", code="rx_delivery_unknown")

    async def rich_reply_id(self, ru_message_id: int) -> int:
        async with self.store.sessions() as db:
            rows = (
                await db.scalars(self.scope_query().where(RuntimeOperationRow.state == "succeeded"))
            ).all()
            for row in rows:
                receipt = self.meta(row)["receipt"]
                for ru_id, bot_id in zip(
                    receipt["telegram_message_ids"],
                    receipt.get("bot_api_message_ids", []),
                    strict=False,
                ):
                    if ru_id == ru_message_id:
                        return int(bot_id)
        raise CommandRuntimeError("rx_reply_id_unmapped")

    async def reserve(
        self,
        operation: UUID,
        fingerprint: str,
        direction: str,
        count: int,
        kind: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now()
        async with self.store.sessions.begin() as db:
            binding = await db.scalar(
                select(RuntimeBindingRow)
                .where(RuntimeBindingRow.id == self.store.scope.binding_id)
                .with_for_update()
            )
            if binding is None or binding.custody_state != "prepared":
                raise CommandRuntimeError("ru_binding_not_found")
            rows = (await db.scalars(self.scope_query())).all()
            existing = next((row for row in rows if row.id == operation), None)
            # A legacy rate-limit receipt may actually follow an accepted send.
            # An operation ID is single use, even after its pause expires.
            if existing is not None:
                return self.receipt(existing)
            peer_keys = legacy_text_peer_keys(self.dialog.peer_key, self.physical_peer_key)
            text_rows = (await db.scalars(text_fence_query(binding.id, peer_keys, now).where(
                RuntimeOperationRow.capability.in_((
                    RU_TEXT_CAPABILITY, "owner_dialog_media", "by_owner_text",
                    "group_owner_text", _CAPABILITY,
                )),
                or_(
                    RuntimeOperationRow.capability != self.dialog.capability,
                    RuntimeOperationRow.client_namespace != self.namespace,
                    RuntimeOperationRow.peer_key != self.dialog.peer_key,
                    RuntimeOperationRow.error_code.in_((RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE)),
                ),
            ))).all()
            if check_text_fence(list(text_rows), peer_keys, now):
                raise CommandRuntimeError("ru_text_rate_limited")
            if rows and min(_utc(row.created_at) for row in rows) + timedelta(days=1) <= now:
                raise CommandRuntimeError("rx_acceptance_expired")
            if any(row.state in {"running", "unknown"} for row in rows):
                raise CommandRuntimeError("rx_delivery_reconciliation_required")
            future_pauses = [
                r for r in rows if r.error_code == "rx_rate_limited" and _utc(r.available_at) > now
            ]
            if future_pauses:
                raise CommandRuntimeError("rx_rate_limited")
            used = sum(
                self.meta(row)["count"]
                for row in rows
                if self.meta(row)["direction"] == direction and row.error_code != "rx_rate_limited"
            )
            if used + count > self.dialog.direction_limits[direction]:
                raise CommandRuntimeError("rx_acceptance_limit")
            metadata = {
                "count": count,
                "direction": direction,
                "receipt": {
                    "direction": direction,
                    "kind": kind,
                    "telegram_message_ids": [],
                    "verification": context,
                },
            }
            db.add(
                RuntimeOperationRow(
                    id=operation,
                    binding_id=binding.id,
                    owner_subject=binding.owner_subject,
                    client_namespace=self.namespace,
                    request_key=self.dialog.operation_prefix + operation.hex,
                    fingerprint=fingerprint,
                    capability=self.dialog.capability,
                    peer_key=self.dialog.peer_key,
                    payload_ciphertext=self.store._cipher.seal(
                        self.store.scope, operation, metadata
                    ),
                    delegation_id=operation,
                    expires_at=now + timedelta(days=1),
                    created_at=now,
                    available_at=now + timedelta(seconds=45),
                    state="running",
                )
            )
        return None

    async def readback_paused(
        self, peer_key: str, physical_peer_key: str | None = None,
    ) -> bool:
        # A FloodWait applies to the account, SlowMode only to the same peer.
        keys = legacy_text_peer_keys(peer_key, physical_peer_key)
        if peer_key == physical_peer_key:
            keys.add(_PEER_KEY)
        row = RuntimeOperationRow
        async with self.store.sessions() as db:
            return await db.scalar(select(row.id).where(
                row.binding_id == self.store.scope.binding_id,
                row.available_at > utc_now(),
                or_(
                    row.error_code == RU_TEXT_FLOOD_WAIT,
                    and_(row.peer_key.in_(keys), row.error_code == RU_TEXT_SLOW_MODE),
                ),
            ).limit(1)) is not None

    async def acknowledge_ids(
        self, operation: UUID, ids: list[int], *, bot: bool = False,
    ) -> None:
        """Commit provider evidence before readback, including partial albums."""
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None or row.state not in {"running", "unknown"}:
                raise CommandRuntimeError("rx_operation_not_pending")
            meta = self.meta(row)
            receipt = meta["receipt"]
            key = "bot_api_message_ids" if bot else "telegram_acknowledged_ids"
            if receipt.get(key) and receipt[key] != ids:
                raise CommandRuntimeError("rx_confirmation_changed")
            receipt[key] = ids
            receipt["transfer_state"] = "accepted" if len(ids) == meta["count"] else "partial"
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, meta)

    async def finish(
        self,
        operation: UUID,
        *,
        state: str,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        retry_after: int | None = None,
    ) -> dict[str, Any]:
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None:
                raise CommandRuntimeError("rx_operation_not_found")
            if row.state not in {"running", "unknown"}:
                return self.receipt(row)
            meta = self.meta(row)
            receipt = meta["receipt"]
            if details is not None:
                receipt.update(details)
            if state == "rejected" and (
                receipt.get("telegram_acknowledged_ids") or receipt.get("bot_api_message_ids")
            ):
                state = "unknown"
                if code not in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE}:
                    code = "rx_delivery_readback_pending"
            if retry_after is not None:
                until = utc_now() + timedelta(seconds=max(1, retry_after))
                if receipt.get("retry_at"):
                    until = max(until, _utc(row.available_at))
                row.available_at = until
                meta["receipt"]["retry_at"] = _utc(row.available_at).isoformat()
            elif state == "succeeded":
                receipt.pop("retry_at", None)
            row.state = state
            row.error_code = code
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, meta)
            return self.receipt(row)
