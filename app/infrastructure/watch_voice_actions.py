"""Private Mark Actions job: verified binding → one note → one publication part."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.watch_diary import OWNER_ID, REPOSITORY, REPOSITORY_ID
from app.core.watch_voice_actions_oidc import WORKFLOW_PATH
from app.infrastructure import watch_voice_operations as commands
from app.infrastructure.dropbox_audio import _refresh_access_token, _verify_account_id
from app.infrastructure.watch_mark_updates import mark_publication_source
from app.infrastructure.watch_voice_github import MarkInboxClient, WatchVoiceError
from app.infrastructure.watch_voice_post_payment import continue_note
from app.infrastructure.watch_voice_recovery import (
    RECOVERY_ERRORS,
    _utc,
    authorized_at,
    recover_note,
)
from app.infrastructure.watch_voice_w1 import W1Admission
from app.models.watch_voice import (
    WatchEarlyCard,
    WatchEarlyCursor,
    WatchVoiceCursor,
    WatchVoiceDrainRun,
    WatchVoiceNote,
    WatchVoiceRecoveryClaim,
)

BINDING_PATH = ".gate/watch-voice-binding.json"
BOT_WRITER = "github-actions[bot]"


def result(kind: str, **counts: int) -> dict[str, Any]:
    return {
        "schema": "watch-voice-drain.v1",
        "result": kind,
        "considered": counts.get("considered", 0),
        "published_parts": counts.get("published_parts", 0),
        "delivered": counts.get("delivered", 0),
        "reconciled": counts.get("reconciled", 0),
        "private_content_exposed": False,
    }


class ActionsInboxClient(MarkInboxClient):
    """A request-local job credential; fixed bot-author receipt validation."""

    def __init__(self, http: httpx.AsyncClient, token: str) -> None:
        super().__init__(http, token, BOT_WRITER)

    async def _get(self, path: str) -> Any:
        try:
            response = await self.http.get(
                "https://api.github.com" + path,
                headers=self.headers,
                follow_redirects=False,
            )
            if response.status_code != 200:
                raise WatchVoiceError("watch_voice_actions_read_rejected")
            if len(response.content) > 262_144:
                raise WatchVoiceError("watch_voice_actions_read_limit")
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise WatchVoiceError("watch_voice_actions_read_unavailable") from None

    async def file(self, path: str, sha: str, *, maximum: int) -> bytes:
        obj = await self._get(f"/repos/{REPOSITORY}/contents/{path}?ref={sha}")
        if (
            not isinstance(obj, dict)
            or obj.get("type") != "file"
            or obj.get("path") != path
            or obj.get("encoding") != "base64"
            or type(obj.get("size")) is not int
            or not 0 < obj["size"] <= maximum
            or not isinstance(obj.get("content"), str)
        ):
            raise WatchVoiceError("watch_voice_actions_file_invalid")
        try:
            data = base64.b64decode("".join(obj["content"].split()), validate=True)
        except (ValueError, TypeError):
            raise WatchVoiceError("watch_voice_actions_file_invalid") from None
        if len(data) != obj["size"] or len(data) > maximum:
            raise WatchVoiceError("watch_voice_actions_file_invalid")
        return data

    async def preflight_actions(self, claims: dict[str, Any], workflow_pin: str) -> dict[str, Any]:
        repo = await self._get(f"/repos/{REPOSITORY}")
        if (
            not isinstance(repo, dict)
            or repo.get("full_name") != REPOSITORY
            or repo.get("id") != REPOSITORY_ID
            or not isinstance(repo.get("owner"), dict)
            or repo["owner"].get("id") != OWNER_ID
            or repo["owner"].get("login") != "markmalina"
            or repo.get("private") is not True
            or repo.get("archived") is not False
            or repo.get("has_issues") is not True
            or repo.get("default_branch") != "main"
        ):
            raise WatchVoiceError("watch_voice_actions_private_target_mismatch")
        main = await self._get(f"/repos/{REPOSITORY}/git/ref/heads/main")
        if (
            not isinstance(main, dict)
            or not isinstance(main.get("object"), dict)
            or main["object"].get("sha") != claims["sha"]
        ):
            raise WatchVoiceError("watch_voice_actions_stale_main")
        run = await self._get(f"/repos/{REPOSITORY}/actions/runs/{claims['run_id']}")
        if (
            not isinstance(run, dict)
            or str(run.get("id")) != claims["run_id"]
            or run.get("head_sha") != claims["sha"]
            or run.get("head_branch") != "main"
            or run.get("run_attempt") != 1
            or run.get("path") != WORKFLOW_PATH
            or run.get("event") != claims["event_name"]
            or run.get("status") != "in_progress"
        ):
            raise WatchVoiceError("watch_voice_actions_run_mismatch")
        workflow = await self.file(WORKFLOW_PATH, claims["sha"], maximum=32_768)
        if hashlib.sha256(workflow).hexdigest() != workflow_pin:
            raise WatchVoiceError("watch_voice_actions_workflow_mismatch")
        try:
            binding = json.loads(await self.file(BINDING_PATH, claims["sha"], maximum=2_048))
        except (ValueError, UnicodeError):
            raise WatchVoiceError("watch_voice_actions_binding_invalid") from None
        return validate_binding(binding)


def validate_binding(binding: object) -> dict[str, Any]:
    if not isinstance(binding, dict):
        raise WatchVoiceError("watch_voice_actions_binding_invalid")
    scope = binding.get("scope")
    required = {"schema", "enabled", "workspace_key", "scope"}
    required |= (
        {"file_id", "revision"}
        if scope in {"initial-exact", "initial-quota-probe", "initial-post-payment"}
        else {"accepted_initial_event_id"}
    )
    if scope == "initial-quota-probe":
        required |= {
            "event_id",
            "expected_audio_sha256",
            "expected_error",
            "owner_quota_probe",
            "authorized_at",
            "provider_cause",
        }
    if scope == "initial-post-payment":
        required |= {
            "event_id",
            "expected_audio_sha256",
            "expected_error",
            "owner_post_payment",
            "authorized_at",
            "provider_cause",
        }
    if (
        set(binding) != required
        or binding.get("schema") != "watch-voice-binding.v1"
        or binding.get("enabled") is not True
        or binding.get("workspace_key") != "mark-personal"
        or scope
        not in {"initial-exact", "future-only", "initial-quota-probe", "initial-post-payment"}
    ):
        raise WatchVoiceError("watch_voice_actions_binding_invalid")
    if scope in {"initial-exact", "initial-quota-probe", "initial-post-payment"}:
        if (
            not isinstance(binding["file_id"], str)
            or re.fullmatch(r"id:[A-Za-z0-9_-]{1,252}", binding["file_id"]) is None
            or not isinstance(binding["revision"], str)
            or re.fullmatch(r"[a-f0-9]{1,255}", binding["revision"]) is None
        ):
            raise WatchVoiceError("watch_voice_actions_binding_invalid")
        if scope in {"initial-quota-probe", "initial-post-payment"}:
            if (
                binding[
                    "owner_quota_probe" if scope == "initial-quota-probe" else "owner_post_payment"
                ]
                is not True
                or binding["provider_cause"]
                != (
                    "insufficient_quota"
                    if scope == "initial-quota-probe"
                    else "credit_balance_exhausted"
                )
                or not isinstance(binding["expected_error"], str)
                or binding["expected_error"] not in RECOVERY_ERRORS
                or (
                    scope == "initial-post-payment"
                    and binding["expected_error"] != "openai_transcription_quota_unavailable"
                )
                or not isinstance(binding["event_id"], str)
                or re.fullmatch(r"[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", binding["event_id"])
                is None
                or not isinstance(binding["expected_audio_sha256"], str)
                or re.fullmatch(r"[a-f0-9]{64}", binding["expected_audio_sha256"]) is None
            ):
                raise WatchVoiceError("watch_voice_actions_binding_invalid")
            authorized_at(binding["authorized_at"])
    elif (
        not isinstance(binding["accepted_initial_event_id"], str)
        or re.fullmatch(
            r"[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", binding["accepted_initial_event_id"]
        )
        is None
    ):
        raise WatchVoiceError("watch_voice_actions_binding_invalid")
    return binding


async def bound_settings(
    settings: Settings,
    binding: dict[str, Any],
    factory: async_sessionmaker[AsyncSession],
    *,
    job_token: str,
) -> Settings:
    """Selectors exist only in protected private config and request-local memory."""
    if settings.gate_workspace_id != "mark-personal" or settings.gate_watch_voice_enabled:
        raise WatchVoiceError("watch_voice_actions_runtime_scope_mismatch")
    file_id, revision = "", ""
    if binding["scope"] in {"initial-exact", "initial-quota-probe", "initial-post-payment"}:
        file_id, revision = binding["file_id"], binding["revision"]
    else:
        async with factory() as session:
            note = await session.get(WatchVoiceNote, binding["accepted_initial_event_id"])
            cursor = await session.get(
                WatchVoiceCursor, (settings.gate_workspace_id, settings.dropbox_call_account_id)
            )
            if (
                note is None
                or note.workspace_key != settings.gate_workspace_id
                or note.account_id != settings.dropbox_call_account_id
                or note.transcription_state != "transcribed"
                or note.delivery_state != "delivered"
                or not note.issue_url
                or cursor is None
                or not cursor.cursor
            ):
                raise WatchVoiceError("watch_voice_actions_initial_acceptance_required")
    # Pydantic validates a fresh instance; the credential is never persisted.
    values = settings.model_dump()
    values.update(
        {
            "gate_watch_voice_enabled": True,
            "gate_watch_voice_data_gate_approved": True,
            "gate_watch_voice_workspace_key": "mark-personal",
            "gate_watch_voice_file_id": file_id,
            "gate_watch_voice_revision": revision,
            "gate_mark_github_token": job_token,
            "gate_mark_github_writer": BOT_WRITER,
        }
    )
    scoped = Settings(
        **{
            (field.validation_alias if isinstance(field.validation_alias, str) else name): values[
                name
            ]
            for name, field in Settings.model_fields.items()
        }
    )
    commands.validate_settings(scoped, require_stt=not settings.gate_watch_voice_early_cards_only)
    return scoped


async def claim_run(factory: async_sessionmaker[AsyncSession], claims: dict[str, Any]) -> bool:
    run_key = hashlib.sha256(f"github-mark-watch:{claims['run_id']}:1".encode()).hexdigest()
    jwt_key = hashlib.sha256(f"github-mark-watch-jti:{claims['jti']}".encode()).hexdigest()
    async with factory() as session:
        session.add(
            WatchVoiceDrainRun(run_key=run_key, jwt_key=jwt_key, claimed_at=datetime.now(UTC))
        )
        try:
            await session.commit()
            return True
        except IntegrityError:
            await session.rollback()
            return False


async def drain(
    *,
    settings: Settings,
    factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    claims: dict[str, Any],
    job_token: str,
) -> dict[str, Any]:
    admission = None
    if settings.gate_watch_voice_w1_enabled:
        try:
            admission = W1Admission.from_settings(settings)
        except (ValueError, TypeError, KeyError):
            raise WatchVoiceError("watch_voice_w1_admission_invalid") from None
        if not admission.active():
            raise WatchVoiceError("watch_voice_w1_admission_inactive")
    client = ActionsInboxClient(http, job_token)
    binding = await client.preflight_actions(
        claims, settings.gate_watch_voice_actions_workflow_sha256
    )
    if admission is not None and binding["scope"] != "future-only":
        raise WatchVoiceError("watch_voice_w1_future_only_required")
    if settings.gate_watch_voice_early_cards_only and (
        admission is not None or binding["scope"] != "future-only"
    ):
        raise WatchVoiceError("watch_voice_early_card_scope_mismatch")
    scoped = await bound_settings(settings, binding, factory, job_token=job_token)
    if not await claim_run(factory, claims):
        return result("replayed")
    if settings.gate_watch_voice_early_cards_only:
        from app.infrastructure.watch_voice_early_cards import run_early_cards

        return await run_early_cards(scoped, factory, http, client)
    # Do not let the legacy publisher create a second issue after an early-card
    # lane has been initialized. A future integration must share its receipts.
    async with factory() as session:
        early = await session.get(
            WatchEarlyCursor, (settings.gate_workspace_id, settings.dropbox_call_account_id)
        )
        if early is not None:
            raise WatchVoiceError("watch_voice_early_card_handoff_required")
    if admission is not None:
        # Always returns: never recovery, cursor initialization, stale sweep or scan.
        return await _process_w1_note(scoped, factory, http, client, admission)
    if binding["scope"] == "initial-quota-probe":
        recovered_note = await recover_note(
            scoped, factory, http, binding, authorization_sha=claims["sha"]
        )
        if recovered_note is None:
            return result("replayed")
        return await publish_result(factory, client, recovered_note)
    if binding["scope"] == "initial-post-payment":
        continued_note = await continue_note(
            scoped, factory, http, binding, authorization_sha=claims["sha"]
        )
        return await publish_result(factory, client, continued_note)
    await commands.ensure_cursor(scoped, factory)
    if binding["scope"] == "future-only":
        # Stable cutover excludes every preexisting archived/queued note. Commit
        # before intake, so a later outage cannot move the watermark past new notes.
        async with factory() as session:
            await session.execute(
                update(WatchVoiceCursor)
                .where(
                    WatchVoiceCursor.workspace_key == scoped.gate_workspace_id,
                    WatchVoiceCursor.account_id == scoped.dropbox_call_account_id,
                    WatchVoiceCursor.future_cutover_at.is_(None),
                )
                .values(future_cutover_at=datetime.now(UTC))
            )
            await session.commit()
    async with factory() as coordinator:
        state = await coordinator.scalar(
            select(WatchVoiceCursor)
            .where(
                WatchVoiceCursor.workspace_key == scoped.gate_workspace_id,
                WatchVoiceCursor.account_id == scoped.dropbox_call_account_id,
            )
            .with_for_update(skip_locked=True)
        )
        if state is None:
            return result("deferred")
        # Durable work must not depend on availability or validity of a new delta.
        # Binding, cutover, and coordinator guards still precede every effect.
        payload = await _process_queued_note(scoped, factory, http, client, binding, state)
        if payload is not None:
            await coordinator.commit()
            return payload
        token = await _refresh_access_token(scoped, http)
        await _verify_account_id(scoped, http, token)
        cursor = state.cursor
        for _ in range(100):
            endpoint = "list_folder/continue" if cursor else "list_folder"
            body = (
                {"cursor": cursor}
                if cursor
                else {
                    "path": commands.PATH,
                    "recursive": False,
                    "include_deleted": False,
                }
            )
            try:
                response = await http.post(
                    "https://api.dropboxapi.com/2/files/" + endpoint,
                    headers={"Authorization": f"Bearer {token}"},
                    json=body,
                    follow_redirects=False,
                )
                delta = response.json()
            except (httpx.HTTPError, ValueError):
                raise WatchVoiceError("watch_voice_delta_unavailable") from None
            if (
                response.status_code != 200
                or not isinstance(delta, dict)
                or not isinstance(delta.get("entries"), list)
                or not isinstance(delta.get("cursor"), str)
                or not delta["cursor"]
                or type(delta.get("has_more")) is not bool
            ):
                raise WatchVoiceError("watch_voice_delta_invalid")
            for item in delta["entries"]:
                if (
                    scoped.gate_watch_voice_file_id
                    and isinstance(item, dict)
                    and (
                        item.get("id") != scoped.gate_watch_voice_file_id
                        or item.get("rev") != scoped.gate_watch_voice_revision
                    )
                ):
                    continue
                entry = commands.source_entry(item)
                if entry is None:
                    continue
                if scoped.gate_watch_voice_file_id and (
                    entry["id"] != scoped.gate_watch_voice_file_id
                    or entry["rev"] != scoped.gate_watch_voice_revision
                ):
                    continue
                if binding["scope"] == "future-only":
                    if state.future_cutover_at is None:
                        raise WatchVoiceError("watch_voice_actions_cutover_required")
                    modified = commands.timestamp(entry["server_modified"])
                    if modified <= _utc(state.future_cutover_at):
                        continue
                await commands.store_entry(scoped, factory, http, token, entry)
            state.cursor = cursor = delta["cursor"]
            if not delta["has_more"]:
                break
        else:
            raise WatchVoiceError("watch_voice_actions_delta_page_limit")
        payload = await _process_queued_note(scoped, factory, http, client, binding, state)
        await coordinator.commit()
        return payload if payload is not None else result("idle")


async def _process_w1_note(
    scoped: Settings,
    factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    client: ActionsInboxClient,
    admission: W1Admission,
) -> dict[str, Any]:
    """Existing coordinator + claims; only this archived row, no discovery fallback."""
    async with factory() as coordinator:
        state = await coordinator.scalar(
            select(WatchVoiceCursor)
            .where(
                WatchVoiceCursor.workspace_key == scoped.gate_workspace_id,
                WatchVoiceCursor.account_id == scoped.dropbox_call_account_id,
            )
            .with_for_update(skip_locked=True)
        )
        if state is None or not state.cursor or state.future_cutover_at is None:
            return result("deferred")
        async with factory() as session:
            note = await session.get(WatchVoiceNote, admission.event_id)
        if note is None or not admission.active() or not admission.matches(note):
            return result("deferred")
        cutover = _utc(state.future_cutover_at)
        if _utc(note.received_at) < cutover or _utc(note.dropbox_modified_at) <= cutover:
            return result("deferred")
        if note.delivery_state == "delivered":
            return result("idle")
        if note.delivery_state not in {"pending", "unknown"}:
            return result("deferred")
        if note.transcription_state == "received":
            # Do not turn a historical/uncertain attempt into fresh received work.
            if (
                note.delivery_state != "pending"
                or note.attempted_at is not None
                or note.last_error is not None
                or note.transcript is not None
                or note.transcribed_at is not None
                or note.model is not None
                or note.next_part != 0
                or note.issue_number is not None
                or note.issue_url is not None
            ):
                return result("deferred")
            await commands.transcribe_note(scoped, factory, http, note.id)
            async with factory() as session:
                note = await session.get(WatchVoiceNote, admission.event_id)
            # An admitted in-flight STT may finish after expiry. No new publication then.
            if note is None or not admission.active() or not admission.matches(note):
                return result("deferred")
        if note.transcription_state != "transcribed" or not admission.active():
            return result("deferred")
        return await publish_result(factory, client, note)


async def _process_queued_note(
    scoped: Settings,
    factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    client: ActionsInboxClient,
    binding: dict[str, Any],
    state: WatchVoiceCursor,
) -> dict[str, Any] | None:
    """Consume one eligible durable note; caller holds the intake coordinator lock."""
    scope = commands.note_scope(scoped)
    if binding["scope"] == "future-only":
        if state.future_cutover_at is None:
            raise WatchVoiceError("watch_voice_actions_cutover_required")
        scope += (
            WatchVoiceNote.received_at >= state.future_cutover_at,
            WatchVoiceNote.dropbox_modified_at > state.future_cutover_at,
        )
    stale = datetime.now(UTC) - timedelta(hours=1)
    async with factory() as session:
        for field, active, error in (
            (
                WatchVoiceNote.transcription_state,
                "processing",
                "watch_voice_stale_transcription",
            ),
            (WatchVoiceNote.delivery_state, "sending", "watch_voice_stale_publication"),
        ):
            await session.execute(
                update(WatchVoiceNote)
                .where(
                    *scope,
                    WatchVoiceNote.attempted_at < stale,
                    field == active,
                )
                .values({field.key: "unknown", "last_error": error})
            )
        await session.commit()
        note = await session.scalar(
            select(WatchVoiceNote)
            .where(
                *scope,
                or_(
                    WatchVoiceNote.transcription_state == "received",
                    (WatchVoiceNote.transcription_state == "transcribed")
                    & WatchVoiceNote.delivery_state.in_(("pending", "unknown")),
                ),
            )
            .order_by(WatchVoiceNote.received_at, WatchVoiceNote.id)
            .limit(1)
        )
    if note is None:
        return None
    if note.transcription_state == "received":
        await commands.transcribe_note(scoped, factory, http, note.id)
        async with factory() as session:
            refreshed = await session.get(WatchVoiceNote, note.id)
        if refreshed is None:
            raise WatchVoiceError("watch_voice_actions_note_missing")
        note = refreshed
    if note.transcription_state != "transcribed":
        return result("processed", considered=1)
    return await publish_result(factory, client, note)


async def publish_result(
    factory: async_sessionmaker[AsyncSession], client: ActionsInboxClient, note: WatchVoiceNote
) -> dict[str, Any]:
    if note.transcription_state != "transcribed":
        return result("processed", considered=1)
    before_part = note.next_part
    was_unknown = note.delivery_state == "unknown"
    await commands.publish_note(factory, client, note, max_parts=1)
    async with factory() as session:
        refreshed = await session.get(WatchVoiceNote, note.id)
    if refreshed is None:
        raise WatchVoiceError("watch_voice_actions_note_missing")
    advanced = int(refreshed.next_part == before_part + 1)
    return result(
        "processed",
        considered=1,
        published_parts=advanced if not was_unknown else 0,
        reconciled=advanced if was_unknown else 0,
        delivered=int(refreshed.delivery_state == "delivered" and bool(advanced)),
    )


async def operational_status(
    session: AsyncSession, settings: Settings, *, scope_allowed: bool
) -> dict[str, Any]:
    """Live flags and scoped journal counts; never claims current token or binding readiness."""
    delivery_counts: dict[str, int] = {}
    transcription_counts: dict[str, int] = {}
    recovery_counts: dict[str, int] = {}
    pending_reason_counts: dict[str, int] = {}
    runs = 0
    if scope_allowed and settings.gate_watch_voice_actions_enabled:
        scope = (
            WatchVoiceNote.workspace_key == settings.gate_workspace_id,
            WatchVoiceNote.account_id == settings.dropbox_call_account_id,
        )
        # The Mark App confirms publication in the card journal, not the legacy
        # per-note delivery field. Count each note once across both paths.
        delivered_to_mark = and_(
            mark_publication_source(),
            WatchVoiceNote.transcription_state == "transcribed",
            WatchVoiceNote.transcript.is_not(None),
            WatchVoiceNote.transcript != "",
            WatchVoiceNote.mark_publish_version > 0,
            WatchEarlyCard.state == "saved",
            WatchEarlyCard.issue_number > 0,
            WatchEarlyCard.issue_url.is_not(None),
            WatchEarlyCard.mark_published_version == WatchVoiceNote.mark_publish_version,
            WatchEarlyCard.mark_published_at.is_not(None),
            WatchEarlyCard.mark_update_blocked.is_(False),
            WatchEarlyCard.mark_update_error.is_(None),
        )
        delivery = case((delivered_to_mark, "delivered"), else_=WatchVoiceNote.delivery_state)
        # Classify in SQL. Never expose raw error strings, identifiers or note content.
        transcription = WatchVoiceNote.transcription_state
        reason = func.coalesce(WatchVoiceNote.transcription_stop_reason, WatchVoiceNote.last_error)
        pending_reason = case(
            (transcription == "unknown", "transcription_unknown"),
            (and_(transcription == "rejected", reason == "telegram_voice_no_speech"),
             "no_speech"),
            (and_(transcription == "rejected", reason.in_(sorted(RECOVERY_ERRORS))),
             "quota_or_rate_limit"),
            (and_(transcription == "rejected",
                  reason == "watch_voice_media_unreadable_or_duration_exceeded"),
             "media_or_duration"),
            (transcription == "rejected", "other_rejection"),
            (transcription == "received", "awaiting_transcription"),
            (transcription == "processing", "transcription_in_progress"),
            (or_(WatchVoiceNote.transcript.is_(None), WatchVoiceNote.transcript == ""),
             "missing_text"),
            (or_(~mark_publication_source(), WatchVoiceNote.mark_publish_version <= 0),
             "outside_mark_queue"),
            (WatchEarlyCard.id.is_(None), "no_matching_card"),
            (WatchEarlyCard.mark_update_blocked.is_(True), "card_blocked"),
            (WatchEarlyCard.mark_update_error.is_not(None), "card_error"),
            (WatchEarlyCard.mark_published_version != WatchVoiceNote.mark_publish_version,
             "card_version_mismatch"),
            else_="card_receipt_incomplete",
        )
        # One snapshot for all three distributions, including legacy deliveries.
        journal = (
            select(delivery.label("delivery"), transcription.label("transcription"),
                   pending_reason.label("reason"))
            .select_from(WatchVoiceNote)
            .outerjoin(WatchEarlyCard, and_(
                WatchEarlyCard.id == WatchVoiceNote.id,
                WatchEarlyCard.workspace_key == WatchVoiceNote.workspace_key,
                WatchEarlyCard.account_id == WatchVoiceNote.account_id,
                WatchEarlyCard.file_id == WatchVoiceNote.file_id,
                WatchEarlyCard.revision == WatchVoiceNote.revision,
            ))
            .where(*scope).subquery()
        )
        columns = journal.c
        summary = await session.execute(
            select(columns.delivery, columns.transcription, columns.reason, func.count())
            .group_by(columns.delivery, columns.transcription, columns.reason)
        )
        for delivered, processed, category, count in summary:
            delivery_counts[delivered] = delivery_counts.get(delivered, 0) + count
            transcription_counts[processed] = transcription_counts.get(processed, 0) + count
            if delivered == "pending":
                pending_reason_counts[category] = pending_reason_counts.get(category, 0) + count
        runs = int(await session.scalar(select(func.count()).select_from(WatchVoiceDrainRun)) or 0)
        rows = await session.execute(
            select(WatchVoiceRecoveryClaim.outcome, func.count())
            .join(WatchVoiceNote, WatchVoiceNote.id == WatchVoiceRecoveryClaim.note_id)
            .where(*scope)
            .group_by(WatchVoiceRecoveryClaim.outcome)
        )
        recovery_counts.update({str(state): count for state, count in rows})
    return {
        "enabled": settings.gate_watch_voice_actions_enabled,
        "workflow_pin_configured": bool(
            re.fullmatch(r"[a-f0-9]{64}", settings.gate_watch_voice_actions_workflow_sha256)
        ),
        "ordinary_worker_enabled": settings.gate_watch_voice_enabled,
        "scope_allowed": scope_allowed,
        "run_claim_count": runs,
        "delivery_counts": delivery_counts,
        "transcription_counts": transcription_counts,
        "recovery_counts": recovery_counts,
        "pending_reason_counts": pending_reason_counts,
        "private_content_exposed": False,
    }
