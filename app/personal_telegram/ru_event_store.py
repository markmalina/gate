"""RU subscription and outbox state. Message identity is stable across retries and restarts."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from cryptography.fernet import Fernet
from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    select,
    update,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import (
    LeaseToken,
    PersonalRuntimeBase,
    RuntimeBindingRow,
    SqlCommandStore,
    _utc,
)
from app.personal_telegram.ru_event_webhook import CallbackError, event_json, signing_key
from app.personal_telegram.ru_history import HistoryItem

EVENT_NAME = "telegram.ru.incoming"
EVENT_BRIDGE_PATH = "/internal/personal-ru/mcp-events"
RETRY_DELAYS = (5, 30, 120)
MAX_SUBSCRIPTIONS = 8
LOG = logging.getLogger(__name__)


class SubscriptionRow(PersonalRuntimeBase):
    __tablename__ = "personal_ru_event_subscriptions"

    id: Mapped[str] = mapped_column(String(72), primary_key=True)
    binding_id: Mapped[UUID] = mapped_column(ForeignKey(RuntimeBindingRow.id), index=True)
    namespace: Mapped[str] = mapped_column(String(128))
    credentials: Mapped[bytes] = mapped_column(LargeBinary)
    target: Mapped[bytes] = mapped_column(LargeBinary)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24))
    gap_detected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UpdateStateRow(PersonalRuntimeBase):
    __tablename__ = "personal_ru_event_update_states"

    binding_id: Mapped[UUID] = mapped_column(
        ForeignKey(RuntimeBindingRow.id),
        primary_key=True,
    )
    entity_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    pts: Mapped[int] = mapped_column(Integer)
    qts: Mapped[int] = mapped_column(Integer)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    seq: Mapped[int] = mapped_column(Integer)


class DeliveryRow(PersonalRuntimeBase):
    __tablename__ = "personal_ru_event_deliveries"

    subscription_id: Mapped[str] = mapped_column(
        ForeignKey(SubscriptionRow.id, ondelete="CASCADE"),
        primary_key=True,
    )
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    attempts: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24))
    body: Mapped[bytes | None] = mapped_column(LargeBinary)


@dataclass(frozen=True, slots=True, repr=False)
class Subscription:
    id: str
    target: list[Any]
    kinds: tuple[str, ...]
    detail: str
    position: int
    started_at: datetime
    start_position: int


def subscription_id(namespace: str, url: str, filters: dict[str, Any]) -> str:
    return "sub_" + hashlib.sha256(event_json([namespace, url, EVENT_NAME, filters])).hexdigest()


class EventStore:
    def __init__(
        self,
        store: SqlCommandStore,
        key: bytes,
        *,
        max_subscriptions: int = MAX_SUBSCRIPTIONS,
    ) -> None:
        self.store = store
        self.cipher = Fernet(key)
        self.max_subscriptions = max_subscriptions

    def _seal(self, data: Any) -> bytes:
        return self.cipher.encrypt(event_json(data))

    def _open(self, data: bytes) -> Any:
        return json.loads(self.cipher.decrypt(data))

    def _item(self, row: SubscriptionRow) -> Subscription:
        data = self._open(row.target)
        # Legacy subscriptions have no evidence authorizing a wider read.
        floor = data.get("start_position", row.position)
        if type(floor) is not int or not 0 <= floor <= row.position:
            raise CommandRuntimeError("ru_event_scope_denied")
        return Subscription(
            row.id,
            data["target"],
            tuple(data["kinds"]),
            data["detail"],
            row.position,
            _utc(row.started_at),
            floor,
        )

    async def check_schema(self) -> None:
        async with self.store.sessions() as session:
            for table in (SubscriptionRow, DeliveryRow, UpdateStateRow):
                await session.execute(select(table).limit(0))

    async def subscribe(
        self,
        key: str,
        *,
        namespace: str,
        target: list[Any],
        kinds: tuple[str, ...],
        detail: str,
        verified_at: datetime,
        position: int,
        expires_at: datetime,
        url: str,
        secret: str,
        authorization: str,
        token: LeaseToken,
    ) -> None:
        async with self.store.sessions.begin() as session:
            self.store._require_owner(await self.store._binding(session), token, utc_now())
            row = await session.get(SubscriptionRow, key, with_for_update=True)
            if row is not None and row.binding_id != self.store.scope.binding_id:
                raise CommandRuntimeError("ru_event_scope_denied")
            values = {"url": url, "secret": secret, "authorization": authorization}
            if row is not None and row.state == "active" and _utc(row.expires_at) > verified_at:
                previous = self._open(row.credentials)
                if previous["secret"] != secret:
                    values["previous_secret"] = previous["secret"]
                    values["rotation_until"] = (verified_at + timedelta(minutes=5)).isoformat()
                elif "previous_secret" in previous:
                    values["previous_secret"] = previous["previous_secret"]
                    values["rotation_until"] = previous["rotation_until"]
                row.credentials = self._seal(values)
                row.expires_at = expires_at
                return
            active = await session.scalars(
                select(SubscriptionRow.id)
                .where(
                    SubscriptionRow.binding_id == self.store.scope.binding_id,
                    SubscriptionRow.state == "active",
                    SubscriptionRow.expires_at > verified_at,
                )
                .limit(self.max_subscriptions)
            )
            if len(active.all()) >= self.max_subscriptions:
                raise CommandRuntimeError("ru_event_subscription_limit")
            if row is None:
                row = SubscriptionRow(
                    id=key, binding_id=self.store.scope.binding_id, namespace=namespace
                )
                session.add(row)
            row.credentials = self._seal(values)
            row.target = self._seal({
                "target": target, "kinds": kinds, "detail": detail, "start_position": position,
            })
            row.started_at, row.expires_at, row.position = verified_at, expires_at, position
            row.state, row.gap_detected_at = "active", None

    async def unsubscribe(self, key: str, namespace: str) -> None:
        async with self.store.sessions.begin() as session:
            row = await session.get(SubscriptionRow, key, with_for_update=True)
            if (
                row is not None
                and row.namespace == namespace
                and row.binding_id == self.store.scope.binding_id
            ):
                row.state = "stopped"
                row.credentials = b""
                await session.execute(
                    update(DeliveryRow)
                    .where(
                        DeliveryRow.subscription_id == key,
                        DeliveryRow.state == "pending",
                    )
                    .values(body=None, state="stopped")
                )

    async def active(self) -> list[Subscription]:
        async with self.store.sessions() as session:
            rows = await session.scalars(
                select(SubscriptionRow).where(
                    SubscriptionRow.binding_id == self.store.scope.binding_id,
                    SubscriptionRow.state == "active",
                    SubscriptionRow.expires_at > utc_now(),
                )
            )
            return [self._item(row) for row in rows]

    async def update_states(self, channels: set[int]) -> list[tuple[int, Any]]:
        from telethon.tl.types.updates import State  # type: ignore[import-untyped]

        async with self.store.sessions() as session:
            rows = await session.scalars(
                select(UpdateStateRow).where(
                    UpdateStateRow.binding_id == self.store.scope.binding_id,
                    UpdateStateRow.entity_id.in_(channels | {0}),
                )
            )
            return [
                (row.entity_id, State(row.pts, row.qts, _utc(row.date), row.seq, 0)) for row in rows
            ]

    async def save_update_state(self, token: LeaseToken, entity_id: int, state: Any) -> None:
        async with self.store.sessions.begin() as session:
            try:
                self.store._require_owner(await self.store._binding(session), token, utc_now())
            except CommandRuntimeError:
                # A superseded owner cannot advance a transport position, including at shutdown.
                return
            key = self.store.scope.binding_id, entity_id
            row = await session.get(UpdateStateRow, key)
            if row is None:
                row = UpdateStateRow(binding_id=key[0], entity_id=entity_id)
                session.add(row)
            row.pts, row.qts, row.seq = state.pts, state.qts, state.seq
            row.date = state.date if state.date.tzinfo else state.date.replace(tzinfo=UTC)

    async def record(
        self,
        token: LeaseToken,
        sub: Subscription,
        messages: list[HistoryItem],
        *,
        received_at: datetime,
        position: int | None = None,
        gap: bool = False,
    ) -> None:
        async with self.store.sessions.begin() as session:
            now = utc_now()
            self.store._require_owner(await self.store._binding(session), token, now)
            row = await session.get(SubscriptionRow, sub.id, with_for_update=True)
            if (
                row is None
                or row.state != "active"
                or _utc(row.expires_at) <= now
                or _utc(row.started_at) != sub.started_at
                or (position is None and received_at < sub.started_at)
            ):
                return
            # A history high-water mark is not proof of delivery. Use the
            # immutable subscription boundary and the durable delivery key.
            floor = self._item(row).start_position
            for message in messages:
                if (
                    message.message_id <= floor
                    or message.sent_at < sub.started_at.replace(microsecond=0)
                    or message.direction != "incoming"
                    or message.author == "ru"
                    or message.kind == "service"
                    or (sub.kinds and message.kind not in sub.kinds)
                ):
                    continue
                key = sub.id, message.message_id
                if await session.get(DeliveryRow, key) is not None:
                    continue
                data: dict[str, Any] = {
                    "message_ref": message.message_ref,
                    "message_id": message.message_id,
                    "chat": message.chat.label,
                    "kind": message.kind,
                    "author": message.author,
                }
                text = message.text or message.caption
                if sub.detail == "text" and text and not message.protected:
                    data["text"] = text[:1024]
                event_id = "evt_" + hashlib.sha256(event_json(key)).hexdigest()
                payload = {
                    "eventId": event_id,
                    "name": EVENT_NAME,
                    "timestamp": message.sent_at.isoformat(),
                    "data": data,
                    "cursor": None,
                }
                session.add(
                    DeliveryRow(
                        subscription_id=sub.id,
                        message_id=message.message_id,
                        received_at=received_at,
                        recorded_at=now,
                        next_attempt_at=now,
                        attempts=0,
                        state="pending",
                        body=self.cipher.encrypt(event_json(payload)),
                    )
                )
            if position is not None and position > row.position:
                # Preserve a legacy floor before the first forward step.
                if floor == row.position:
                    data = self._open(row.target)
                    if "start_position" not in data:
                        row.target = self._seal({**data, "start_position": floor})
                row.position = position
            if gap and row.gap_detected_at is None:
                row.gap_detected_at = now
                LOG.warning("RU event recovery page limit or access gap")

    async def deliver_one(
        self,
        *,
        authorized: Callable[[str, str, Subscription], Awaitable[bool]],
        post: Callable[
            [str, str, str, bytes, tuple[bytes, ...]], Awaitable[tuple[int, bytes, str | None]]
        ],
    ) -> bool:
        now = utc_now()
        eligible = (
            select(DeliveryRow, SubscriptionRow)
            .join(
                SubscriptionRow,
                SubscriptionRow.id == DeliveryRow.subscription_id,
            )
            .where(
                SubscriptionRow.binding_id == self.store.scope.binding_id,
                SubscriptionRow.state == "active",
                SubscriptionRow.expires_at > now,
                DeliveryRow.state == "pending",
                DeliveryRow.next_attempt_at <= now,
                DeliveryRow.recorded_at >= SubscriptionRow.started_at,
            )
        )
        async with self.store.sessions() as session:
            pair = (
                await session.execute(
                    eligible.order_by(
                        DeliveryRow.next_attempt_at,
                    ).limit(1)
                )
            ).first()
            if pair is None:
                return False
            delivery, subscription = pair
            key = delivery.subscription_id, delivery.message_id
            snapshot = subscription.credentials
            credentials = self._open(snapshot)
            scope = self._item(subscription)
            namespace = subscription.namespace

        permitted = await authorized(credentials["authorization"], namespace, scope)
        async with self.store.sessions.begin() as session:
            pair = (
                await session.execute(
                    eligible.where(
                        DeliveryRow.subscription_id == key[0],
                        DeliveryRow.message_id == key[1],
                    ).with_for_update(of=(SubscriptionRow, DeliveryRow), skip_locked=True)
                )
            ).first()
            if pair is None:
                return False
            delivery, subscription = pair
            if snapshot != subscription.credentials or _utc(subscription.expires_at) <= utc_now():
                return False
            if not permitted:
                subscription.state = "revoked"
                subscription.credentials = b""
                delivery.body = None
                delivery.state = "revoked"
                return True
            assert delivery.body is not None
            body = self.cipher.decrypt(delivery.body)
            event_id = json.loads(body)["eventId"]
            keys: tuple[bytes, ...] = (signing_key(credentials["secret"]),)
            if (
                "rotation_until" in credentials
                and datetime.fromisoformat(credentials["rotation_until"]) > now
            ):
                keys += (signing_key(credentials["previous_secret"]),)
            try:
                status, _, retry_after = await post(
                    credentials["url"],
                    subscription.id,
                    event_id,
                    body,
                    keys,
                )
            except CallbackError:
                status, retry_after = 503, None
            delivery.attempts += 1
            if 200 <= status < 300:
                delivery.state = "delivered"
                delivery.completed_at = utc_now()
            elif status == 410:
                subscription.state = "stopped"
                subscription.credentials = b""
                delivery.state = "gone"
            elif (status in (408, 429) or 500 <= status < 600) and (
                delivery.attempts <= len(RETRY_DELAYS)
            ):
                delay = RETRY_DELAYS[delivery.attempts - 1]
                if retry_after and retry_after.isascii() and retry_after.isdigit():
                    delay = max(delay, min(300, int(retry_after[:5])))
                delivery.next_attempt_at = utc_now() + timedelta(seconds=delay)
            else:
                delivery.state = "too_large" if status == 413 else "failed"
            if delivery.state != "pending":
                delivery.body = None
            return True
