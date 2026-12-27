"""E2 dry-run only. No permits, uploads, polling, writes or full-account lookup."""

from datetime import datetime, timedelta

import httpx
from sqlalchemy import text

from app.core.config import Settings
from app.infrastructure.audio_original import (
    Archive,
    Original,
    Originals,
    UnsafeOriginal,
    check_bytes,
    source,
)
from app.worker.audio_retention import Factory, Item, eligible, snapshot


def past_boundary(row: Archive, settings: Settings, now: datetime) -> bool:
    """The proposed strict boundary is independent of historical grant semantics."""
    saved, transcribed = row.text_saved_at, row.transcribed_at
    if not saved or not transcribed or not row.received_at:
        return False
    if any(t.utcoffset() is None for t in (now, saved, transcribed, row.received_at)):
        return False
    return (
        min(saved, transcribed) >= row.received_at
        and now - max(saved, transcribed) > timedelta(days=7)
        and eligible(row, settings, now)
    )


async def preview_candidate(
    factory: Factory,
    settings: Settings,
    store: Originals,
    restored_item: Item,
    *,
    now: datetime,
    on_hold: bool | None,
) -> bool:
    """Inspect one independently restored, trusted binding. Never issue an approval."""
    if on_hold is not False:
        return False

    async def current() -> tuple[Original, str]:
        async with factory() as session:
            await session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            row, covered = await snapshot(session, settings, restored_item)
            if (
                covered.fingerprint != restored_item.fingerprint
                or covered.size != restored_item.size
                or not past_boundary(row, settings, now)
            ):
                raise UnsafeOriginal("unverified_candidate")
            ref = source(row)
            if ref is None and restored_item.kind == "voice" and not restored_item.parent_digest:
                ref = Original(restored_item.file_id, restored_item.revision)
            if not ref or (ref.file_id, ref.revision) != (
                restored_item.file_id, restored_item.revision,
            ):
                raise UnsafeOriginal("different_source")
            return ref, row.sha256

    # Release the DB session before the download. Never follow a newer revision.
    # A missing or ambiguous external response cannot produce a positive result.
    try:
        ref, sha = await current()
        size, pin = restored_item.size, restored_item.parent_digest
        data = await store.read(ref, size, sha, pin)
        check_bytes(data, size, sha)
        await store.confirm(ref, size, pin)
        return (ref, sha) == await current()
    except (UnsafeOriginal, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return False
