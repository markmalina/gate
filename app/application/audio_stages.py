"""Read-only timing evidence for one audio version, without media or transcript bodies."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

Source = Literal["call", "telegram", "watch", "legacy"]
Outcome = Literal["text", "no_speech", "rejected", "unknown"]
_STOP_REASON = re.compile(r"[a-z][a-z0-9_]{0,127}")
_STALE_CLAIM_REASONS = frozenset({
    "watch_voice_stale_transcription",
    "dropbox_call_interrupted_after_reservation",
    "telegram_voice_stale_transcription",
})


def _utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _duration(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds(), 3)


@dataclass(frozen=True, slots=True)
class AudioStages:
    source: Source
    received: datetime | None
    queued: datetime | None
    started: datetime | None
    saved: datetime | None
    stopped: datetime | None
    stop_reason: str | None
    outcome: Outcome
    delivered: datetime | None
    recovery_authorized: datetime | None
    reused_text: bool

    @property
    def queue_wait_seconds(self) -> float | None:
        return _duration(self.queued, self.started)

    @property
    def recognition_seconds(self) -> float | None:
        # Keep the existing MCP definition. Lease expiry is not a recognition end.
        end = self.saved or (
            self.stopped if self.stop_reason not in _STALE_CLAIM_REASONS else None
        )
        return _duration(self.started, end)

    def intervals(self) -> dict[str, float | None]:
        """Intervals can overlap. There is no separate timestamp for a database write."""
        return {
            "received_to_queue": _duration(self.received, self.queued),
            "queue_to_start": self.queue_wait_seconds,
            "recognition": self.recognition_seconds,
            "received_to_saved": _duration(self.received, self.saved),
            "saved_to_delivery": _duration(self.saved, self.delivered),
            "recovery_authorization_to_start": _duration(self.recovery_authorized, self.started),
        }


def audio_stages(
    recording: object, source: Source, *,
    legacy_saved_at_is_reliable: bool = False,
    legacy_stop_reason: str | None = None,
) -> AudioStages:
    """Consume only milestones from the scoped row. Never load audio or infer a new attempt."""
    received = _utc(getattr(recording, "received_at", None))
    saved = _utc(getattr(recording, "text_saved_at", None))
    state = code = None
    delivered = authorized = None
    has_text = reused = False
    if source != "legacy":
        watch = source == "watch"
        state = getattr(recording, "transcription_state" if watch else "transcription_status", None)
        code = getattr(recording, "last_error" if watch else "transcription_reason_code", None)
        body = getattr(recording, "transcript" if watch else "transcript_text", None)
        has_text = isinstance(body, str) and bool(body) and not body.isspace()
        reused = source == "call" and code == "audio_identical_source_reused"
        # Historic Telegram timestamps could denote receipt or start, never proof of saving.
        legacy_saved_at_is_reliable = (
            source != "telegram" and state == "transcribed" and bool(body) and not reused
        )
        if state in {"rejected", "unknown", "disabled"}:
            legacy_stop_reason = code
        if watch and getattr(recording, "delivery_state", None) == "delivered":
            delivered = _utc(getattr(recording, "delivered_at", None))
        if source == "telegram":
            authorized = _utc(getattr(recording, "transcription_recovery_authorized_at", None))
    if saved is None and legacy_saved_at_is_reliable:
        legacy_saved = _utc(getattr(recording, "transcribed_at", None))
        if legacy_saved is not None and (received is None or legacy_saved >= received):
            saved = legacy_saved
    reason = getattr(recording, "transcription_stop_reason", None) or legacy_stop_reason
    safe_reason = reason if isinstance(reason, str) and _STOP_REASON.fullmatch(reason) else None
    outcome: Outcome = "unknown"
    if state == "transcribed" and has_text:
        outcome = "text"
    elif state == "rejected" and not has_text:
        outcome = "no_speech" if safe_reason == "telegram_voice_no_speech" else "rejected"
    return AudioStages(
        source=source,
        received=received,
        queued=_utc(getattr(recording, "transcription_queued_at", None)),
        started=_utc(getattr(recording, "recognition_started_at", None)),
        saved=saved,
        stopped=_utc(getattr(recording, "transcription_stopped_at", None)),
        stop_reason=safe_reason,
        outcome=outcome,
        delivered=delivered,
        recovery_authorized=authorized,
        reused_text=reused and outcome == "text",
    )


@dataclass(frozen=True, slots=True)
class Coverage:
    total: int
    unknown: int


def interval_coverage(rows: Iterable[AudioStages]) -> dict[str, Coverage]:
    """One already scoped, distinct row per source version. No retention of individual values."""
    total = 0
    missing: dict[str, int] = {}
    for row in rows:
        total += 1
        for name, seconds in row.intervals().items():
            missing[name] = missing.get(name, 0) + int(seconds is None)
    return {name: Coverage(total, unknown) for name, unknown in missing.items()}
