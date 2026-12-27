"""Watch scheduler and compatibility imports for existing command callers."""

import asyncio
import logging

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.infrastructure.watch_voice_operations import (
    MAX_DURATION,
    PATH,
    RECOVERY_SOURCE_LIMIT,
    SOURCE_LIMIT,
    RecoveryVoiceNormalizer,
    StoredVoice,
    WatchVoiceError,
    ensure_cursor,
    issue_body,
    note_scope,
    operational_status,
    process_watch_voice,
    publish_note,
    resume_rejected_delivery,
    save_receipt,
    source_entry,
    store_entry,
    timestamp,
    transcribe_claimed_note,
    transcribe_note,
    validate_settings,
)

__all__ = [
    "MAX_DURATION",
    "PATH",
    "RECOVERY_SOURCE_LIMIT",
    "RecoveryVoiceNormalizer",
    "SOURCE_LIMIT",
    "StoredVoice",
    "WatchVoiceError",
    "ensure_cursor",
    "issue_body",
    "note_scope",
    "operational_status",
    "process_watch_voice",
    "publish_note",
    "resume_rejected_delivery",
    "run_watch_voice_worker_loop",
    "save_receipt",
    "source_entry",
    "store_entry",
    "timestamp",
    "transcribe_claimed_note",
    "transcribe_note",
    "validate_settings",
]

logger = logging.getLogger(__name__)


async def run_watch_voice_worker_loop(
    *, settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    if not settings.gate_watch_voice_enabled:
        return
    async with httpx.AsyncClient(timeout=60, follow_redirects=False) as http:
        while True:
            try:
                await process_watch_voice(settings, session_factory, http)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never log HTTP exception URLs, credentials, filenames or audio/text.
                logger.warning("Watch voice cycle deferred")
            await asyncio.sleep(settings.gate_watch_voice_poll_seconds)
