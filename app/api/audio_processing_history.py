"""The common readback of audio milestones in owner-scoped Gate tools."""

from typing import Any

from app.application.audio_stages import AudioStages, audio_stages

_TIME_FIELDS = ("received_at", "queued_at", "recognition_started_at", "text_saved_at", "stopped_at")
_DURATION_FIELDS = ("queue_wait_seconds", "recognition_seconds")

AUDIO_PROCESSING_HISTORY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **{name: {"type": ["string", "null"], "format": "date-time"} for name in _TIME_FIELDS},
        **{name: {"type": ["number", "null"], "minimum": 0} for name in _DURATION_FIELDS},
        "stop_reason": {"type": ["string", "null"], "maxLength": 128},
    },
    "required": [*_TIME_FIELDS, *_DURATION_FIELDS, "stop_reason"],
    "additionalProperties": False,
}


def watch_processing_history(recording: Any) -> dict[str, Any]:
    return _public_history(audio_stages(recording, "watch"))


def call_processing_history(recording: Any) -> dict[str, Any]:
    return _public_history(audio_stages(recording, "call"))


def telegram_processing_history(recording: Any) -> dict[str, Any]:
    return _public_history(audio_stages(recording, "telegram"))


def audio_processing_history(
    recording: Any,
    *,
    legacy_saved_at_is_reliable: bool = False,
    legacy_stop_reason: str | None = None,
) -> dict[str, Any]:
    return _public_history(audio_stages(
        recording, "legacy",
        legacy_saved_at_is_reliable=legacy_saved_at_is_reliable,
        legacy_stop_reason=legacy_stop_reason,
    ))


def _public_history(stages: AudioStages) -> dict[str, str | float | None]:
    # The published schema is closed. New internal evidence stays private.
    return {
        "received_at": stages.received.isoformat() if stages.received is not None else None,
        "queued_at": stages.queued.isoformat() if stages.queued is not None else None,
        "recognition_started_at": stages.started.isoformat() if stages.started else None,
        "text_saved_at": stages.saved.isoformat() if stages.saved is not None else None,
        "stopped_at": stages.stopped.isoformat() if stages.stopped is not None else None,
        "stop_reason": stages.stop_reason,
        "queue_wait_seconds": stages.queue_wait_seconds,
        "recognition_seconds": stages.recognition_seconds,
    }
