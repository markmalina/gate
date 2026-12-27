"""Small immutable startup views. None of these switches authorizes an operation."""

from dataclasses import dataclass

from app.core.config import Settings


@dataclass(frozen=True, slots=True)
class BusinessSwitches:
    """Raw global and account switches, before per-operation checks."""

    enabled: bool
    ru: bool
    by: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> "BusinessSwitches":
        return cls(
            enabled=settings.gate_send_enabled,
            ru=settings.gate_account_ru_send_enabled,
            by=settings.gate_account_by_send_enabled,
        )


@dataclass(frozen=True, slots=True)
class TelegramWorkers:
    telegram: bool
    sequences: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> "TelegramWorkers":
        return cls(
            telegram=settings.gate_telegram_worker_enabled,
            sequences=settings.gate_reply_sequence_worker_enabled,
        )


@dataclass(frozen=True, slots=True)
class WatchWake:
    """Presence of a signal is not admission to a paid transcription."""

    webhook: bool
    updates: bool
    archive: bool
    transcription: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> "WatchWake":
        webhook = getattr(settings, "gate_watch_webhook_enabled", False)
        archive = webhook and getattr(settings, "gate_watch_webhook_archive_enabled", False)
        return cls(
            webhook=webhook,
            updates=getattr(settings, "gate_watch_mark_updates_enabled", False),
            archive=archive,
            transcription=archive and bool(
                settings.gate_watch_webhook_transcription_admission.get_secret_value()
            ),
        )
