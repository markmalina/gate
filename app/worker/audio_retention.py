"""One exact, independently covered batch at a time. Never schedule an open-ended delete."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.infrastructure.audio_original import (
    Archive,
    Original,
    Originals,
    UnsafeOriginal,
    check_bytes,
    digest,
    source,
)
from app.models.billing import BillingBudgetReservationModel as Reservation
from app.models.domain import (
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    PhoneCallRecording,
    TelegramOutboxEvent,
    TelegramReceipt,
    TelegramVoiceArchive,
)
from app.models.watch_voice import (
    WatchEarlyCard,
    WatchVoiceNote,
    WatchVoicePostPaymentClaim,
    WatchVoiceRecoveryClaim,
    WatchWorkText,
)

Factory = async_sessionmaker[AsyncSession]
Kind = Literal["call", "watch", "voice"]
MIB = 1024 * 1024
logger = logging.getLogger(__name__)


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Kind
    id: UUID


class Covered(Selection):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0, le=32 * MIB)


class Item(Covered):
    parent_digest: str = Field(default="", pattern=r"^([a-f0-9]{64})?$")
    file_id: str = Field(pattern=r"^id:[a-zA-Z0-9_-]+$")
    revision: str = Field(pattern=r"^[a-zA-Z0-9]+$")


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    restore_comment_988: int | None = Field(gt=0)
    items: tuple[Item, ...] = Field(min_length=1, max_length=5)

    def verify(self, approved: str, restored: str, *, initial: bool = False) -> None:
        if len({(i.kind, i.id) for i in self.items}) != len(self.items):
            raise UnsafeOriginal("duplicate_item")
        if sum(i.size for i in self.items) > 32 * MIB:
            raise UnsafeOriginal("batch_size")
        if digest(self.model_dump_json().encode()) != approved:
            raise UnsafeOriginal("missing_approval_or_restore")
        if initial:
            # Only the interactive initial CLI can use the owner's one-time decision.
            # Null is part of the signed-off proposal. Never accept this in the poller.
            if (
                self.restore_comment_988 is not None
                or restored
                or any(item.kind == "voice" for item in self.items)
            ):
                raise UnsafeOriginal("invalid_initial_batch")
            return
        expected = coverage(
            [
                Covered(**i.model_dump(exclude={"file_id", "revision", "parent_digest"}))
                for i in self.items
            ]
        )
        if self.restore_comment_988 is None or expected != restored:
            raise UnsafeOriginal("missing_approval_or_restore")


def coverage(items: list[Covered]) -> str:
    return digest(json.dumps([i.model_dump(mode="json") for i in items], sort_keys=True).encode())


class Permit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    batch: Batch
    measured_at: AwareDatetime
    free_bytes: int = Field(gt=0)
    # Live WAL insert position at the same time as the filesystem measurement.
    lsn: str = Field(pattern=r"^[0-9A-F]{1,8}/[0-9A-F]{1,8}$")

    async def after_write(self, session: AsyncSession) -> None:
        await self.guard(session)

    async def guard(self, session: AsyncSession) -> None:
        age = datetime.now(UTC) - self.measured_at
        # Keep a 128 MiB floor and headroom for the next 16 MiB WAL segment.
        # With less than the normal reserve allow only one tiny, freshly
        # measured transaction, never the ordinary batch or a stale restart.
        small = self.free_bytes < 256 * MIB
        if not timedelta() <= age <= timedelta(seconds=120 if small else 600):
            raise UnsafeOriginal("reserve_unconfirmed")
        if small and (
            self.free_bytes < 144 * MIB
            or len(self.batch.items) != 1
            or self.batch.items[0].size > MIB
            or await session.scalar(
                text("SELECT pg_size_bytes(current_setting('wal_segment_size'))")
            )
            != 16 * MIB
        ):
            raise UnsafeOriginal("reserve_unconfirmed")
        delta = await session.scalar(
            text(
                "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), "
                "CAST(CAST(:start AS text) AS pg_lsn))"
            ),
            {"start": self.lsn},
        )
        if delta is None or not 0 <= delta < (4 if small else 64) * MIB:
            raise UnsafeOriginal("wal_stop")


def eligible(row: Archive, settings: Settings, now: datetime) -> bool:
    if not settings.gate_workspace_id or not settings.dropbox_call_account_id:
        return False
    if row.transcription_stopped_at or row.transcription_stop_reason or row.original_receipt:
        return False
    if not row.data or not row.transcribed_at or not row.received_at:
        return False
    saved = row.text_saved_at
    if isinstance(row, TelegramVoiceArchive):
        # Historic receipt/claim timestamps cannot prove completion.
        if not saved or row.account_id not in {
            TELEGRAM_MARK_BY_ACCOUNT_ID,
            TELEGRAM_MARK_RU_ACCOUNT_ID,
        }:
            return False
    elif row.workspace_key != settings.gate_workspace_id:
        return False
    completed = max(saved or row.transcribed_at, row.transcribed_at)
    if (
        completed > now - timedelta(hours=168)
        or completed < row.received_at
        or (row.recognition_started_at and row.recognition_started_at > completed)
        or (row.transcription_queued_at and row.transcription_queued_at > completed)
    ):
        return False
    if isinstance(row, WatchVoiceNote):
        return bool(
            row.account_id == settings.dropbox_call_account_id
            and row.transcription_state == "transcribed"
            and (row.transcript or "").strip()
            and row.delivery_state == "delivered"
            and row.delivered_at
            and completed <= row.delivered_at <= now
            and not row.last_error
        )
    if isinstance(row, PhoneCallRecording) and (
        row.source_account_id != settings.dropbox_call_account_id
        or row.source_kind != "phone_call_dropbox"
    ):
        return False
    return bool(
        row.project_id == UNCLASSIFIED_PROJECT_ID
        and row.transcription_status == "transcribed"
        and row.transcription_reason_code == "telegram_voice_transcribed"
        and (row.transcript_text or "").strip()
        and row.summary_status == "summarized"
        and row.summarized_at
        and row.summarized_at <= now
        and (row.summary_text or "").strip()
    )


async def dependencies(session: AsyncSession, row: Archive, lock: bool) -> None:
    reservations = select(Reservation).where(
        Reservation.operation == "transcription",
        Reservation.reservation_key.contains(str(row.id)),
    )
    if isinstance(row, TelegramVoiceArchive):
        receipt = await session.get(TelegramReceipt, row.receipt_id, with_for_update=lock)
        query = select(TelegramOutboxEvent).where(TelegramOutboxEvent.receipt_id == row.receipt_id)
        event = await session.scalar(query.with_for_update() if lock else query)
        if (
            not receipt
            or receipt.status != "processed"
            or not receipt.processed_at
            or receipt.update_id != row.telegram_update_id
            or receipt.next_attempt_at
            or not event
            or event.status != "delivered"
            or not event.delivered_at
            or event.locked_at
            or event.last_error_code
            or receipt.last_error_code
        ):
            raise UnsafeOriginal("telegram_incomplete")
        reservations = select(Reservation).where(
            Reservation.operation == "transcription",
            Reservation.reservation_key.contains(str(row.id))
            | Reservation.reservation_key.endswith(
                f":{row.telegram_update_id}:{row.telegram_message_id}"
            ),
        )
    if isinstance(row, WatchVoiceNote):
        card = await session.get(WatchEarlyCard, row.id, with_for_update=lock)
        if (row.mark_publish_version or row.webhook_archived) and not card:
            raise UnsafeOriginal("missing_card")
        if card and (
            card.state != "saved"
            or card.workspace_key != row.workspace_key
            or card.account_id != row.account_id
            or card.file_id != row.file_id
            or card.revision != row.revision
            or card.mark_pending_part is not None
            or card.mark_pending_digest
            or card.mark_update_error
            or card.mark_update_blocked
            or card.mark_update_retry_at
            or card.archive_retry_at
            or card.archive_input
            or card.mark_published_version != row.mark_publish_version
        ):
            raise UnsafeOriginal("publication_incomplete")
        if (
            await session.get(WatchVoiceRecoveryClaim, row.id, with_for_update=lock) is not None
            or await session.get(WatchVoicePostPaymentClaim, row.id, with_for_update=lock)
            is not None
            or await session.get(WatchWorkText, row.id, with_for_update=lock) is not None
        ):
            raise UnsafeOriginal("separate_review")
    claims = await session.scalars(reservations.with_for_update() if lock else reservations)
    if any(claim.state not in {"settled", "released"} for claim in claims):
        raise UnsafeOriginal("unsettled")


async def snapshot(
    session: AsyncSession, settings: Settings, key: Selection, *, lock: bool = False
) -> tuple[Archive, Covered]:
    row: Archive | None
    if key.kind == "watch":
        row = await session.get(WatchVoiceNote, str(key.id), with_for_update=lock)
    elif key.kind == "call":
        row = await session.get(PhoneCallRecording, key.id, with_for_update=lock)
    else:
        row = await session.get(TelegramVoiceArchive, key.id, with_for_update=lock)
    if row is None or not eligible(row, settings, datetime.now(UTC)) or row.data is None:
        raise UnsafeOriginal("ineligible")
    await dependencies(session, row, lock)
    check_bytes(row.data, row.size_bytes, row.sha256)
    return row, Covered(
        kind=key.kind, id=key.id, size=row.size_bytes, fingerprint=fingerprint(row, settings)
    )


def fingerprint(row: Archive, settings: Settings) -> str:
    # The receipt is absent at selection. Normalize it to compare the same fields after commit.
    values = {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name != "data"}
    values["original_receipt"] = None
    values["workspace"] = settings.gate_workspace_id
    values["dropbox"] = settings.dropbox_call_account_id
    raw = json.dumps(values, sort_keys=True, default=str).encode()
    return digest(raw)


async def prepare(
    factory: Factory,
    settings: Settings,
    store: Originals,
    key: Covered,
    *,
    import_missing: bool = False,
) -> Item:
    async with factory() as session:
        row, actual = await snapshot(session, settings, key)
        if key != actual or not row.data:
            raise UnsafeOriginal("outside_restore")
        ref = source(row)
        data = row.data
        sha = row.sha256
    pin = ""
    if ref is None:
        ref = await store.locate(data, upload=import_missing)
    else:
        pin = await store.bind(ref, key.size)
    # Existing Calls/Watch IDs never fall back to another revision or path.
    await store.read(ref, key.size, sha, pin)
    await store.confirm(ref, key.size, pin)
    return Item(**key.model_dump(), file_id=ref.file_id, revision=ref.revision, parent_digest=pin)


async def apply_one(
    factory: Factory,
    settings: Settings,
    store: Originals,
    permit: Permit,
    approved: str,
    restored: str,
    *,
    initial: bool = False,
) -> int:
    permit.batch.verify(approved, restored, initial=initial)
    for item in permit.batch.items:
        model: type[Archive] = (
            PhoneCallRecording
            if item.kind == "call"
            else WatchVoiceNote
            if item.kind == "watch"
            else TelegramVoiceArchive
        )
        async with factory() as session:
            await permit.guard(session)
            prior = await session.scalar(
                select(model.original_receipt).where(
                    model.id == (str(item.id) if item.kind == "watch" else item.id)
                )
            )
            if prior and prior.get("batch") == approved:
                continue
            row, covered = await snapshot(session, settings, item)
            if covered.fingerprint != item.fingerprint or covered.size != item.size:
                raise UnsafeOriginal("changed_after_review")
            sha = row.sha256
            ref = source(row) or Original(item.file_id, item.revision)
            if (ref.file_id, ref.revision) != (item.file_id, item.revision):
                raise UnsafeOriginal("different_source")
        # No network wait under a database lock.
        await store.read(ref, item.size, sha, item.parent_digest)
        await store.confirm(ref, item.size, item.parent_digest)
        async with factory.begin() as session:
            await session.execute(text("SET LOCAL lock_timeout='500ms'"))
            await session.execute(text("SET LOCAL statement_timeout='5s'"))
            if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(989,1)")):
                raise UnsafeOriginal("concurrent_retention")
            row, current = await snapshot(session, settings, item, lock=True)
            if current != covered:
                raise UnsafeOriginal("concurrent_change")
            await permit.guard(session)
            row.original_receipt = {
                "file_id": ref.file_id,
                "parent_digest": item.parent_digest,
                "revision": ref.revision,
                "row": str(row.id),
                "account": settings.dropbox_call_account_id,
                "workspace": settings.gate_workspace_id,
                "sha256": sha,
                "batch": approved,
                **(
                    {"initial_without_backup": "989"}
                    if initial
                    else {
                        "coverage": restored,
                        "restore_988": str(permit.batch.restore_comment_988),
                    }
                ),
                "verified_at": datetime.now(UTC).isoformat(),
            }
            row.data = None
            await session.flush()
            await permit.after_write(session)
        return item.size
    return 0


async def process_approved_batch(settings: Settings, factory: Factory) -> None:
    """Drain this permit only. A restart consults committed receipts before any write."""
    try:
        approved = settings.gate_audio_approved_digest
        restored = settings.gate_audio_restored_digest
        permit = Permit.model_validate_json(settings.gate_audio_retention_permit.get_secret_value())
        permit.batch.verify(approved, restored)
        async with factory() as session:
            await permit.guard(session)
        async with asyncio.timeout(540), httpx.AsyncClient(timeout=30) as http:
            store = await Originals.connect(settings, http)
            for _ in permit.batch.items:
                size = await apply_one(factory, settings, store, permit, approved, restored)
                if not size:
                    break
                logger.info("audio_retention committed_bytes=%s", size)
                await asyncio.sleep(5)
    except Exception as exc:
        # Keep identifiers, signed material and provider error bodies out of logs.
        logger.warning("audio_retention stopped=%s", type(exc).__name__)


# Only the trusted operators mount these files, read-only to Gate. Never read a
# permit from a public API, Dropbox or a user-controlled attachment directory.
INBOX = Path("/run/secrets/gate-audio-retention")


def read_grant(settings: Settings) -> Settings | None:
    if not (INBOX / "permit.json").is_file():
        return None
    permit = (INBOX / "permit.json").read_text(encoding="utf-8")
    if len(permit) > 16384:
        raise UnsafeOriginal("oversized_permit")
    return settings.model_copy(
        update={
            "gate_audio_retention_permit": SecretStr(permit),
            "gate_audio_restored_digest": (INBOX / "restore.sha256").read_text().strip(),
            "gate_audio_approved_digest": (INBOX / "approval.sha256").read_text().strip(),
        }
    )


async def retention_loop(settings: Settings, factory: Factory) -> None:
    """Poll for a new approved set, never retry a failed set on a timer."""
    last = ""
    while True:
        try:
            grant = await asyncio.to_thread(read_grant, settings)
            if grant:
                key = digest(grant.gate_audio_retention_permit.get_secret_value().encode())
                if key != last:
                    last = key
                    await process_approved_batch(grant, factory)
        except (OSError, ValueError, UnsafeOriginal):
            logger.warning("audio_retention invalid_inbox")
        await asyncio.sleep(60)
