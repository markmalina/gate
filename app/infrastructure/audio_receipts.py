"""Read-only evidence for the authenticated owner's audio archive. No media reads."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.watch_diary import diary_issue_number
from app.infrastructure.watch_mark_updates import mark_publication_source
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, UNCLASSIFIED_PROJECT_ID
from app.models.domain import PhoneCallRecording as Call
from app.models.domain import TelegramVoiceArchive as Telegram
from app.models.watch_voice import WatchEarlyCard as Card
from app.models.watch_voice import WatchVoiceNote as Note
from app.models.watch_voice import WatchWorkText


async def audio_receipts(
    session: AsyncSession, *, workspace: str, account: str,
    accounts: frozenset[UUID], projects: frozenset[UUID], include_calls: bool = False,
) -> dict[str, Any]:
    if workspace != "mark-personal" or not account or not accounts or not projects:
        return {}
    scope = (Note.workspace_key == workspace, Note.account_id == account)
    cutoff = datetime.now(UTC) - timedelta(hours=336)
    result: dict[str, Any] = {}
    sources: tuple[tuple[str, Any, Any, Any, Any], ...] = (
        ("watch", Note, Note.transcription_state, Note.transcript, scope),
        ("telegram", Telegram, Telegram.transcription_status, Telegram.transcript_text,
         (Telegram.account_id.in_(accounts), Telegram.project_id.in_(projects))),
    )
    if (
        include_calls is True
        and TELEGRAM_MARK_RU_ACCOUNT_ID in accounts
        and UNCLASSIFIED_PROJECT_ID in projects
    ):
        sources += (("calls", Call, Call.transcription_status, Call.transcript_text, (
            Call.workspace_key == workspace,
            Call.source_account_id == account,
            Call.source_kind == "phone_call_dropbox",
            Call.project_id.in_(projects),
        )),)
    for name, model, state, body, predicates in sources:
        local = model.data.is_not(None)
        expired = model.original_receipt["disposition"].as_string() == "gate_expired_14d_v1"
        text_present = func.length(func.trim(body)) > 0
        counts = await session.execute(select(
            func.count().label("total"),
            func.count().filter(local).label("local"),
            func.count().filter(local, model.received_at < cutoff).label("overdue"),
            func.count().filter(expired, ~local).label("expired"),
            func.count().filter(expired, ~local, text_present).label("expired_with_text"),
            func.count().filter(~local, model.original_receipt.is_(None)).label("no_receipt"),
            func.count().filter(state == "transcribed").label("transcribed"),
            func.count().filter(state == "transcribed", text_present).label("with_text"),
        ).select_from(model).where(*predicates))
        result[name] = dict(counts.mappings().one())

    outside = and_(
        Note.transcription_state == "transcribed",
        func.length(Note.transcript) > 0,
        or_(~mark_publication_source(), Note.mark_publish_version <= 0),
    )
    rows = await session.execute(
        select(
            Note.id, Note.transcription_state, Note.issue_number, Note.issue_url,
            Note.github_received_at, Note.next_part, Note.mark_publish_version,
            (func.length(func.trim(Note.transcript)) > 0).label("has_text"),
            (func.length(func.trim(WatchWorkText.transcript)) > 0).label("work_text"),
            Card.issue_number.label("number"), Card.issue_url.label("url"), Card.state,
            Card.mark_published_version, Card.mark_published_at,
            Card.mark_update_blocked, Card.mark_update_error.is_not(None).label("error"),
        ).select_from(Note)
        .outerjoin(Card, and_(
            Card.id == Note.id, Card.workspace_key == Note.workspace_key,
            Card.account_id == Note.account_id, Card.file_id == Note.file_id,
            Card.revision == Note.revision,
        ))
        .outerjoin(WatchWorkText, WatchWorkText.event_id == Card.id)
        .where(*scope, Note.delivery_state == "pending",
               or_(Note.transcription_state == "unknown", outside))
        .order_by(Note.id).limit(11)
    )
    items = []
    for row in rows:
        # Match a private Diary marker locally without returning an event ID or URL.
        items.append({
            "marker_sha256": hashlib.sha256(row.id.encode()).hexdigest(),
            "unknown": row.transcription_state == "unknown",
            "text": bool(row.has_text),
            "work_text": bool(row.work_text),
            "legacy_link": bool(row.issue_number and
                                diary_issue_number(row.issue_url) == row.issue_number),
            "legacy_received": row.github_received_at is not None,
            "parts_started": row.next_part > 0,
            "card": bool(row.state == "saved" and row.number and
                         diary_issue_number(row.url) == row.number),
            "enrolled": row.mark_publish_version > 0,
            "published": row.mark_published_at is not None,
            "current_version": bool(row.mark_publish_version > 0 and
                                    row.mark_published_version == row.mark_publish_version),
            "blocked": bool(row.mark_update_blocked or row.error),
        })
    result.update(pending=items[:10], truncated=len(items) > 10)
    return result
