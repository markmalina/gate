import json
from pathlib import Path

from app.infrastructure.openai_transcription import (
    WATCH_BENCHMARK_MAX_SECONDS,
    WATCH_BENCHMARK_SHA256,
    WATCH_CANARY_MAX_BYTES,
    WATCH_CANARY_MAX_SECONDS,
    WATCH_CANARY_MICROUSD_PER_SECOND,
    WATCH_CANARY_MODEL,
    WATCH_CANARY_RESPONSE_MAX_BYTES,
)

ROOT = Path(__file__).parents[1]


def test_transcription_model_access_lock_is_accepted_and_bounded() -> None:
    lock = json.loads((ROOT / "model-access.lock").read_text(encoding="utf-8"))

    assert lock["status"] == "accepted"
    assert lock["skill"]["name"] == "use-model-access"
    assert lock["skill"]["id"] == "6a8c4f8397088191bdda343824817fe2"
    assert lock["project_policy"] == {
        "path": "docs/policies/GATE_TRANSCRIPTION_MODEL_ACCESS_POLICY.md",
        "version": "gate-transcription-model-access-v4",
    }
    assert lock["feature_default"] is False
    assert lock["endpoint"] == "https://api.openai.com/v1/audio/transcriptions"
    assert lock["models"] == [
        "gpt-4o-mini-transcribe",
        "gpt-4o-transcribe",
    ]
    assert lock["automatic_retry_count"] == 0
    assert lock["max_source_bytes"] == 100 * 1024 * 1024
    assert lock["max_part_bytes"] == 25_000_000
    assert lock["max_parts"] == 20
    assert lock["monthly_hard_limit_microusd"] == 8_000_000
    assert lock["retention"]["zero_data_retention_claimed"] is False
    assert lock["watch_model_canary"] == {
        "model": WATCH_CANARY_MODEL,
        "default": False,
        "requires_exact_owner_release_and_recording_grant": True,
        "certificate_authentication_required": True,
        "max_source_bytes": WATCH_CANARY_MAX_BYTES,
        "max_source_seconds": WATCH_CANARY_MAX_SECONDS,
        "max_reported_seconds": WATCH_CANARY_MAX_SECONDS + 1,
        "max_response_bytes": WATCH_CANARY_RESPONSE_MAX_BYTES,
        "max_recordings_per_grant": 1,
        "max_provider_calls_per_grant": 1,
        "pricing_microusd_per_second": WATCH_CANARY_MICROUSD_PER_SECOND,
    }
    assert lock["watch_model_quality_benchmark"] == {
        "sha256": WATCH_BENCHMARK_SHA256,
        "max_source_seconds": WATCH_BENCHMARK_MAX_SECONDS,
        "max_reported_seconds": WATCH_BENCHMARK_MAX_SECONDS + 1,
        "requires_exact_owner_release_and_recording_grant": True,
        "max_provider_calls": 1,
    }


def test_transcription_policy_matches_runtime_constants() -> None:
    application = (
        ROOT / "app" / "application" / "telegram_voice_transcription.py"
    ).read_text(encoding="utf-8")
    from app.application.telegram_voice_transcription import MAX_SOURCE_AUDIO_BYTES
    from app.infrastructure import dropbox_audio
    from app.worker import dropbox_calls

    download = (
        ROOT / "app" / "infrastructure" / "dropbox_audio.py"
    ).read_text(encoding="utf-8")
    adapter = (
        ROOT / "app" / "infrastructure" / "openai_transcription.py"
    ).read_text(encoding="utf-8")

    assert "MAX_SOURCE_AUDIO_BYTES = 100 * 1024 * 1024" in application
    assert "MAX_TRANSCRIPTION_PARTS = 20" in application
    assert "OPENAI_TRANSCRIPTION_LIMIT_BYTES = 25_000_000" in application
    assert "DROPBOX_CALL_DOWNLOAD_LIMIT_BYTES = MAX_SOURCE_AUDIO_BYTES" in download
    assert dropbox_audio.DROPBOX_CALL_DOWNLOAD_LIMIT_BYTES == MAX_SOURCE_AUDIO_BYTES
    assert dropbox_calls.DROPBOX_CALL_DOWNLOAD_LIMIT_BYTES == MAX_SOURCE_AUDIO_BYTES
    assert MAX_SOURCE_AUDIO_BYTES == 100 * 1024 * 1024
    assert '"gpt-4o-mini-transcribe"' in adapter
    assert '"gpt-4o-transcribe"' in adapter
    assert "timeout_seconds: float = 60" in adapter
