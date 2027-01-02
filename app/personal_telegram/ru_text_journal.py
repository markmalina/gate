"""A durable text operation in the existing RU PostgreSQL journal."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select

from app.application.delivery_outcome import Dispatch, Projection, Receipt, classify_delivery
from app.personal_telegram import mtproto_large
from app.personal_telegram.by_journal import ByStore
from app.personal_telegram.command_scope import RU_TEXT_CAPABILITY, CommandRuntimeError, utc_now
from app.personal_telegram.command_store import RuntimeBindingRow, RuntimeOperationRow, _utc
from app.personal_telegram.rx_operations import (
    RU_TEXT_FLOOD_WAIT,
    RU_TEXT_SLOW_MODE,
    RxOperations,
    blocks_dispatch,
    check_text_fence,
    legacy_text_peer_keys,
    text_fence_query,
)

_TICKET_TTL = timedelta(minutes=15)
_DISPATCH_TTL = timedelta(seconds=45)
_SEND_INTERVAL = timedelta(seconds=1)
FILE_SEND_ACTIONS = frozenset({"documents", "video"})


class RuTextJournal(RxOperations):
    result_routes: dict[str, str] | None = None

    def blocking_send(self, rows: list[RuntimeOperationRow], peers: set[str],
                      now: datetime) -> dict[str, Any] | None:
        for prior in rows:
            if not blocks_dispatch(prior, peers, now):
                continue
            detail: dict[str, Any] = {"reason": "ru_text_reconciliation_required",
                                      "stage": "claim", "prior_state": prior.state}
            if (self.result_routes and prior.client_namespace in self.result_routes
                    and prior.capability == RU_TEXT_CAPABILITY
                    and prior.owner_subject == self.store.scope.owner_subject
                    and prior.binding_id == self.store.scope.binding_id):
                detail.update(blocking_operation_id="ru_text_" + prior.id.hex,
                              result_tool=self.result_routes[prior.client_namespace])
            return detail
        return None

    async def lock_binding(self, db: Any) -> None:
        if isinstance(self.store, ByStore):
            # The BY lease and verified identity belong to the separate BY worker.
            return
        binding = await db.scalar(
            select(RuntimeBindingRow)
            .where(RuntimeBindingRow.id == self.store.scope.binding_id)
            .with_for_update()
        )
        if binding is None or binding.custody_state != "prepared":
            raise CommandRuntimeError("ru_binding_not_found")

    @property
    def account(self) -> str:
        return "BY" if isinstance(self.store, ByStore) else "RU"

    def scope_query(self) -> Any:
        row = RuntimeOperationRow
        return select(row).where(
            row.binding_id == self.store.scope.binding_id,
            row.owner_subject == self.store.scope.owner_subject,
            row.client_namespace == self.namespace,
            row.capability == RU_TEXT_CAPABILITY,
        )

    def public(self, row: RuntimeOperationRow) -> dict[str, Any]:
        data = self.meta(row)
        receipt = {
            "operation_id": "ru_text_" + row.id.hex,
            "state": row.state,
            "error": row.error_code,
            **data["receipt"],
        }
        if data.get("provider_message_id") and row.state in {"running", "unknown"}:
            receipt["telegram_acknowledged_ids"] = [data["provider_message_id"]]
            receipt["transfer_state"] = "accepted"
        if receipt.get("action") == "forward":
            items = []
            for element in data["elements"]:
                confirmed_at = element.get("confirmed_at")
                items.append({
                    "source_message_id": element["source_message_id"],
                    **({"document": {k: v for k, v in element["document"].items()
                                     if k != "identity"}} if "document" in element else {}),
                    "state": "succeeded" if confirmed_at else row.state,
                    "telegram_message_id": element.get("provider_message_id"),
                    "telegram_sent_at": confirmed_at,
                })
            receipt["items"] = items
            receipt["telegram_message_ids"] = [
                item["telegram_message_id"] for item in items if item["state"] == "succeeded"
            ]
        if receipt.get("action") == "media":
            intro = receipt.get("intro_message_id") if receipt.get("sequence") else None
            evidence = Receipt.PARTIAL if intro else Receipt.NONE
            if row.state == "succeeded":
                evidence = Receipt.ACCEPTED
            delivery = classify_delivery(evidence, Dispatch.POSSIBLE, Projection.UNOBSERVED)
            # Keep the original MCP spelling for in-flight and unsent packages.
            receipt["delivery_status"] = "confirmed" if delivery.accepted else {
                "unknown": "unknown", "running": "pending",
            }.get(row.state, "not_sent")
            if row.state == "cancelled" and row.error_code == "media_document_superseded":
                receipt["delivery_status"] = "unknown"
            if row.state == "running" and mtproto_large.large(receipt):
                receipt.update(retry_after=5, next="Poll media_result with reconcile=true.")
            receipt["retryable"] = bool(
                row.state == "rejected" and row.attempt_id is None
                and data.get("safe_retry") and _utc(row.expires_at) > utc_now()
                and _utc(row.available_at) <= utc_now()
            )
            if receipt.get("sequence"):
                if intro:
                    if delivery.accepted:
                        receipt["telegram_message_ids"] = [intro, *receipt["telegram_message_ids"]]
                    else:
                        receipt.update(delivery_status=delivery.effect.value,
                                       telegram_message_ids=[intro],
                                       sent=True)
                        if receipt["retryable"]:
                            receipt["next"] = "Resume only the album with the same approval."
                elif row.state == "unknown":
                    receipt["next"] = "Text unconfirmed. Stop. Never retry either part."
        return receipt

    async def close_replaced_document(
        self, original: RuntimeOperationRow, message_id: int, date: datetime,
    ) -> dict[str, object]:
        """Retire a stale intent on positive copy proof. Keep its non-replayable ticket."""
        async with self.store.sessions.begin() as db:
            await self.lock_binding(db)
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == original.id).with_for_update()
            )
            if row is None:
                raise CommandRuntimeError("ru_text_operation_not_found")
            now = utc_now()
            if (row.state != "unknown" or row.attempt_id != row.id
                    or row.fingerprint != original.fingerprint or row.peer_key != original.peer_key
                    or row.payload_ciphertext != original.payload_ciphertext
                    or max(_utc(row.expires_at), _utc(row.available_at)) >= now):
                return self.public(row)
            data = self.meta(row)
            receipt = data["receipt"]
            if (receipt.get("action") != "media" or receipt["payload"].get("kind") != "document"
                    or receipt.get("sequence") or receipt.get("telegram_acknowledged_ids")
                    or data.get("provider_message_id") or message_id <= data.get("after_id", 0)):
                raise CommandRuntimeError("media_receipt_invalid")
            receipt["reconciliation"] = {
                "status": "document_superseded", "sha256_verified": True,
                "copy_message_id": message_id, "copy_date": date.isoformat(),
                "original_delivery": "unknown", "caption_verified": False,
                "previous_error": row.error_code, "closed_at": now.isoformat(),
            }
            receipt["next"] = "Document already present. Original unconfirmed. Never resend."
            data.pop("safe_retry", None)
            row.state, row.error_code = "cancelled", "media_document_superseded"
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, row.id, data)
            return self.public(row)

    async def lookup(self, operation: UUID) -> RuntimeOperationRow | None:
        async with self.store.sessions() as db:
            row: RuntimeOperationRow | None = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation)
            )
            return row

    async def prepare_draft(
        self, operation: UUID, fingerprint: str, peer_key: str, metadata: dict[str, Any],
    ) -> RuntimeOperationRow:
        now = utc_now()
        async with self.store.sessions.begin() as db:
            await self.lock_binding(db)
            binding = self.store.scope
            existing: RuntimeOperationRow | None = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation)
            )
            if existing is not None:
                return existing
            row = RuntimeOperationRow(
                id=operation, binding_id=binding.binding_id, owner_subject=binding.owner_subject,
                client_namespace=self.namespace, request_key="ru_text_" + operation.hex,
                fingerprint=fingerprint, capability=RU_TEXT_CAPABILITY, peer_key=peer_key,
                payload_ciphertext=self.store._cipher.seal(self.store.scope, operation, metadata),
                delegation_id=operation, expires_at=now + _TICKET_TTL,
                created_at=now, available_at=now, state="prepared",
            )
            db.add(row)
            return row

    async def claim(
        self, operation: UUID, fingerprint: str, rx_key: str | None,
        *, document_claim: UUID | None = None, approval_expires_at: str | None = None,
    ) -> tuple[RuntimeOperationRow, dict[str, Any] | None]:
        async with self.store.sessions.begin() as db:
            await self.lock_binding(db)
            binding = self.store.scope
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None or row.fingerprint != fingerprint:
                raise CommandRuntimeError("ru_text_approval_invalid")
            data = self.meta(row)
            is_document = data["receipt"].get("action") in FILE_SEND_ACTIONS
            if is_document != (document_claim is not None) or (
                is_document and _utc(row.expires_at).isoformat() != approval_expires_at
            ):
                raise CommandRuntimeError("ru_text_approval_invalid")
            now = utc_now()
            self.expire(row, now)
            retrying = (
                row.state == "rejected" and _utc(row.expires_at) > now and (
                    is_document or (
                        data["receipt"].get("action") == "media" and data.get("safe_retry")
                        and row.attempt_id is None and _utc(row.available_at) <= now
                    )
                )
            )
            if row.state != "prepared" and not retrying:
                return row, self.public(row)
            peer_keys = legacy_text_peer_keys(row.peer_key)
            if row.peer_key == rx_key:
                peer_keys.add("fixed:erexobot")
            peers = (await db.scalars(text_fence_query(binding.binding_id, peer_keys, now))).all()
            if self.result_routes and not is_document and row.attempt_id is None:
                blocked = self.blocking_send(list(peers), peer_keys, now)
                if blocked:
                    # Commit this refusal in the transaction holding the claim lock.
                    # Never touch the earlier attempt or make this ticket replayable.
                    row.state, row.error_code = "rejected", blocked["reason"]
                    row.available_at = now
                    data.pop("safe_retry", None)
                    data["receipt"].pop("retry_at", None)
                    data["receipt"].update(
                        diagnostic=blocked, sent=False, delivery_status="not_sent",
                        retryable=False, next="Reconcile the earlier operation. Do not resend.",
                    )
                    row.payload_ciphertext = self.store._cipher.seal(
                        self.store.scope, operation, data,
                    )
                    return row, self.public(row)
            limited = check_text_fence(list(peers), peer_keys, now)
            if limited is not None:
                return row, limited
            row.state = "running"
            duration = _DISPATCH_TTL
            if (data["receipt"].get("action") in {"media", "story"}
                    and mtproto_large.large(data["receipt"])):
                duration = timedelta(seconds=mtproto_large.CLAIM_SECONDS)
            row.available_at = now + duration
            if data["receipt"].get("action") == "media":
                data.pop("safe_retry", None)
                data["receipt"].pop("diagnostic", None)
                data["receipt"].pop("retry_at", None)
                row.error_code = None
                row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)
            if document_claim is not None:
                row.error_code = None
                data["active_claim"] = document_claim.hex
                row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)
            return row, None

    async def arm(self, operation: UUID, random_id: int | list[int],
                  *, media_floor: int | None = None, intro: bool = False) -> None:
        async with self.store.sessions.begin() as db:
            if media_floor is not None:
                # The installation may have been revoked during a long upload.
                await self.lock_binding(db)
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if (
                row is None or row.state != "running" or row.attempt_id is not None
                or min(_utc(row.expires_at), _utc(row.available_at)) <= utc_now()
            ):
                raise CommandRuntimeError("ru_text_approval_expired")
            row.attempt_id = operation
            data = self.meta(row)
            if media_floor is not None:
                receipt = data["receipt"]
                if intro != bool(receipt.get("sequence") and not receipt.get("intro_message_id")):
                    raise CommandRuntimeError("media_sequence_changed")
                data.pop("safe_retry", None)
                data["after_id"] = media_floor
                data["armed_at"] = utc_now().isoformat()
            if isinstance(random_id, list):
                for element, key in zip(data["elements"], random_id, strict=True):
                    element["random_id"] = key
            else:
                data["random_id"] = random_id
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)

    async def confirm_intro(self, operation: UUID, message_id: int) -> None:
        """Only verified text can move a packet to the not-yet-dispatched album step."""
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None or row.state != "running" or row.attempt_id != operation:
                raise CommandRuntimeError("media_sequence_changed")
            data = self.meta(row)
            receipt = data["receipt"]
            if (not receipt.get("sequence") or receipt.get("intro_message_id")
                    or message_id <= data["after_id"]):
                raise CommandRuntimeError("media_sequence_changed")
            receipt["intro_message_id"] = message_id
            data["safe_retry"] = True
            row.attempt_id = None
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)

    async def checkpoint(self, operation: UUID, message_id: int | dict[int, int]) -> None:
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None or row.state not in {"running", "unknown"} or row.attempt_id is None:
                raise CommandRuntimeError("ru_text_operation_not_found")
            data = self.meta(row)
            if isinstance(message_id, dict):
                for element in data["elements"]:
                    identifier = message_id.get(element["random_id"])
                    if identifier is not None:
                        element["provider_message_id"] = identifier
            else:
                data["provider_message_id"] = message_id
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)

    async def checkpoint_media(self, operation: UUID, ids: list[int]) -> None:
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None or row.state not in {"running", "unknown"}:
                raise CommandRuntimeError("ru_text_operation_not_found")
            data = self.meta(row)
            data["receipt"]["telegram_acknowledged_ids"] = ids
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, data)

    async def result(self, operation: UUID, *, inspect_peer: bool = False) -> dict[str, Any]:
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None:
                raise CommandRuntimeError("ru_text_operation_not_found")
            now = utc_now()
            self.expire(row, now)
            receipt = self.public(row)
            if (inspect_peer and self.result_routes and row.attempt_id is None
                    and row.state in {"prepared", "expired"}):
                # Old versions rolled back a refused claim. Report the *current*
                # fence separately, never invent a historical failure or arm a send.
                keys = legacy_text_peer_keys(row.peer_key)
                rows = await db.scalars(text_fence_query(row.binding_id, keys, now))
                blocked = self.blocking_send(list(rows), keys, now)
                if blocked:
                    receipt.update(current_blocker=blocked, sent=False, retryable=False,
                                   delivery_status="not_sent")
            return receipt

    @staticmethod
    def expire(row: RuntimeOperationRow, now: datetime) -> None:
        if row.state == "prepared" and _utc(row.expires_at) <= now:
            row.state, row.error_code = "expired", "ru_text_approval_expired"
        elif row.state == "running" and _utc(row.available_at) <= now:
            if row.attempt_id is None:
                row.state, row.error_code = "rejected", "ru_text_dispatch_interrupted"
            else:
                row.state, row.error_code = "unknown", "ru_text_delivery_unknown"

    async def settle(
        self, operation: UUID, *, state: str, code: str | None = None,
        telegram_id: int | None = None, sent_at: datetime | None = None,
        wait_code: str | None = None, wait_seconds: int | None = None,
        forward_confirmed: dict[int, datetime] | None = None, message_ref: str | None = None,
        link_status: str | None = None,
        diagnostic: dict[str, Any] | None = None, safe_retry: bool = False,
        media_ids: list[int] | None = None, button_outcome: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self.store.sessions.begin() as db:
            row = await db.scalar(
                self.scope_query().where(RuntimeOperationRow.id == operation).with_for_update()
            )
            if row is None:
                raise CommandRuntimeError("ru_text_operation_not_found")
            if row.state not in {"running", "unknown"}:
                return self.public(row)
            metadata = self.meta(row)
            receipt = metadata["receipt"]
            if receipt.get("action") == "media":
                if diagnostic is not None:
                    receipt["diagnostic"] = diagnostic
                    metadata["safe_retry"] = safe_retry and row.attempt_id is None
                if state == "succeeded":
                    receipt.pop("diagnostic", None)
                    metadata.pop("safe_retry", None)
                    if media_ids:
                        receipt["telegram_acknowledged_ids"] = media_ids
            if button_outcome is not None and receipt.get("action") == "bot_button":
                receipt["button_outcome"] = button_outcome
            if link_status is not None:
                receipt["link_check_status"] = link_status
                # state is the existing Telegram receipt, never the web outcome.
                receipt["login_verified"] = link_status == "verified"
            now = utc_now()
            if row.state == "unknown" and (sent_at is not None or forward_confirmed is not None):
                if (
                    row.error_code in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE}
                    and _utc(row.available_at) > now
                ):
                    return self.public(row)
            if forward_confirmed is not None:
                for element in metadata["elements"]:
                    confirmed = forward_confirmed.get(element.get("provider_message_id"))
                    if confirmed is not None:
                        element["confirmed_at"] = confirmed.isoformat()
                if all(element.get("confirmed_at") for element in metadata["elements"]):
                    identifiers = [
                        element["provider_message_id"] for element in metadata["elements"]
                    ]
                    if identifiers == sorted(identifiers):
                        state, code = "succeeded", None
                        row.telegram_sent_at = max(
                            datetime.fromisoformat(element["confirmed_at"])
                            for element in metadata["elements"]
                        )
                        row.receipt_ref = f"telegram_{identifiers[0]}"
                        wait_code = wait_seconds = None
                    else:
                        state, code = "unknown", "ru_forward_order_unconfirmed"
            if telegram_id is not None:
                metadata["provider_message_id"] = telegram_id
            if sent_at is not None and telegram_id is not None:
                row.telegram_sent_at = sent_at
                row.receipt_ref = f"telegram_{telegram_id}"
                if message_ref is not None:
                    receipt["message_ref"] = message_ref
                receipt.update(
                    telegram_message_ids=receipt.get("telegram_acknowledged_ids", [telegram_id]),
                    telegram_sent_at=sent_at.isoformat(),
                )
            previous_deadline = _utc(row.available_at)
            row.available_at = now if safe_retry else now + _SEND_INTERVAL
            if state == "succeeded":
                receipt.pop("retry_at", None)
                receipt.pop("delivery_error", None)
            if wait_seconds is not None and wait_code in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE}:
                row.available_at = now + timedelta(seconds=max(1, wait_seconds))
                if row.error_code in {RU_TEXT_FLOOD_WAIT, RU_TEXT_SLOW_MODE}:
                    row.available_at = max(previous_deadline, row.available_at)
                receipt["retry_at"] = row.available_at.isoformat()
                if state == "unknown":
                    # A readback wait follows a possibly successful send.
                    receipt["delivery_error"] = code
                code = wait_code
            row.state, row.error_code = state, code
            row.payload_ciphertext = self.store._cipher.seal(self.store.scope, operation, metadata)
            return self.public(row)
