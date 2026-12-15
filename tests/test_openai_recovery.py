import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from app.infrastructure import openai_project_budget as wallet
from app.infrastructure import openai_transcription
from app.models.billing import BillingEntitlementModel, OpenAIAction
from app.models.canonical import Workspace
from app.models.watch_voice import WatchVoiceNote
from app.worker import openai_recovery as recovery
from pydantic import SecretStr
from sqlalchemy import select

from test_billing_budget_postgres import postgres_sessions, seed_budget


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ok", "mismatch", "corrupt", "timeout", "budget", "disabled"])
async def test_archive_guard_and_at_most_once(monkeypatch, mode):
    now = datetime.now(UTC)
    cut = now - timedelta(seconds=20)
    monkeypatch.setattr(recovery, "_CUT", cut)
    monkeypatch.setattr(recovery, "_EXPIRES", now + timedelta(hours=1))
    monkeypatch.setitem(recovery._EXPECTED, "watch", (1, 5, 1))
    settings = SimpleNamespace(
        gate_archive_990_grant="" if mode == "disabled" else "dec12-watch-4",
        gate_env="production",
        gate_workspace_id="mark-personal",
        dropbox_call_account_id="test",
        gate_watch_voice_workspace_key="mark-personal",
        gate_watch_voice_data_gate_approved=True,
        gate_telegram_voice_transcription_enabled=True,
        gate_telegram_voice_reserve_microusd_per_second=100,
        gate_telegram_voice_transcription_model="gpt-4o-mini-transcribe",
        openai_api_base_url="https://api.openai.com/v1",
        openai_api_key=SecretStr("synthetic"),
    )
    reply = httpx.Response(
        200,
        json={
            "text": "synthetic transcription",
            "usage": {
                "type": "tokens",
                "input_tokens": 15,
                "output_tokens": 2,
                "total_tokens": 17,
            },
        },
    )
    identity = AsyncMock()
    identity.post.return_value = reply
    if mode == "timeout":
        identity.post.side_effect = httpx.ReadTimeout("synthetic")
    for module in (recovery, openai_transcription):
        monkeypatch.setattr(module, "transcription_workload_identity", lambda _: identity)
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        monkeypatch.setattr(wallet, "_runtime", wallet.ProjectBudget(sessions, "mark-personal"))
        if mode == "budget":
            monkeypatch.setitem(wallet.CAPS, "archive", 57_999)
        key = str(uuid4())
        audio = b"synthetic"
        async with sessions.begin() as s:
            wid = await s.scalar(select(Workspace.id))
            s.add(
                BillingEntitlementModel(
                    workspace_id=wid,
                    entitlement_key="test",
                    product="gate",
                    scope_kind="telegram_connector",
                    scope_ref="telegram_business",
                    plan_key="test",
                    state="active",
                    valid_from=cut,
                    hard_limit_microusd=8_000_000,
                )
            )
            s.add(
                WatchVoiceNote(
                    id=key,
                    workspace_key="mark-personal",
                    account_id="test",
                    file_id="test",
                    revision="test",
                    source_path="synthetic",
                    filename="test.mp3",
                    media_type="audio/mpeg",
                    size_bytes=len(audio),
                    sha256=sha256(audio).hexdigest(),
                    data=audio if mode != "corrupt" else b"different",
                    duration_seconds=5,
                    dropbox_modified_at=cut,
                    received_at=now if mode == "mismatch" else cut,
                    transcription_state="rejected",
                    delivery_state="pending",
                    next_part=0,
                    last_error="openai_transcription_quota_unavailable",
                )
            )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail())
        ) as http:
            await asyncio.gather(*(recovery.run_batch(settings, sessions, http) for _ in range(2)))
            await recovery.run_batch(settings, sessions, http)
        assert identity.post.await_count == int(mode in ("ok", "timeout"))
        async with sessions() as s:
            note = await s.get(WatchVoiceNote, key)
            assert note.delivery_state == "pending"
            if mode == "ok":
                assert note.transcript == "synthetic transcription"
                assert (await s.get(OpenAIAction, (wid, "archive990"))).state == "complete"
                assert (await wallet.budget_totals(s, wid, now.strftime("%Y-%m")))["archive"] == 55
            else:
                assert note.transcript is None
                if mode == "timeout":
                    assert note.transcription_state == "unknown"


def _archive_constraints(connection):
    """Apply the actual 0041 checks omitted by Base.metadata.create_all."""
    from importlib.util import module_from_spec, spec_from_file_location

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = spec_from_file_location("voice_store", "alembic/versions/0041_voice_transcript_store.py")
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    operations = Operations(MigrationContext.configure(connection))
    old = migration.op
    try:
        migration.op = SimpleNamespace(
            add_column=lambda *_: None, create_check_constraint=operations.create_check_constraint
        )
        migration.upgrade()
    finally:
        migration.op = old


@pytest.mark.anyio
async def test_remaining_archive_on_migrated_postgres(monkeypatch):
    from app.models.domain import Account, Project, TelegramReceipt
    from sqlalchemy.exc import IntegrityError

    now = datetime.now(UTC)
    cut = now - timedelta(minutes=2)
    monkeypatch.setattr(recovery, "_CUT", cut)
    monkeypatch.setattr(recovery, "_EXPIRES", now + timedelta(hours=1))
    for name in ("telegram", "calls"):
        monkeypatch.setitem(recovery._EXPECTED, name, (1, 5, 1))
    settings = SimpleNamespace(
        gate_archive_990_grant="dec12-remaining-123",
        gate_env="production",
        gate_workspace_id="mark-personal",
        dropbox_call_account_id="test",
        gate_watch_voice_workspace_key="mark-personal",
        gate_watch_voice_data_gate_approved=True,
        gate_telegram_voice_transcription_enabled=True,
        gate_telegram_voice_reserve_microusd_per_second=100,
        gate_telegram_voice_transcription_model="gpt-4o-mini-transcribe",
        openai_api_base_url="https://api.openai.com/v1",
        openai_api_key=SecretStr("synthetic"),
    )
    identity = AsyncMock()
    identity.post.return_value = httpx.Response(
        200,
        json={
            "text": "synthetic transcription",
            "usage": {
                "type": "tokens",
                "input_tokens": 15,
                "output_tokens": 2,
                "total_tokens": 17,
            },
        },
    )
    for module in (recovery, openai_transcription):
        monkeypatch.setattr(module, "transcription_workload_identity", lambda _: identity)
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        runtime = wallet.ProjectBudget(sessions, "mark-personal")
        monkeypatch.setattr(wallet, "_runtime", runtime)
        project = recovery.UNCLASSIFIED_PROJECT_ID
        account = recovery.TELEGRAM_MARK_RU_ACCOUNT_ID
        rid, tid, cid = uuid4(), uuid4(), uuid4()
        async with sessions.begin() as s:
            await (await s.connection()).run_sync(_archive_constraints)
            wid = await s.scalar(select(Workspace.id))
            s.add(
                BillingEntitlementModel(
                    workspace_id=wid,
                    entitlement_key="test",
                    product="gate",
                    scope_kind="telegram_connector",
                    scope_ref="telegram_business",
                    plan_key="test",
                    state="active",
                    valid_from=cut,
                    hard_limit_microusd=8_000_000,
                )
            )
            s.add(Project(id=project, alias="test", name="Test", adapter_type="test"))
            s.add(Account(id=account, alias="test", owner="test", account_type="telegram_business"))
            s.add(TelegramReceipt(id=rid, bot_key="test", update_id=1, payload={}, received_at=cut))
            await s.flush()
            fields = dict(
                filename="test.mp3",
                media_type="audio/mpeg",
                size_bytes=1,
                duration_seconds=5,
                project_id=project,
                received_at=cut,
                transcription_status="rejected",
                transcription_reason_code="billing_hard_limit_exceeded",
                transcribed_at=cut,
                transcript_language="ru",
                transcription_model="gpt-4o-mini-transcribe",
            )
            s.add(
                recovery.TelegramVoiceArchive(
                    id=tid,
                    receipt_id=rid,
                    account_id=account,
                    direction="inbound",
                    telegram_update_id=1,
                    telegram_message_id=1,
                    chat_id="test",
                    business_connection_id="test",
                    data=b"T",
                    sha256=sha256(b"T").hexdigest(),
                    **fields,
                )
            )
            s.add(
                recovery.PhoneCallRecording(
                    id=cid,
                    workspace_key="mark-personal",
                    source_account_id="test",
                    source_file_id="test",
                    source_revision="test",
                    source_path="test",
                    data=b"C",
                    sha256=sha256(b"C").hexdigest(),
                    **fields,
                )
            )
            s.add(OpenAIAction(workspace_id=wid, action="archive990", state="claimed"))
            for i, seconds in enumerate([900, 900, 900, 426]):
                digest = sha256(bytes([i])).hexdigest()
                s.add(
                    WatchVoiceNote(
                        id=str(uuid4()),
                        workspace_key="mark-personal",
                        account_id="test",
                        file_id=str(i),
                        revision="test",
                        source_path="synthetic",
                        filename="test.mp3",
                        media_type="audio/mpeg",
                        size_bytes=1,
                        sha256=digest,
                        data=bytes([i]),
                        duration_seconds=seconds,
                        dropbox_modified_at=cut,
                        received_at=cut,
                        transcription_state="transcribed",
                        transcript="already done",
                        delivery_state="pending",
                        next_part=0,
                    )
                )
                s.add(
                    OpenAIAction(
                        workspace_id=wid,
                        action="archive990:" + digest,
                        state="transcribed" if i else "unknown",
                    )
                )
        with pytest.raises(IntegrityError, match="ck_telegram_voice_archives"):
            async with sessions.begin() as s:
                (
                    await s.get(recovery.TelegramVoiceArchive, tid)
                ).transcription_status = "processing"
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail())
        ) as http:
            await recovery.run_batch(settings, sessions, http)
            assert identity.post.await_count == 0
            async with sessions.begin() as s:
                watch = await s.get(OpenAIAction, (wid, "archive990:" + sha256(b"\0").hexdigest()))
                watch.state = "transcribed"
            await asyncio.gather(*(recovery.run_batch(settings, sessions, http) for _ in range(2)))
            await recovery.run_batch(settings, sessions, http)
        assert identity.post.await_count == 2
        async with sessions() as s:
            for model, key in [
                (recovery.TelegramVoiceArchive, tid),
                (recovery.PhoneCallRecording, cid),
            ]:
                row = await s.get(model, key)
                assert row.transcription_status == "transcribed"
                assert row.transcript_language == "ru"
                assert row.transcription_reason_code == "telegram_voice_transcribed"
                assert row.summary_reason_code == "audio_summary_generated"
                assert row.text_saved_at and row.transcription_stopped_at is None
            assert (await s.get(OpenAIAction, (wid, "archive990"))).state == "complete"
            assert (await wallet.budget_totals(s, wid, now.strftime("%Y-%m")))["archive"] == 110
