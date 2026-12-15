"""Submit a finished Work transcript for one owner-scoped Watch card."""

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.mcp_results import JsonObject, tool_error_result, tool_result
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.core.watch_diary import diary_issue_number, diary_issue_url
from app.models.domain import UNCLASSIFIED_PROJECT_ID
from app.models.watch_voice import WatchEarlyCard, WatchEarlyCursor, WatchVoiceNote, WatchWorkText

TOOL_NAME = "gate_watch_voice_submit"
SCOPE = "gate:agents:manage"
MAX_TEXT_BYTES = 512 * 1024
_RECEIPT_FIELDS = {
    "event_id": {"type": "string", "format": "uuid"},
    "revision": {"type": "string"},
    "state": {"const": "saved"},
    "transcript_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "utf8_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_TEXT_BYTES},
    "saved_at": {"type": "string", "format": "date-time"},
    "issue_url": {"type": "string", "format": "uri"},
    "replay": {"type": "boolean"},
}
OUTPUT_SCHEMA = {"type": "object", "oneOf": [
    {"properties": _RECEIPT_FIELDS, "required": list(_RECEIPT_FIELDS),
     "additionalProperties": False},
    {"properties": {"error": {"type": "string"}}, "required": ["error"],
     "additionalProperties": False},
]}


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    revision: str = Field(pattern=r"^[a-f0-9]{1,255}$")
    text: str = Field(min_length=1, max_length=MAX_TEXT_BYTES, repr=False)
    transcript_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def work_submit_available(settings: Settings) -> bool:
    """Reuse the owner OAuth boundary from the Watch Work adapter design."""
    return (
        settings.gate_mcp_enabled
        and settings.mcp_auth_mode == "oauth"
        and settings.gate_watch_voice_work_mcp_enabled
        and settings.gate_watch_voice_data_gate_approved
        and settings.gate_watch_voice_workspace_key == settings.gate_workspace_id == "mark-personal"
        and bool(settings.dropbox_call_account_id.strip())
        and bool(settings.gate_watch_voice_work_owner_subject.get_secret_value().strip())
        and not settings.gate_watch_voice_enabled
        and not settings.gate_watch_voice_w1_enabled
    )


def work_submit_tool(settings: Settings) -> list[JsonObject]:
    if not work_submit_available(settings):
        return []
    security = [{"type": "oauth2", "scopes": [SCOPE]}]
    return [{
        "name": TOOL_NAME,
        "description": (
            "Store a complete UTF-8 transcript for one existing owner Watch card by exact "
            "event_id and Dropbox revision, when Gate has no queued/running recognition or "
            "finished transcript. Supply the SHA-256 of the exact UTF-8 text. Reuse identical "
            "parameters after a lost response. The existing card is updated asynchronously "
            "when the Diary writer is enabled. No provider call is started."
        ),
        "inputSchema": Submission.model_json_schema(),
        "outputSchema": OUTPUT_SCHEMA,
        "annotations": {
            "readOnlyHint": False, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": False,
        },
        "securitySchemes": security,
        "_meta": {"securitySchemes": security},
    }]


async def submit_work_transcript(
    *, request_id: Any, arguments: JsonObject, principal: Principal,
    session: AsyncSession, settings: Settings, publish_wake: asyncio.Event | None = None,
) -> JsonObject:
    def err(code: str, message: str) -> JsonObject:
        return tool_error_result(request_id=request_id, code=code, message=message)

    if not work_submit_available(settings):
        return err("watch_voice_work_disabled", "Watch Work transcript import is disabled")
    if (
        principal.auth_method != "oauth2"
        or SCOPE not in principal.scopes
        or principal.access_scope.workspace_id != settings.gate_workspace_id
        or UNCLASSIFIED_PROJECT_ID not in principal.access_scope.project_ids
        or not hmac.compare_digest(
            principal.subject.encode(),
            settings.gate_watch_voice_work_owner_subject.get_secret_value().encode(),
        )
    ):
        return err("watch_voice_work_scope_denied", "Watch Work owner authorization is required")
    try:
        submission = Submission.model_validate(arguments)
        encoded = submission.text.encode("utf-8")
    except (ValidationError, UnicodeEncodeError):
        return err("watch_voice_work_arguments_invalid", "Invalid Watch Work transcript input")
    if not submission.text.strip() or b"\0" in encoded or len(encoded) > MAX_TEXT_BYTES:
        return err("watch_voice_work_arguments_invalid", "Invalid Watch Work transcript text")
    digest = hashlib.sha256(encoded).hexdigest()
    if digest != submission.transcript_sha256:
        return err("watch_voice_work_digest_mismatch", "Transcript SHA-256 does not match")

    workspace, account = settings.gate_workspace_id, settings.dropbox_call_account_id
    cursor = await session.get(
        WatchEarlyCursor, (workspace, account), with_for_update={"read": True},
    )
    if cursor is None or cursor.writer_mode != "app_webhook":
        return err("watch_voice_work_intake_not_ready", "Watch webhook intake is required")
    card = await session.scalar(
        select(WatchEarlyCard)
        .where(
            WatchEarlyCard.id == submission.event_id,
            WatchEarlyCard.workspace_key == workspace,
            WatchEarlyCard.account_id == account,
            WatchEarlyCard.revision == submission.revision,
            WatchEarlyCard.state == "saved",
        )
        .with_for_update()
    )
    if (
        card is None
        or card.issue_number is None
        or card.issue_number < 1
        or diary_issue_number(card.issue_url) != card.issue_number
    ):
        return err("watch_voice_work_source_not_found", "Saved Watch card or revision not found")

    saved = await session.get(WatchWorkText, card.id)
    replay = saved is not None
    if saved is not None:
        if saved.transcript != submission.text or saved.transcript_sha256 != digest:
            return err("watch_voice_work_conflict", "A different Work transcript is already saved")
    else:
        # The archive worker clears archive_input only after committing the note.
        if card.archive_input is not None:
            return err("watch_voice_work_source_busy", "Watch archive work is still queued")
        note = (await session.execute(
            select(
                WatchVoiceNote.workspace_key, WatchVoiceNote.account_id, WatchVoiceNote.file_id,
                WatchVoiceNote.revision, WatchVoiceNote.transcription_state,
                WatchVoiceNote.transcript.is_not(None).label("has_text"),
            ).where(WatchVoiceNote.id == card.id).with_for_update()
        )).one_or_none()
        if note is not None:
            if (note.workspace_key, note.account_id, note.file_id, note.revision) != (
                workspace, account, card.file_id, card.revision
            ):
                return err("watch_voice_work_source_conflict", "Watch source identity conflicts")
            if note.has_text or note.transcription_state != "rejected":
                return err("watch_voice_work_source_busy", "Gate already has active or saved work")
        saved = WatchWorkText(
            event_id=card.id, transcript=submission.text,
            transcript_sha256=digest, saved_at=datetime.now(UTC),
        )
        session.add(saved)

    saved_at = saved.saved_at
    if saved_at.tzinfo is None:
        saved_at = saved_at.replace(tzinfo=UTC)
    receipt = {
        "event_id": card.id,
        "revision": card.revision,
        "state": "saved",
        "transcript_sha256": digest,
        "utf8_bytes": len(encoded),
        "saved_at": saved_at.isoformat(),
        "issue_url": diary_issue_url(card.issue_number),
        "replay": replay,
    }
    await session.commit()
    if publish_wake is not None:
        publish_wake.set()
    return tool_result(receipt, json.dumps(receipt, ensure_ascii=False), request_id)
