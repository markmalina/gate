"""One private, opt-in #990 recovery of the measured December queue."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import PurePosixPath
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.audio_summary import AUDIO_SUMMARY_MODEL, build_audio_summary
from app.application.telegram_voice_transcription import (
    DownloadedVoice,
    NormalizedVoice,
    TelegramVoiceError,
    TelegramVoiceReference,
    TelegramVoiceTranscriptionResult,
    TelegramVoiceTranscriptionService,
    TranscribeTelegramVoiceCommand,
)
from app.core.config import Settings
from app.infrastructure.billing_budget import SqlBillingBudgetService
from app.infrastructure.openai_alarm import claim
from app.infrastructure.openai_project_budget import budget_totals
from app.infrastructure.openai_report import _RETRYABLE
from app.infrastructure.openai_transcription import (
    OpenAITranscriptionClient,
    OpenAITranscriptionConfig,
)
from app.infrastructure.openai_transcription_wif import transcription_workload_identity
from app.infrastructure.telegram_voice import TelegramVoiceNormalizer
from app.models.billing import OpenAIAction
from app.models.canonical import Workspace
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    PhoneCallRecording,
    TelegramVoiceArchive,
)
from app.models.watch_voice import WatchVoiceNote
from app.worker.stored_audio import store_no_speech_summary

_LOG = logging.getLogger(__name__)
_CUT = datetime(2026, 12, 12, 15, 11, tzinfo=UTC)
_EXPIRES = datetime(2026, 12, 15, tzinfo=UTC)
_MODEL = "gpt-4o-mini-transcribe"
_SOURCES: dict[str, Any] = {
    "watch": WatchVoiceNote,
    "telegram": TelegramVoiceArchive,
    "calls": PhoneCallRecording,
}
_EXPECTED = {"calls": (96, 18711, 167), "telegram": (27, 2301, 32), "watch": (4, 3126, 18)}
_REMAINING = "dec12-remaining-123"
GRANTS = {
    "dec12-watch-4": ("watch",),
    "dec12-all-127": tuple(_SOURCES),
    _REMAINING: ("telegram", "calls"),
}
_RUN = "archive990"
_FACTORY = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class Item:
    source: str
    key: Any
    digest: str
    seconds: int
    reason: str

    @property
    def parts(self) -> int:
        return (self.seconds + 179) // 180


def _scope(source: str, account: str) -> tuple[Any, ...]:
    t = _SOURCES[source]
    if source == "telegram":
        return (
            t.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID,
            t.project_id == UNCLASSIFIED_PROJECT_ID,
        )
    if source == "calls":
        return (
            t.workspace_key == "mark-personal",
            t.source_account_id == account,
            t.project_id == UNCLASSIFIED_PROJECT_ID,
        )
    return (t.workspace_key == "mark-personal", t.account_id == account)


async def inventory(session: AsyncSession, account: str, grant: str) -> list[Item]:
    batch: list[Item] = []
    seen: set[str] = set()
    for name in GRANTS[grant]:
        t = _SOURCES[name]
        watch = name == "watch"
        state = t.transcription_state if watch else t.transcription_status
        reason = t.last_error if watch else t.transcription_reason_code
        transcript = t.transcript if watch else t.transcript_text
        rows = await session.execute(
            select(t.id, t.sha256, t.duration_seconds, reason)
            .where(
                *_scope(name, account),
                t.received_at <= _CUT,
                state == "rejected",
                reason.in_(_RETRYABLE),
                transcript.is_(None),
                t.duration_seconds.between(1, 3600),
            )
            .order_by(t.received_at, t.id)
        )
        items = [Item(name, *row) for row in rows]
        signature = len(items), sum(i.seconds for i in items), sum(i.parts for i in items)
        if signature != _EXPECTED[name]:
            raise ValueError("archive_inventory_changed")
        for item in items:
            if len(item.digest) != 64 or item.digest in seen:
                raise ValueError("archive_duplicate")
            seen.add(item.digest)
            batch.append(item)
    return batch


async def _start_remaining(session: AsyncSession, wid: Any, account: str) -> bool:
    # Continue the original receipt exactly once, never reset or delete a claim.
    batch = await session.get(OpenAIAction, (wid, _RUN), with_for_update=True)
    if batch is None or batch.state != "claimed":
        return False
    actions = (
        await session.execute(
            select(OpenAIAction.action, OpenAIAction.state).where(
                OpenAIAction.workspace_id == wid, OpenAIAction.action.startswith(_RUN + ":")
            )
        )
    ).all()
    if len(actions) != 4 or any(state != "transcribed" for _, state in actions):
        return False
    digests = {key.removeprefix(_RUN + ":") for key, _ in actions}
    t = WatchVoiceNote
    rows = (
        await session.execute(
            select(t.sha256, t.duration_seconds).where(
                *_scope("watch", account),
                t.received_at <= _CUT,
                t.sha256.in_(digests),
                t.transcription_state == "transcribed",
                t.transcript.is_not(None),
                t.duration_seconds.between(1, 3600),
            )
        )
    ).all()
    if {digest for digest, _ in rows} != digests:
        return False
    signature = len(rows), sum(n for _, n in rows), sum((n + 179) // 180 for _, n in rows)
    if signature != _EXPECTED["watch"]:
        return False
    batch.state = "continuing"
    return True


class Original:
    def __init__(self, audio: DownloadedVoice) -> None:
        self.audio = audio

    async def download(self, voice: TelegramVoiceReference) -> DownloadedVoice:
        return self.audio


class BoundedNormalizer(TelegramVoiceNormalizer):
    async def normalize(self, voice: DownloadedVoice) -> NormalizedVoice:
        result = await super().normalize(voice)
        if len(result.additional_parts) + 1 > ((voice.duration_seconds or 0) + 179) // 180:
            raise TelegramVoiceError("archive_excess_parts")
        return result


async def _one(
    settings: Settings,
    sessions: _FACTORY,
    http: httpx.AsyncClient,
    item: Item,
) -> str:
    watch = item.source == "watch"
    t = _SOURCES[item.source]
    now = datetime.now(UTC)
    tag = "archive990:" + item.digest
    limit = {"watch": 50, "calls": 100, "telegram": 25}[item.source] * 1024 * 1024
    async with sessions.begin() as s:
        wid = await s.scalar(
            select(Workspace.id)
            .where(Workspace.key == "mark-personal", Workspace.is_active.is_(True))
            .with_for_update()
        )
        if wid is None or now >= _EXPIRES:
            return "expired"
        wallet = await budget_totals(s, wid, now.strftime("%Y-%m"))
        if wallet["pending_microusd"] or wallet["overflow_count"]:
            return "hold"
        if wallet["archive"] + 58_000 > 2_000_000:
            return "limit"
        row = await s.scalar(
            select(t)
            .where(
                *_scope(item.source, settings.dropbox_call_account_id),
                t.id == item.key,
                t.received_at <= _CUT,
                t.sha256 == item.digest,
                t.duration_seconds == item.seconds,
                t.size_bytes.between(1, limit),
            )
            .with_for_update()
        )
        if row is None:
            return "changed"
        if watch:
            if (
                row.transcription_state != "rejected"
                or row.transcript is not None
                or row.last_error != item.reason
            ):
                return "changed"
        elif (
            row.transcription_status != "rejected"
            or row.transcript_text is not None
            or row.transcription_reason_code != item.reason
        ):
            return "changed"
        if (
            not row.data
            or len(row.data) != row.size_bytes
            or sha256(row.data).hexdigest() != item.digest
        ):
            return "invalid_original"
        for name, table in _SOURCES.items():
            text = table.transcript if name == "watch" else table.transcript_text
            if (
                await s.scalar(
                    select(table.id)
                    .where(
                        *_scope(name, settings.dropbox_call_account_id),
                        table.sha256 == item.digest,
                        text.is_not(None),
                    )
                    .limit(1)
                )
                is not None
            ):
                return "existing"
        if not await claim(s, wid, tag):
            return "replay"
        if watch:
            row.transcription_state = "processing"
            row.attempted_at = now
        else:
            # 0041 excludes "processing". The journal owns the in-flight claim.
            # Do not expose a stale processing state to the ordinary call worker.
            row.transcription_reason_code = "archive990_claimed"
        row.recognition_started_at = now
        audio = DownloadedVoice(
            row.data, "audio" + PurePosixPath(row.filename).suffix, row.media_type, item.seconds
        )
    service = TelegramVoiceTranscriptionService(
        downloader=Original(audio),
        normalizer=BoundedNormalizer(),
        budget=SqlBillingBudgetService(sessions),
        download_limit_bytes=limit,
        speech_to_text=OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(
                enabled=True,
                archive_recovery=True,
                model=_MODEL,
                api_key=settings.openai_api_key.get_secret_value(),
            ),
            http=http,
        ),
    )
    result = await service.transcribe(
        TranscribeTelegramVoiceCommand(
            voice=TelegramVoiceReference(tag, item.digest, len(audio.data), item.seconds),
            workspace_key="mark-personal",
            connector_ref="telegram_business",
            reservation_key=tag,
            period_key=now.strftime("%Y-%m"),
            occurred_at=now,
            language="ru",
            enabled=True,
            requested_microusd=max(
                58_000 * item.parts,
                item.seconds * settings.gate_telegram_voice_reserve_microusd_per_second,
            ),
        )
    )
    async with sessions.begin() as s:
        saved = await s.get(t, item.key, with_for_update=True)
        action = await s.get(OpenAIAction, (wid, tag), with_for_update=True)
        if (
            saved is None
            or action is None
            or saved.sha256 != item.digest
            or saved.recognition_started_at != now
            or action.state != "claimed"
        ):
            raise ValueError("archive_claim_lost")
        _store(saved, result)
        action.state = result.outcome.value
    return (
        "ok"
        if result.alpha_input_text or result.reason_code == "telegram_voice_no_speech"
        else "stopped"
    )


def _store(row: Any, result: TelegramVoiceTranscriptionResult) -> None:
    now = datetime.now(UTC)
    text = result.alpha_input_text
    error = None if text else result.reason_code
    if isinstance(row, WatchVoiceNote):
        if row.transcription_state != "processing" or row.transcript is not None:
            raise ValueError("archive_watch_changed")
        row.transcription_state = result.outcome.value
        row.transcript, row.model, row.last_error = text, _MODEL, error
    else:
        if (
            row.transcription_status != "rejected"
            or row.transcription_reason_code != "archive990_claimed"
            or row.transcript_text is not None
        ):
            raise ValueError("archive_audio_changed")
        row.transcription_status = result.outcome.value
        row.transcript_text, row.transcription_model = text, _MODEL
        row.transcript_language, row.transcription_reason_code = "ru", result.reason_code
        if text:
            row.summary_status, row.summary_model = "summarized", AUDIO_SUMMARY_MODEL
            row.summary_text, row.summarized_at = build_audio_summary(text), now
            row.summary_reason_code = "audio_summary_generated"
        elif error == "telegram_voice_no_speech":
            store_no_speech_summary(row)
    row.transcribed_at = now
    row.record_processing_result(now, reason=error)


async def run_batch(settings: Settings, sessions: _FACTORY, http: httpx.AsyncClient) -> None:
    grant = settings.gate_archive_990_grant
    if (
        grant not in GRANTS
        or settings.gate_env != "production"
        or settings.gate_workspace_id != "mark-personal"
        or not settings.dropbox_call_account_id
        or settings.gate_watch_voice_workspace_key != settings.gate_workspace_id
        or not settings.gate_watch_voice_data_gate_approved
        or not settings.gate_telegram_voice_transcription_enabled
        or settings.gate_telegram_voice_transcription_model != _MODEL
        or settings.openai_api_base_url.rstrip("/") != "https://api.openai.com/v1"
        or not settings.openai_api_key.get_secret_value()
        or not _CUT < datetime.now(UTC) < _EXPIRES
    ):
        return
    try:
        if transcription_workload_identity(settings.openai_api_base_url) is None:
            return
        async with sessions.begin() as s:
            wid = await s.scalar(
                select(Workspace.id).where(
                    Workspace.key == "mark-personal", Workspace.is_active.is_(True)
                )
            )
            if wid is None:
                return
            if grant == _REMAINING:
                if not await _start_remaining(s, wid, settings.dropbox_call_account_id):
                    return
            elif not await claim(s, wid, _RUN):
                return
            items = await inventory(s, settings.dropbox_call_account_id, grant)
        state = "complete"
        for item in items:
            outcome = await _one(settings, sessions, http, item)
            if outcome not in ("ok", "existing"):
                state = outcome
                break
            await asyncio.sleep(0.25)
        async with sessions.begin() as s:
            receipt = await s.get(OpenAIAction, (wid, _RUN))
            if receipt:
                receipt.state = state
    except Exception as exc:
        _LOG.error("archive990_stopped_without_retry class=%s", type(exc).__name__)
