"""Owner-scoped MCP readback for Watch and Calls archives."""

import base64
import hashlib
import json
import mimetypes
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.api.audio_processing_history import (
    audio_processing_history,
    call_processing_history,
    watch_processing_history,
)
from app.api.mcp_results import (
    jsonrpc_result as _jsonrpc_result,
)
from app.api.mcp_results import (
    tool_error_result as _tool_error_result,
)
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.core.watch_diary import diary_issue_number, diary_issue_url
from app.infrastructure.audio_original import original_bytes
from app.infrastructure.watch_voice_early_cards import watch_event_id
from app.infrastructure.watch_voice_post_payment import protected_post_payment_receipt
from app.infrastructure.watch_voice_recovery import protected_recovery_receipt
from app.models.domain import (
    UNCLASSIFIED_PROJECT_ID,
    PhoneCallRecording,
)
from app.models.watch_voice import (
    WatchEarlyCard,
    WatchVoiceNote,
    WatchWorkText,
)

JsonObject = dict[str, Any]


async def _watch_voice_tool_result(
    *,
    request_id: Any,
    selector: str,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
) -> JsonObject:
    if (
        principal.access_scope.workspace_id != settings.gate_workspace_id
        or UNCLASSIFIED_PROJECT_ID not in principal.access_scope.project_ids
    ):
        return _tool_error_result(
            request_id=request_id,
            code="watch_voice_scope_denied",
            message="Watch voice is outside the allowed owner scope",
        )
    prefix, ref = selector.split(":", 1)
    workspace, account = settings.gate_workspace_id, settings.dropbox_call_account_id
    note_id: str | None
    try:
        if prefix == "watch-voice-source":
            if re.fullmatch(r"id:[A-Za-z0-9_-]{1,252}:[a-f0-9]{1,255}", ref) is None:
                raise ValueError
            file_id, revision = ref.rsplit(":", 1)
            note_id = watch_event_id(workspace, account, file_id, revision)
            prefix = "watch-voice"
        else:
            note_id = None if ref == "latest" else str(UUID(ref))
    except ValueError:
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Exact Watch event ID or Dropbox source ID and revision required",
        )
    query = select(WatchVoiceNote).where(
        WatchVoiceNote.workspace_key == workspace,
        WatchVoiceNote.account_id == account,
    )
    if prefix != "watch-voice-file":
        query = query.options(defer(WatchVoiceNote.data))
    if note_id is not None:
        query = query.where(WatchVoiceNote.id == note_id)
    row = await session.scalar(query.order_by(WatchVoiceNote.received_at.desc()).limit(1))
    event_id = row.id if row is not None else note_id
    card = await session.scalar(
        select(WatchEarlyCard).where(
            WatchEarlyCard.id == event_id,
            WatchEarlyCard.workspace_key == workspace,
            WatchEarlyCard.account_id == account,
        )
    ) if event_id is not None and prefix == "watch-voice" else None
    if row is not None and card is not None and (
        card.file_id != row.file_id or card.revision != row.revision
    ):
        card = None
    if note_id is not None and prefix == "watch-voice" and (
        row is None or row.transcription_state == "rejected"
    ):
        manual = await _watch_work_readback(request_id, session, settings, note_id, row)
        if manual is not None:
            return manual
    if row is None and card is not None:
        history = audio_processing_history(SimpleNamespace(received_at=card.detected_at))
        receipt = {
            "event_id": card.id,
            "source_file_id": card.file_id,
            "revision": card.revision,
            "dropbox_modified_at": card.source_modified_at.isoformat(),
            "issue_url": _canonical_diary_issue(card.issue_url),
            "card_delivery": _watch_card_delivery(card),
            "transcript": None,
        }
        return _jsonrpc_result(
            request_id=request_id,
            result={
                "content": [{"type": "text", "text": json.dumps(receipt, ensure_ascii=False)}],
                "structuredContent": _watch_context(card.id, "watch_voice_detected", history),
                "isError": False,
            },
        )
    if row is None:
        return _tool_error_result(
            request_id=request_id,
            code="watch_voice_archive_empty",
            message="No watch voice archive exists in this owner scope",
        )
    context = _watch_context(row.id, "watch_voice_" + row.transcription_state,
                             watch_processing_history(row))
    if getattr(row, "original_receipt", None):
        context["original_ref"] = f"watch-voice-file:{row.id}"
    if prefix == "watch-voice-file":
        data = await original_bytes(row, settings)
        if not data or len(data) != row.size_bytes or (
            hashlib.sha256(data).hexdigest() != row.sha256
        ):
            return _tool_error_result(
                request_id=request_id,
                code="watch_voice_integrity_failed",
                message="Watch original integrity failed",
            )
        return _voice_file_tool_result(
            request_id=request_id,
            context=context,
            archive_id=row.id,
            data=data,
            media_type=row.media_type,
            filename_prefix="watch-voice",
        )
    card_url = card.issue_url if card is not None and card.state == "saved" else None
    issue_url = _canonical_diary_issue(row.issue_url or card_url)
    receipt = {
        "event_id": row.id,
        "source_file_id": row.file_id,
        "revision": row.revision,
        "audio_sha256": row.sha256,
        "size_bytes": row.size_bytes,
        "recorded_at": None,
        "dropbox_modified_at": row.dropbox_modified_at.isoformat(),
        "gate_received_at": row.received_at.isoformat(),
        "transcribed_at": row.transcribed_at.isoformat() if row.transcribed_at else None,
        "transcript": row.transcript,
        "transcription_state": row.transcription_state,
        "delivery_state": row.delivery_state,
        "issue_url": issue_url,
        "github_received_at": row.github_received_at.isoformat()
        if row.github_received_at
        else None,
        "last_error": row.last_error,
        "model": row.model,
        "processing_history": context["processing_history"],
    }
    if card is not None:
        receipt["card_delivery"] = _watch_card_delivery(card)
        if settings.gate_watch_mark_updates_enabled and row.mark_publish_version:
            receipt["mark_publication"] = _watch_publication(card, row.mark_publish_version)
    if row.model == "gpt-4o-transcribe":
        receipt["recovery"] = await protected_recovery_receipt(session, row)
        receipt["post_payment"] = await protected_post_payment_receipt(session, row)
    return _jsonrpc_result(
        request_id=request_id,
        result={
            "content": [{"type": "text", "text": json.dumps(receipt, ensure_ascii=False)}],
            "structuredContent": context,
            "isError": False,
        },
    )


def _canonical_diary_issue(url: str | None) -> str | None:
    number = diary_issue_number(url)
    return diary_issue_url(number) if number is not None else None


def _watch_card_delivery(card: WatchEarlyCard) -> JsonObject:
    detected = card.detected_at.replace(tzinfo=card.detected_at.tzinfo or UTC)
    return {
        "state": card.state,
        "detected_at": detected.isoformat(),
        "pending_seconds": (
            max(0, round((datetime.now(UTC) - detected).total_seconds()))
            if card.state != "saved" else None
        ),
        "error": card.last_error,
        "archive_queued": card.archive_input is not None,
        "archive_error": (card.archive_input or {}).get("last_error"),
        "archive_retry_at": card.archive_retry_at.isoformat() if card.archive_retry_at else None,
    }


def _watch_publication(card: WatchEarlyCard, version: int) -> JsonObject:
    return {
        "requested_version": version,
        "verified_version": card.mark_published_version,
        "verified_at": card.mark_published_at.isoformat() if card.mark_published_at else None,
        "blocked": card.mark_update_blocked,
        "error": card.mark_update_error,
    }


def _watch_context(event_id: str, state: str, history: JsonObject) -> JsonObject:
    return {
        "task_id": event_id,
        "task_ref": event_id[:8],
        "status": state,
        "reply_required": False,
        "account": {"id": event_id, "alias": "watch_voice", "label": "WATCH VOICE"},
        "conversation": {"id": event_id, "chat_id": "watch-voice", "business_connection_id": None},
        "counterparty": {
            "platform": "watch_voice_dropbox",
            "platform_user_id": None,
            "display_name": None,
            "username": None,
            "label": None,
        },
        "messages": [],
        "count": 0,
        "limit": 1,
        "next_cursor": None,
        "has_more": False,
        "processing_history": history,
    }


async def _watch_work_readback(
    request_id: Any, session: AsyncSession, settings: Settings, event_id: str,
    archive: WatchVoiceNote | None,
) -> JsonObject | None:
    match = (await session.execute(
        select(WatchWorkText, WatchEarlyCard)
        .join(WatchEarlyCard, WatchEarlyCard.id == WatchWorkText.event_id)
        .where(
            WatchWorkText.event_id == event_id,
            WatchEarlyCard.workspace_key == settings.gate_workspace_id,
            WatchEarlyCard.account_id == settings.dropbox_call_account_id,
            WatchEarlyCard.state == "saved",
        )
    )).one_or_none()
    if match is None:
        return None
    saved, card = match
    if archive is not None and (
        card.file_id != archive.file_id or card.revision != archive.revision
    ):
        return _tool_error_result(
            request_id=request_id,
            code="watch_voice_work_source_conflict",
            message="Saved Watch Work source identity conflicts",
        )
    if hashlib.sha256(saved.transcript.encode("utf-8")).hexdigest() != saved.transcript_sha256:
        return _tool_error_result(
            request_id=request_id, code="watch_voice_work_integrity_failed",
            message="Saved Watch Work transcript integrity failed",
        )
    history = audio_processing_history(SimpleNamespace(
        received_at=card.detected_at, text_saved_at=saved.saved_at,
    ))
    receipt = {
        "event_id": event_id,
        "source_file_id": card.file_id,
        "revision": card.revision,
        "transcript_origin": "work",
        "transcription_state": "transcribed",
        "automatic_transcription_state": archive.transcription_state if archive else None,
        "archive_available": archive is not None,
        "transcript": saved.transcript,
        "transcript_sha256": saved.transcript_sha256,
        "text_saved_at": history["text_saved_at"],
        "issue_url": _canonical_diary_issue(card.issue_url),
        "card_delivery": _watch_card_delivery(card),
        "processing_history": history,
    }
    if settings.gate_watch_mark_updates_enabled:
        version = (archive.mark_publish_version if archive else 0) + 1
        receipt["mark_publication"] = _watch_publication(card, version)
    return _jsonrpc_result(
        request_id=request_id,
        result={
            "content": [{"type": "text", "text": json.dumps(receipt, ensure_ascii=False)}],
            "structuredContent": _watch_context(event_id, "watch_voice_transcribed", history),
            "isError": False,
        },
    )


def _parse_latest_call_selector(raw_task_id: str) -> str | None:
    selectors = {
        "call:latest": "audio",
        "call:latest-file": "file",
        "call:latest-transcript": "transcript",
    }
    if raw_task_id in selectors:
        return selectors[raw_task_id]
    if raw_task_id.startswith("call:latest"):
        raise ValueError("invalid latest call selector")
    return None


async def _latest_phone_call_tool_result(
    *,
    request_id: Any,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
    payload_kind: str,
    exact_id: UUID | None = None,
) -> JsonObject:
    recording = await session.scalar(
        select(PhoneCallRecording)
        .where(PhoneCallRecording.id == exact_id if exact_id else true())
        .where(
            PhoneCallRecording.workspace_key == settings.gate_workspace_id,
            PhoneCallRecording.project_id.in_(principal.access_scope.project_ids),
        )
        .order_by(
            PhoneCallRecording.received_at.desc(),
            PhoneCallRecording.id.desc(),
        )
        .limit(1)
    )
    if recording is None:
        return _tool_error_result(
            request_id=request_id,
            code="phone_call_archive_empty",
            message="No archived mobile call is available in the allowed scope",
        )
    recording_id = str(recording.id)
    context: JsonObject = {
        "task_id": recording_id,
        "task_ref": recording_id[:8],
        "status": f"phone_call_{recording.transcription_status}",
        "reply_required": False,
        "account": {
            "id": recording_id,
            "alias": "phone_calls",
            "label": "PHONE CALLS",
        },
        "conversation": {
            "id": recording_id,
            "chat_id": "phone-call",
            "business_connection_id": None,
        },
        "counterparty": {
            "platform": "phone_call_dropbox",
            "platform_user_id": None,
            "display_name": None,
            "username": None,
            "label": None,
        },
        "messages": [],
        "count": 0,
        "limit": 1,
        "next_cursor": None,
        "has_more": False,
        "processing_history": call_processing_history(recording),
    }
    effective_media_type = _effective_phone_call_media_type(
        recording.media_type,
        recording.filename,
    )
    if getattr(recording, "original_receipt", None):
        context["original_ref"] = f"call:file:{recording_id}"
    if payload_kind == "transcript":
        if (
            recording.transcription_status != "transcribed"
            or recording.transcript_text is None
        ):
            return _tool_error_result(
                request_id=request_id,
                code=(
                    recording.transcription_reason_code
                    or "phone_call_transcription_pending"
                ),
                message="The latest mobile call has no completed transcript",
                processing_history=context["processing_history"],
            )
        return _jsonrpc_result(
            request_id=request_id,
            result={
                "content": [{"type": "text", "text": recording.transcript_text}],
                "structuredContent": context,
                "isError": False,
            },
        )
    data = await original_bytes(recording, settings)
    if not data:
        return _tool_error_result(
            request_id=request_id, code="original_unavailable",
            message="Verified private original unavailable",
        )
    if payload_kind == "file":
        return _voice_file_tool_result(
            request_id=request_id,
            context=context,
            archive_id=recording_id,
            data=data,
            media_type=effective_media_type,
            filename_prefix="phone-call",
        )
    return _voice_audio_tool_result(
        request_id=request_id,
        context=context,
        data=data,
        media_type=effective_media_type,
    )


def _effective_phone_call_media_type(media_type: str, filename: str) -> str:
    if media_type.startswith("audio/"):
        return media_type
    guessed = mimetypes.guess_type(filename)[0]
    if guessed is not None and guessed.startswith("audio/"):
        return guessed
    if filename.casefold().endswith(".m4a"):
        return "audio/mp4"
    return media_type


def _voice_audio_tool_result(
    *,
    request_id: Any,
    context: JsonObject,
    data: bytes,
    media_type: str,
) -> JsonObject:
    if not data or not media_type.startswith("audio/"):
        raise ValueError("invalid audio content")
    return _jsonrpc_result(
        request_id=request_id,
        result={
            "content": [
                {
                    "type": "text",
                    "text": "Owner-selected Telegram voice attached.",
                },
                {
                    "type": "audio",
                    "data": base64.b64encode(data).decode("ascii"),
                    "mimeType": media_type,
                },
            ],
            "structuredContent": context,
            "isError": False,
        },
    )


def _voice_file_tool_result(
    *,
    request_id: Any,
    context: JsonObject,
    archive_id: str,
    data: bytes,
    media_type: str,
    filename_prefix: str = "telegram-voice",
) -> JsonObject:
    if not data or not media_type.startswith("audio/"):
        raise ValueError("invalid audio content")
    extension = "ogg" if media_type in {"audio/ogg", "audio/opus"} else "audio"
    file_payload = {
        "version": 1,
        "filename": f"{filename_prefix}-{archive_id}.{extension}",
        "mime_type": media_type,
        "data_base64": base64.b64encode(data).decode("ascii"),
    }
    return _jsonrpc_result(
        request_id=request_id,
        result={
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        file_payload,
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ),
                },
            ],
            "structuredContent": context,
            "isError": False,
        },
    )
