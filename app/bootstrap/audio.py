"""Compose Watch wake signals without starting any consumer."""

import asyncio
from dataclasses import dataclass

from app.core.config import Settings


@dataclass(frozen=True, slots=True)
class WatchSignals:
    enabled: bool
    mark: asyncio.Event
    update: asyncio.Event | None
    archive: asyncio.Event | None
    transcription: asyncio.Event | None


def build_watch_signals(settings: Settings) -> WatchSignals:
    watch_wake_enabled = getattr(settings, "gate_watch_webhook_enabled", False)
    watch_mark_wake = asyncio.Event()
    watch_update_wake = (
        watch_mark_wake if getattr(settings, "gate_watch_mark_updates_enabled", False) else None
    )
    watch_archive_wake = (
        asyncio.Event()
        if watch_wake_enabled and getattr(settings, "gate_watch_webhook_archive_enabled", False)
        else None
    )
    watch_transcription_wake = (
        asyncio.Event()
        if watch_archive_wake is not None
        and settings.gate_watch_webhook_transcription_admission.get_secret_value()
        else None
    )
    return WatchSignals(
        watch_wake_enabled,
        watch_mark_wake,
        watch_update_wake,
        watch_archive_wake,
        watch_transcription_wake,
    )
