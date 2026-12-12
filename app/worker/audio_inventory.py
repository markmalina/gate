"""Private operator CLI. No mode issues DELETE/UPDATE. Default is metadata only."""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from pydantic import TypeAdapter
from sqlalchemy import ColumnElement, func, select, text

from app.core.config import Settings, get_settings
from app.infrastructure.audio_original import Archive, Originals, UnsafeOriginal, digest, source
from app.infrastructure.database import database_runtime_lifespan
from app.models.domain import (
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    PhoneCallRecording,
    TelegramVoiceArchive,
)
from app.models.watch_voice import WatchVoiceNote
from app.worker.audio_retention import (
    MIB,
    Batch,
    Covered,
    Factory,
    Kind,
    Selection,
    coverage,
    prepare,
    snapshot,
)


async def inventory(factory: Factory) -> list[dict[str, Any]]:
    async with factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='5s'"))
        result = await session.execute(
            text("""
        WITH audio AS (
            SELECT 'call' AS src,transcription_status AS state, summary_status AS dependency,
                   greatest(transcribed_at,text_saved_at) AS saved, data IS NULL AS external,
                   octet_length(data) AS n, sha256 FROM phone_call_recordings
            UNION ALL
            SELECT 'watch',transcription_state,delivery_state,
                   greatest(transcribed_at,text_saved_at),data IS NULL,octet_length(data),sha256
            FROM watch_voice_notes
            UNION ALL
            SELECT 'voice',transcription_status,summary_status,text_saved_at,
                   data IS NULL,octet_length(data),sha256 FROM telegram_voice_archives
        )
        SELECT src,state,dependency,external,
               CASE WHEN state IS DISTINCT FROM 'transcribed' OR saved IS NULL THEN 'unknown'
                    WHEN saved <= now()-interval '168 hours' THEN '7+' ELSE 'young' END AS age,
               count(*) AS records, coalesce(sum(n),0) AS local_bytes,
               count(*)-count(distinct (sha256,n)) AS repeated_in_group
        FROM audio GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5
        """)
        )
        return [dict(row) for row in result.mappings()]


async def candidates(
    factory: Factory, settings: Settings, kind: Kind, *, pilot: bool
) -> list[Selection]:
    """Select a bounded next set from live data, never certify backup or approval."""
    if not settings.gate_workspace_id or not settings.dropbox_call_account_id:
        return []
    cap = MIB if pilot else 32 * MIB
    model: type[Archive]
    scope: tuple[ColumnElement[bool], ...]
    if kind == "watch":
        model = WatchVoiceNote
        scope = (
            model.workspace_key == settings.gate_workspace_id,
            model.account_id == settings.dropbox_call_account_id,
            model.transcription_state == "transcribed",
            model.delivery_state == "delivered",
        )
    else:
        model = PhoneCallRecording if kind == "call" else TelegramVoiceArchive
        scope = (
            model.project_id == UNCLASSIFIED_PROJECT_ID,
            model.transcription_status == "transcribed",
            model.summary_status == "summarized",
            model.transcription_reason_code == "telegram_voice_transcribed",
        )
        if kind == "voice":
            scope += (
                TelegramVoiceArchive.account_id.in_(
                    [TELEGRAM_MARK_BY_ACCOUNT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID]
                ),
                TelegramVoiceArchive.text_saved_at.is_not(None),
            )
        else:
            scope += (
                PhoneCallRecording.workspace_key == settings.gate_workspace_id,
                PhoneCallRecording.source_account_id == settings.dropbox_call_account_id,
            )
    saved = func.greatest(model.transcribed_at, model.text_saved_at)
    query = (
        select(model.id, model.size_bytes)
        .where(
            *scope,
            model.transcribed_at.is_not(None),
            saved <= datetime.now(UTC) - timedelta(hours=168),
            model.transcription_stop_reason.is_(None),
            model.transcription_stopped_at.is_(None),
            model.original_receipt.is_(None),
            model.size_bytes.between(1, cap),
            model.size_bytes == func.octet_length(model.data),
        )
        .order_by(model.size_bytes if pilot else saved, model.id)
        .limit(32)
    )
    result = []
    remaining = cap
    async with asyncio.timeout(30), factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='5s'"))
        for raw, size in (await session.execute(query)).all():
            if size > remaining:
                continue
            remaining -= size  # Bound reads even when every candidate fails verification.
            key = Selection(kind=kind, id=UUID(str(raw)))
            try:
                await snapshot(session, settings, key)
            except UnsafeOriginal:
                continue
            result.append(key)
            if pilot or len(result) == 5:
                break
    return result


async def preview_watch(factory: Factory, settings: Settings, store: Originals) -> dict[str, int]:
    """Check one small owner note. Never issue a permit or a restore assertion."""
    async with factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='5s'"))
        candidate = await session.scalar(
            text("""
            SELECT id FROM watch_voice_notes
            WHERE account_id=:account AND workspace_key=:workspace
              AND transcription_state='transcribed' AND delivery_state='delivered'
              AND transcription_stop_reason IS NULL AND transcription_stopped_at IS NULL
              AND greatest(transcribed_at,text_saved_at) <= now()-interval '168 hours'
              AND received_at <= transcribed_at AND delivered_at >= transcribed_at
              AND last_error IS NULL AND trim(transcript) <> ''
              AND NOT webhook_archived AND mark_publish_version=0
              AND original_receipt IS NULL AND size_bytes=octet_length(data)
              AND size_bytes BETWEEN 1 AND 1048576
            ORDER BY size_bytes,id LIMIT 1
            """),
            {"account": settings.dropbox_call_account_id, "workspace": settings.gate_workspace_id},
        )
        if candidate is None:
            return {"verified": 0, "bytes": 0, "approved": 0}
        key = Selection(kind="watch", id=UUID(candidate))
        _, covered = await snapshot(session, settings, key)
    item = await prepare(factory, settings, store, covered)
    return {"verified": 1, "bytes": item.size, "approved": 0}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        nargs="?",
        default="inventory",
        choices=(
            "inventory",
            "preview-watch",
            "candidates",
            "coverage",
            "plan",
            "import-voice",
            "protect-missing",
        ),
    )
    parser.add_argument("--source", choices=("watch", "call", "voice"))
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--restore-comment", type=int)
    parser.add_argument("--full-account-confirmed", action="store_true")
    args = parser.parse_args()
    if args.mode == "candidates" and not args.source:
        parser.error("Choose one source for local candidate selection")
    if args.mode != "candidates" and (args.source or args.pilot):
        parser.error("Source and pilot apply only to candidate selection")
    if args.mode in {"import-voice", "protect-missing"} and not args.full_account_confirmed:
        parser.error("Confirm private destination and full-account inventory before import")
    settings = get_settings()
    async with database_runtime_lifespan(settings.database_url) as runtime:
        factory = runtime.session_factory
        if args.mode == "inventory":
            print(json.dumps(await inventory(factory)))
            return
        if args.mode == "candidates":
            keys = await candidates(factory, settings, args.source, pilot=args.pilot)
            print(json.dumps([key.model_dump(mode="json") for key in keys]))
            return
        if args.mode == "preview-watch":
            async with httpx.AsyncClient(timeout=30) as http:
                store = await Originals.connect(settings, http)
                print(json.dumps(await preview_watch(factory, settings, store)))
            return
        if args.mode == "coverage":
            keys = TypeAdapter(list[Selection]).validate_json(sys.stdin.read())
            if not 1 <= len(keys) <= 5:
                raise ValueError
            async with factory() as session:
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                rows = [(await snapshot(session, settings, key))[1] for key in keys]
            print(
                json.dumps(
                    {
                        "restored_digest": coverage(rows),
                        "rows": [r.model_dump(mode="json") for r in rows],
                    }
                )
            )
            return
        rows = TypeAdapter(list[Covered]).validate_json(sys.stdin.read())
        if (
            not args.restore_comment
            or args.restore_comment < 1
            or len(set(rows)) != len(rows)
            or not 1 <= len(rows) <= 5
            or coverage(rows) != settings.gate_audio_restored_digest
            or sum(r.size for r in rows) > 32 * 1024 * 1024
        ):
            raise ValueError
        async with httpx.AsyncClient(timeout=30) as http:
            store = await Originals.connect(settings, http)
            if args.mode == "protect-missing":
                if len(rows) != 1 or rows[0].kind == "voice":
                    raise ValueError
                async with factory() as session:
                    row, actual = await snapshot(session, settings, rows[0])
                    ref = source(row)
                    if actual != rows[0] or not row.data or not ref:
                        raise ValueError
                    data = row.data
                await store.protect_missing(ref, data)
                print(json.dumps({"protected": 1, "eligible_for_removal": 0}))
                return
            items = [
                await prepare(
                    factory, settings, store, r, import_missing=args.mode == "import-voice"
                )
                for r in rows
            ]
        batch = Batch(restore_comment_988=args.restore_comment, items=tuple(items))
        proposal = digest(batch.model_dump_json().encode())
        batch.verify(proposal, settings.gate_audio_restored_digest)
        print(
            json.dumps(
                {
                    "proposal": proposal,
                    "bytes": sum(r.size for r in rows),
                    "batch": batch.model_dump(mode="json"),
                }
            )
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        sys.exit(f"audio inventory stopped: {type(exc).__name__}")
