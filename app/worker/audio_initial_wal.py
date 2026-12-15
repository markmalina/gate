"""Operator-only, finite pre-backup cleanup with a fresh volume sample per transaction."""

from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.config import Settings
from app.infrastructure.audio_original import (
    Originals,
    UnsafeOriginal,
    digest,
    original_bytes,
    source,
)
from app.models.domain import PhoneCallRecording
from app.models.watch_voice import WatchVoiceNote
from app.worker.audio_initial import InitialApproval
from app.worker.audio_retention import (
    MIB,
    Batch,
    Factory,
    Item,
    Permit,
    apply_one,
    fingerprint,
)

SEGMENT = 16 * MIB
TAIL = 12 * MIB
DISK_MIN = 136 * MIB
DISK_NORMAL = 144 * MIB


def contiguous_bytes(current: str, offset: int, files: Iterable[tuple[str, int]]) -> int:
    """Only count complete, consecutive segments on the current timeline."""
    if len(current) != 24 or not 0 <= offset <= SEGMENT:
        raise UnsafeOriginal("wal_position")
    available = {name for name, size in files if size == SEGMENT}
    timeline = current[:8]
    log = int(current[8:16], 16)
    segment = int(current[16:], 16)
    if segment >= 256 or current not in available:
        raise UnsafeOriginal("wal_position")
    total = SEGMENT - offset
    for _ in range(4):
        log, segment = divmod(log * 256 + segment + 1, 256)
        if f"{timeline}{log:08X}{segment:08X}" not in available:
            break
        total += SEGMENT
    return total


def required_wal(size: int) -> int:
    # Allow for full page images, TOAST overhead and unrelated writes.
    return TAIL + 4 * MIB + (3 * size + 1) // 2


def extra_wal(free_bytes: int) -> int:
    # Keep a separate WAL cushion at both checks. Never add WAL bytes to df.
    if free_bytes < DISK_MIN:
        raise UnsafeOriginal("reserve_unconfirmed")
    return 8 * MIB if free_bytes < DISK_NORMAL else 0


class VolumeSample(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    measured_at: AwareDatetime
    free_bytes: int = Field(ge=DISK_MIN)
    lsn: str = Field(pattern=r"^[0-9A-F]{1,8}/[0-9A-F]{1,8}$")


class _MeteredPermit(Permit):
    """Only constructed after independent initial approval. Never parsed by the poller."""

    async def guard(self, session: AsyncSession) -> None:
        await self._check(session, written=False)

    async def after_write(self, session: AsyncSession) -> None:
        await self._check(session, written=True)

    async def _check(self, session: AsyncSession, *, written: bool) -> None:
        extra = extra_wal(self.free_bytes)
        if (
            self.batch.restore_comment_988 is not None
            or len(self.batch.items) != 1
            or self.batch.items[0].kind not in ("call", "watch")
        ):
            raise UnsafeOriginal("reserve_unconfirmed")
        # pg_stat_activity is cached within a transaction. Recheck after flush.
        await session.execute(text("SELECT pg_stat_clear_snapshot()"))
        row = (
            await session.execute(
                text("""
            WITH pos AS MATERIALIZED (SELECT pg_current_wal_insert_lsn() AS lsn)
            SELECT pg_size_bytes(current_setting('wal_segment_size')),
                   pg_wal_lsn_diff(pos.lsn, CAST(CAST(:start AS text) AS pg_lsn)),
                   w.file_name, w.file_offset, clock_timestamp(),
                   EXISTS (SELECT FROM pg_stat_progress_basebackup)
                   OR EXISTS (SELECT FROM pg_stat_progress_vacuum)
                   OR EXISTS (SELECT FROM pg_stat_progress_cluster)
                   OR EXISTS (SELECT FROM pg_stat_progress_create_index),
                   EXISTS (SELECT FROM pg_stat_activity WHERE pid <> pg_backend_pid()
                           AND backend_xid IS NOT NULL)
            FROM pos, LATERAL pg_walfile_name_offset(pos.lsn) AS w
        """),
                {"start": self.lsn},
            )
        ).one()
        segment, delta, name, offset, now, busy, writer = row
        if (
            segment != SEGMENT
            or busy
            or (extra and writer)
            or not timedelta() <= now - self.measured_at <= timedelta(seconds=20 if extra else 45)
        ):
            raise UnsafeOriginal("reserve_unconfirmed")
        needed = required_wal(self.batch.items[0].size)
        limit = needed - TAIL if written else (2 if extra else 4) * MIB
        if delta is None or not 0 <= delta < limit:
            raise UnsafeOriginal("wal_stop")
        files = await session.execute(text("SELECT name, size FROM pg_ls_waldir()"))
        capacity = contiguous_bytes(name, offset, ((r.name, r.size) for r in files))
        if capacity < (TAIL if written else needed) + extra:
            raise UnsafeOriginal("wal_capacity")


def one_plan(item: Item) -> Batch:
    return Batch(items=(item,), restore_comment_988=None)


def plan_hash(item: Item) -> str:
    return digest(one_plan(item).model_dump_json().encode())


class ReviewedSeries(BaseModel):
    """The operator supplies the independently reviewed hash, count and byte ceiling."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    without_backup: Literal["989-before-988"]
    approved: str = Field(pattern=r"^[a-f0-9]{64}$")
    records: int = Field(ge=1, le=300)
    total_bytes: int = Field(gt=0, le=2 * 1024 * MIB)
    items: tuple[Item, ...] = Field(min_length=1, max_length=300)

    def verify(self) -> None:
        if (
            len(self.items) != self.records
            or len({(i.kind, i.id) for i in self.items}) != self.records
            or any(i.kind not in ("call", "watch") or i.parent_digest for i in self.items)
            or sum(i.size for i in self.items) != self.total_bytes
            or digest("".join(map(plan_hash, self.items)).encode()) != self.approved
        ):
            raise UnsafeOriginal("different_series")


async def apply_series(
    factory: Factory,
    settings: Settings,
    store: Originals,
    series: ReviewedSeries,
    sample: Callable[[int], Awaitable[VolumeSample]],
) -> int:
    """Run in the protected operator session. Stop on the first failure or unknown outcome."""
    series.verify()
    if (
        settings.gate_audio_retention_poll
        or settings.gate_audio_retention_permit.get_secret_value()
    ):
        raise UnsafeOriginal("regular_worker_configured")
    total = 0
    last: datetime | None = None
    for item in series.items:
        approved = plan_hash(item)
        async with factory() as preflight:
            await preflight.execute(text("SET TRANSACTION READ ONLY"))
            await preflight.execute(text("SET LOCAL statement_timeout='5s'"))
            candidate: WatchVoiceNote | PhoneCallRecording | None
            if item.kind == "watch":
                candidate = await preflight.scalar(
                    select(WatchVoiceNote)
                    .options(defer(WatchVoiceNote.data))
                    .where(WatchVoiceNote.id == str(item.id))
                )
            else:
                candidate = await preflight.scalar(
                    select(PhoneCallRecording)
                    .options(defer(PhoneCallRecording.data))
                    .where(PhoneCallRecording.id == item.id)
                )
            if candidate is None or fingerprint(candidate, settings) != item.fingerprint:
                raise UnsafeOriginal("changed_after_review")
            ref = source(candidate)
            if (
                ref is None
                or not ref.source_path
                or (ref.file_id, ref.revision) != (item.file_id, item.revision)
            ):
                raise UnsafeOriginal("different_source")
        measure = await sample(required_wal(item.size))
        if last is not None and measure.measured_at <= last:
            raise UnsafeOriginal("old_meter")
        last = measure.measured_at
        auth = InitialApproval(
            approved=approved,
            records=1,
            total_bytes=item.size,
            without_backup=series.without_backup,
            measured_at=measure.measured_at,
            free_bytes=measure.free_bytes,
            lsn=measure.lsn,
        )
        permit = _MeteredPermit.model_validate(auth.permit(one_plan(item)).model_dump())
        n = await apply_one(factory, settings, store, permit, approved, "", initial=True)
        async with factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            row: WatchVoiceNote | PhoneCallRecording | None
            if item.kind == "watch":
                row = await session.get(WatchVoiceNote, str(item.id))
            else:
                row = await session.get(PhoneCallRecording, item.id)
            if row is None or row.data is not None:
                raise UnsafeOriginal("missing_receipt")
            receipt = row.original_receipt or {}
            if (
                receipt.get("batch") != approved
                or receipt.get("initial_without_backup") != "989"
                or receipt.get("file_id") != item.file_id
                or receipt.get("revision") != item.revision
                or receipt.get("parent_digest") != item.parent_digest
                or row.size_bytes != item.size
                or fingerprint(row, settings) != item.fingerprint
            ):
                raise UnsafeOriginal("changed_receipt")
        # Also recheck the read path after a restart with an uncertain prior commit.
        data = await original_bytes(row, settings)
        if not data or len(data) != item.size or digest(data) != row.sha256:
            raise UnsafeOriginal("readback")
        del data
        total += n
    return total
