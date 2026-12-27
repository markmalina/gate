"""Compose Watch wake signals without starting any consumer."""

import asyncio
from dataclasses import dataclass

from app.core.config import Settings
from app.core.config_profiles import WatchWake


@dataclass(frozen=True, slots=True)
class WatchSignals:
    enabled: bool
    mark: asyncio.Event
    update: asyncio.Event | None
    archive: asyncio.Event | None
    transcription: asyncio.Event | None


def build_watch_signals(settings: Settings) -> WatchSignals:
    profile = WatchWake.from_settings(settings)
    mark = asyncio.Event()
    return WatchSignals(
        enabled=profile.webhook,
        mark=mark,
        update=mark if profile.updates else None,
        archive=asyncio.Event() if profile.archive else None,
        transcription=asyncio.Event() if profile.transcription else None,
    )
