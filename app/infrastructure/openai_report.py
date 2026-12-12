"""Owner-only aggregate inventory. No audio, transcript bodies, or provider activity."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.openai_project_budget import budget_totals
from app.models.billing import BillingBudgetReservationModel as Hold
from app.models.billing import OpenAIAction
from app.models.canonical import Workspace
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    PhoneCallRecording,
    TelegramVoiceArchive,
)
from app.models.watch_voice import WatchVoiceNote

_RETRYABLE = {
    "openai_transcription_quota_unavailable",
    "openai_transcription_rate_limited",
    "billing_hard_limit_exceeded",
    "openai_project_budget_denied",
}


def inventory(rows: Any) -> dict[str, int]:
    counts = dict.fromkeys(
        (
            "candidates",
            "seconds",
            "estimated_microusd",
            "parts",
            "initial_reservations_microusd",
            "unknown",
            "no_speech",
            "other",
            "duplicates",
            "unmeasured",
        ),
        0,
    )
    seen: set[str] = set()
    for state, reason, duration, digest in rows:
        if state == "unknown":
            counts["unknown"] += 1
        elif reason == "telegram_voice_no_speech":
            counts["no_speech"] += 1
        elif reason == "dropbox_call_revision_superseded":
            continue
        elif state != "rejected" or reason not in _RETRYABLE:
            counts["other"] += 1
        elif not duration or not 0 < duration <= 3600 or not digest:
            counts["unmeasured"] += 1
        elif digest in seen:
            counts["duplicates"] += 1
        else:
            seen.add(digest)
            parts = (duration + 179) // 180
            counts["candidates"] += 1
            counts["seconds"] += duration
            counts["parts"] += parts
            counts["estimated_microusd"] += duration * 50
            counts["initial_reservations_microusd"] += max(5000 * parts, duration * 100)
    return counts


async def openai_report(session: AsyncSession, workspace: str, account: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    period = now.strftime("%Y-%m")
    workspace_id = await session.scalar(
        select(Workspace.id).where(Workspace.key == workspace, Workspace.is_active.is_(True))
    )
    if workspace_id is None:
        raise ValueError("openai_inactive_workspace")
    # Calendar days by provider dispatch, including the previous month.
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)
    daily = {(start + timedelta(days=i)).date().isoformat(): 0 for i in range(8)}
    day = func.date(func.timezone("UTC", Hold.created_at))
    rows = await session.execute(
        select(day, func.sum(Hold.settled_microusd)).where(
            Hold.workspace_id == workspace_id, Hold.scope_kind == "openai_project",
            Hold.product == "gate", Hold.state == "settled",
            Hold.created_at >= start, Hold.created_at <= now,
        ).group_by(day)
    )
    for date, amount in rows:
        daily[str(date)] = int(amount)
    actions = await session.execute(
        select(OpenAIAction.action, OpenAIAction.state)
        .where(OpenAIAction.workspace_id == workspace_id)
    )
    outcomes: dict[str, int] = {}
    for operation, status in actions:
        group = operation.partition(":")[0] if operation != "archive990" else "batch"
        if group in ("credit", "archive990", "batch"):
            key = f"{group}_{status}"
            outcomes[key] = outcomes.get(key, 0) + 1
    call, voice, watch = PhoneCallRecording, TelegramVoiceArchive, WatchVoiceNote
    calls = await session.execute(
        select(
            call.transcription_status,
            call.transcription_reason_code,
            call.duration_seconds,
            call.sha256,
        )
        .where(
            call.workspace_key == workspace,
            call.source_account_id == account,
            call.project_id == UNCLASSIFIED_PROJECT_ID,
            call.transcript_text.is_(None),
        )
        .order_by(call.received_at, call.id)
    )
    telegram = await session.execute(
        select(
            voice.transcription_status,
            voice.transcription_reason_code,
            voice.duration_seconds,
            voice.sha256,
        )
        .where(
            voice.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID,
            voice.project_id == UNCLASSIFIED_PROJECT_ID,
            voice.transcript_text.is_(None),
        )
        .order_by(voice.received_at, voice.id)
    )
    notes = await session.execute(
        select(watch.transcription_state, watch.last_error, watch.duration_seconds, watch.sha256)
        .where(
            watch.workspace_key == workspace,
            watch.account_id == account,
            watch.transcript.is_(None),
        )
        .order_by(watch.received_at, watch.id)
    )
    return {
        "period_utc": period,
        "daily": daily,
        "outcomes": outcomes,
        "pricing": "audio_text_output_v2",
        "wallet": await budget_totals(session, workspace_id, period),
        "calls": inventory(calls),
        "telegram": inventory(telegram),
        "watch": inventory(notes),
    }
