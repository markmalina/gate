"""E3 read-only evidence. No database, worker, transport or provider."""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from app.api.audio_processing_history import (
    AUDIO_PROCESSING_HISTORY_SCHEMA,
    audio_processing_history,
    call_processing_history,
    telegram_processing_history,
    watch_processing_history,
)
from app.application.audio_stages import Coverage, audio_stages, interval_coverage

T = datetime(2026, 12, 12, 10, tzinfo=UTC)
SECOND = timedelta(seconds=1)
PRIVATE = "synthetic transcript must not enter timing evidence"
READERS = {
    "call": call_processing_history,
    "telegram": telegram_processing_history,
    "watch": watch_processing_history,
}


class Row(SimpleNamespace):
    @property
    def data(self):
        raise AssertionError("timing must not load media")


def recorded(source, state="transcribed", body=PRIVATE, reason=None, **marks):
    if source == "watch":
        return Row(transcription_state=state, transcript=body, last_error=reason, **marks)
    return Row(
        transcription_status=state, transcript_text=body, transcription_reason_code=reason, **marks
    )


@pytest.mark.parametrize("source", READERS)
def test_original_mcp_shape_and_utc_semantics(source):
    row = recorded(
        source,
        received_at=T.replace(tzinfo=None),
        transcription_queued_at=(T + SECOND).astimezone(timezone(timedelta(hours=3))),
        recognition_started_at=T + 3 * SECOND,
        text_saved_at=T + 7 * SECOND,
        delivery_state="delivered",
        delivered_at=T + 9 * SECOND,
        transcription_recovery_authorized_at=T + 2 * SECOND,
    )
    before = vars(row).copy()
    stages = audio_stages(row, source)
    assert stages.outcome == "text"
    assert PRIVATE not in repr(stages)
    assert stages.intervals() == {
        "received_to_queue": 1,
        "queue_to_start": 2,
        "recognition": 4,
        "received_to_saved": 7,
        "saved_to_delivery": 2 if source == "watch" else None,
        "recovery_authorization_to_start": 1 if source == "telegram" else None,
    }
    history = READERS[source](row)
    assert history == {
        "received_at": T.isoformat(),
        "queued_at": (T + SECOND).isoformat(),
        "recognition_started_at": (T + 3 * SECOND).isoformat(),
        "text_saved_at": (T + 7 * SECOND).isoformat(),
        "stopped_at": None,
        "stop_reason": None,
        "queue_wait_seconds": 2.0,
        "recognition_seconds": 4.0,
    }
    assert set(history) == set(AUDIO_PROCESSING_HISTORY_SCHEMA["required"])
    assert AUDIO_PROCESSING_HISTORY_SCHEMA["additionalProperties"] is False
    assert vars(row) == before


@pytest.mark.parametrize("source", READERS)
def test_legacy_claim_is_not_a_telegram_save_and_reuse_is_not_recognition(source):
    row = recorded(source, received_at=T, transcribed_at=T + SECOND)
    stamp = None if source == "telegram" else (T + SECOND).isoformat()
    assert READERS[source](row)["text_saved_at"] == stamp
    row.transcribed_at = T - SECOND
    assert READERS[source](row)["text_saved_at"] is None
    if source == "call":
        row.transcribed_at = T + SECOND
        row.transcription_reason_code = "audio_identical_source_reused"
        stages = audio_stages(row, source)
        assert stages.reused_text and stages.saved is None and stages.recognition_seconds is None
        row.text_saved_at = T + 2 * SECOND
        assert audio_stages(row, source).intervals()["received_to_saved"] == 2


@pytest.mark.parametrize("source", READERS)
def test_silence_requires_explicit_outcome_and_cannot_be_inferred_from_missing_text(source):
    for body in (None, "", "  "):
        assert audio_stages(recorded(source, body=body), source).outcome == "unknown"
    silent = recorded(source, "rejected", None, "telegram_voice_no_speech")
    assert audio_stages(silent, source).outcome == "no_speech"
    silent.transcription_stop_reason = "quota"
    assert audio_stages(silent, source).outcome == "rejected"
    inconsistent = recorded(source, "rejected", PRIVATE, "telegram_voice_no_speech")
    assert audio_stages(inconsistent, source).outcome == "unknown"


@pytest.mark.parametrize(("source", "stale"), [
    ("watch", "watch_voice_stale_transcription"),
    ("call", "dropbox_call_interrupted_after_reservation"),
    ("telegram", "telegram_voice_stale_transcription"),
])
def test_stale_claim_and_backwards_intervals_have_no_duration(source, stale):
    row = recorded(
        source, "unknown", None, stale,
        received_at=T,
        transcription_queued_at=T + SECOND,
        recognition_started_at=T,
        transcription_stopped_at=T + 100 * SECOND,
    )
    result = READERS[source](row)
    assert result["queue_wait_seconds"] is result["recognition_seconds"] is None
    assert result["stop_reason"] == stale
    assert audio_stages(row, source).outcome == "unknown"


def test_incomplete_delivery_and_authorization_alone_are_not_finished_attempts():
    pending = recorded(
        "watch", text_saved_at=T, delivery_state="pending", delivered_at=T + SECOND, next_part=1
    )
    retry = recorded("telegram", "unknown", None, transcription_recovery_authorized_at=T)
    observed = [audio_stages(pending, "watch"), audio_stages(retry, "telegram")]
    assert observed[0].delivered is None and observed[1].recovery_authorized == T
    assert observed[1].started is None
    assert all(value == Coverage(2, 2) for value in interval_coverage(observed).values())
    retry.recognition_started_at = T
    observed[1] = audio_stages(retry, "telegram")
    coverage = interval_coverage(iter(observed))
    assert coverage["recovery_authorization_to_start"] == Coverage(2, 1)
    assert coverage["saved_to_delivery"] == Coverage(2, 2)
    assert observed[1].intervals()["recovery_authorization_to_start"] == 0
    assert interval_coverage([]) == {}


def test_early_watch_card_and_saved_work_text_keep_legacy_projection():
    early = audio_processing_history(Row(received_at=T))
    assert early["received_at"] == T.isoformat()
    assert sum(value is not None for value in early.values()) == 1
    saved = audio_processing_history(
        Row(received_at=T, text_saved_at=T + SECOND), legacy_stop_reason="do not disclose"
    )
    assert saved["text_saved_at"] == (T + SECOND).isoformat()
    assert saved["stop_reason"] is saved["recognition_seconds"] is None
