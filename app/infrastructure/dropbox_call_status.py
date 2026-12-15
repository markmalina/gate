"""Read-only, scoped Dropbox intake diagnostics without audio or source identifiers."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

_SAFE_ERRORS = frozenset(
    {
        "dropbox_call_worker_failed",
        "dropbox_call_download_limit_exceeded",
        "dropbox_call_download_size_mismatch",
        "dropbox_call_duration_unknown",
        "dropbox_call_duration_probe_failed",
        "dropbox_call_media_unreadable",
        "dropbox_call_archive_integrity_failed",
        "dropbox_call_revision_superseded",
        "dropbox_call_duration_exceeded",
        "dropbox_call_duration_recovered",
        "dropbox_call_recovery_prior_reservation",
        "dropbox_call_interrupted_after_reservation",
        "dropbox_call_file_id_invalid",
        "dropbox_call_filename_invalid",
        "dropbox_call_path_invalid",
        "dropbox_call_path_outside_inbox",
        "dropbox_call_processing",
        "dropbox_call_processing_v14",
        "telegram_voice_transcribed",
        "telegram_voice_no_speech",
        "dropbox_call_processing_v15",
        "audio_identical_source_reused",
        "telegram_voice_audio_invalid",
        "telegram_voice_audio_coverage_mismatch",
        "telegram_voice_part_duration_invalid",
        "telegram_voice_normalization_timeout",
        "billing_hard_limit_exceeded",
        "billing_settlement_exceeds_reservation",
        "dropbox_call_recording_missing",
        "dropbox_call_revision_invalid",
        "dropbox_call_size_invalid",
        "dropbox_call_state_missing",
        "dropbox_call_inbox_path_invalid",
        "dropbox_call_app_key_missing",
        "dropbox_call_app_secret_missing",
        "dropbox_call_refresh_token_missing",
        "dropbox_call_account_id_missing",
        "dropbox_call_openai_key_missing",
        "dropbox_call_oauth_transport_failed",
        "dropbox_call_oauth_rejected",
        "dropbox_call_oauth_invalid",
        "dropbox_call_identity_transport_failed",
        "dropbox_call_identity_rejected",
        "dropbox_call_identity_invalid",
        "dropbox_call_identity_mismatch",
        "dropbox_call_delta_transport_failed",
        "dropbox_call_delta_rejected",
        "dropbox_call_delta_invalid",
        "dropbox_call_download_transport_failed",
        "dropbox_call_download_rejected",
        "dropbox_call_download_invalid",
        "openai_transcription_workload_identity_unavailable",
        "openai_transcription_quota_unavailable",
        "openai_project_budget_denied",
        "openai_project_settlement_unknown",
        "openai_transcription_rate_limited",
        "openai_transcription_response_unknown",
        "openai_transcription_transport_unknown",
        "openai_transcription_rejected_http_400",
        "billing_reservation_replayed",
    }
)
_SAFE_STATUSES = frozenset(
    {"received", "disabled", "rejected", "transcribed", "unknown", "processing",
     "recovery_v14", "recovery_v15"}
)


def _safe_error(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in _SAFE_ERRORS else "unclassified_error"


def _timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return None


async def dropbox_call_operational_status(
    session: AsyncSession,
    *,
    workspace_key: str,
    configured_workspace: str,
    account_id: str,
    project_ids: frozenset[str],
    intake_project_allowed: bool,
    enabled: bool,
    configuration: dict[str, bool],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Inspect persisted state only; never poll Dropbox or call a provider.

    The account-global inbox is visible only to the configured owner workspace
    with access to the intake project. Archive rows additionally retain their
    individual project and source-account fences.
    """

    result: dict[str, Any] = {
        "scope_allowed": False,
        "enabled": False,
        "configuration": {},
        "inbox": None,
        "recent_recordings": [],
        "incomplete_recordings": [],
        "archive_counts": {
            "total": 0, "completed": 0, "superseded": 0, "incomplete": 0,
        },
        "incomplete_truncated": False,
        "no_speech_count": 0,
        "requires_attention_count": 0,
        "record_limit": 20,
        "private_content_exposed": False,
        "provider_calls": 0,
        "mutation_allowed": False,
    }
    if workspace_key != configured_workspace or not project_ids or not intake_project_allowed:
        return result, {}
    result.update(scope_allowed=True, enabled=enabled, configuration=configuration)
    if not account_id:
        return result, {}

    state_result = await session.execute(
        text(
            "SELECT cursor IS NOT NULL AS cursor_present, backfill_version, pending, "
            "attempt_count, next_attempt_at, last_error_code, webhook_received_at, "
            "updated_at FROM dropbox_call_inbox_states WHERE account_id = :account_id"
        ),
        {"account_id": account_id},
    )
    state = state_result.mappings().one_or_none()
    if state is not None:
        result["inbox"] = {
            "cursor_present": bool(state["cursor_present"]),
            "backfill_version": state["backfill_version"],
            "pending": bool(state["pending"]),
            "attempt_count": state["attempt_count"],
            "next_attempt_at": _timestamp(state["next_attempt_at"]),
            "last_error_code": _safe_error(state["last_error_code"]),
            "webhook_received_at": _timestamp(state["webhook_received_at"]),
            # This is state activity, not necessarily a successful poll/heartbeat.
            "state_updated_at": _timestamp(state["updated_at"]),
        }

    parameters = {
        "workspace_key": workspace_key, "account_id": account_id,
        "project_ids": sorted(project_ids),
    }
    scope = (
        "FROM phone_call_recordings WHERE workspace_key = :workspace_key "
        "AND source_account_id = :account_id "
        "AND CAST(project_id AS VARCHAR) IN :project_ids "
    )
    complete = "transcription_status = 'transcribed' AND transcript_text IS NOT NULL"
    no_speech = ("transcription_status = 'rejected' "
                 "AND transcription_reason_code = 'telegram_voice_no_speech'")
    superseded = ("transcription_status = 'rejected' "
                  "AND transcription_reason_code = 'dropbox_call_revision_superseded'")
    # Keep empty reasons and out-of-allowlist strings in fixed public buckets.
    # One grouped read covers the archive, independent of the per-record limit.
    incomplete = f"(CASE WHEN ({complete}) OR ({superseded}) THEN 0 ELSE 1 END) = 1"
    safe_reason = (
        f"CASE WHEN {incomplete} THEN CASE "
        "WHEN COALESCE(transcription_reason_code, '') = '' THEN 'unspecified' "
        "WHEN transcription_reason_code IN :safe_errors THEN transcription_reason_code "
        "ELSE 'unclassified_error' END END"
    )
    counts = (await session.execute(
        text(
            f"SELECT {safe_reason} AS reason, count(*) AS total, "
            f"SUM(CASE WHEN {complete} THEN 1 ELSE 0 END) AS completed, "
            f"SUM(CASE WHEN {no_speech} THEN 1 ELSE 0 END) AS no_speech, "
            f"SUM(CASE WHEN {superseded} THEN 1 ELSE 0 END) AS superseded "
            + scope + "GROUP BY 1"
        ).bindparams(
            bindparam("project_ids", expanding=True),
            bindparam("safe_errors", expanding=True),
        ),
        {**parameters, "safe_errors": sorted(_SAFE_ERRORS)},
    )).mappings().all()
    total = sum(int(row["total"]) for row in counts)
    completed = sum(int(row["completed"]) for row in counts)
    superseded_count = sum(int(row["superseded"]) for row in counts)
    no_speech_count = sum(int(row["no_speech"]) for row in counts)
    missing = total - completed - superseded_count
    result["archive_counts"] = {
        "total": total, "completed": completed,
        "superseded": superseded_count, "incomplete": missing,
    }
    incomplete_reason_counts = {
        row["reason"]: int(row["total"]) for row in counts if row["reason"] is not None
    }
    result["incomplete_truncated"] = missing > 100
    result["no_speech_count"] = no_speech_count
    result["requires_attention_count"] = missing - no_speech_count
    for key, tail in (
        ("recent_recordings", "ORDER BY received_at DESC, id DESC LIMIT 20"),
        ("incomplete_recordings", f"AND {incomplete} "
         "ORDER BY received_at ASC, id ASC LIMIT 100"),
    ):
        recordings_result = await session.execute(
            text(
                "SELECT id, source_file_id, source_revision, size_bytes, received_at, "
                "created_at, transcription_status, transcription_reason_code, transcribed_at, "
                "transcript_text IS NOT NULL AS transcript_present, summary_status "
                + scope + tail
            ).bindparams(bindparam("project_ids", expanding=True)), parameters,
        )
        for row in recordings_result.mappings():
            source_key = f"{row['source_file_id']}\n{row['source_revision']}".encode()
            result[key].append(
                {
                    "recording_id": str(row["id"]),
                    "source_revision_sha256": hashlib.sha256(source_key).hexdigest(),
                    "size_bytes": row["size_bytes"],
                    "received_at": _timestamp(row["received_at"]),
                    "created_at": _timestamp(row["created_at"]),
                    "transcription_status": (
                        row["transcription_status"]
                        if row["transcription_status"] in _SAFE_STATUSES
                        else "other"
                    ),
                    "transcription_reason_code": _safe_error(row["transcription_reason_code"]),
                    "transcribed_at": _timestamp(row["transcribed_at"]),
                    "transcript_present": bool(row["transcript_present"]),
                    "summary_status": (
                        row["summary_status"]
                        if row["summary_status"] in {None, "pending", "summarized", "failed"}
                        else "other"
                    ),
                }
            )
    return result, incomplete_reason_counts
