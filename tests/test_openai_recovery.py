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
