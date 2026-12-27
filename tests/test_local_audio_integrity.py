"""Local bytea is subject to the same integrity contract as remote originals."""

from base64 import b64encode
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.api.mcp_audio_archive import _latest_phone_call_tool_result
from app.api.mcp_telegram_voice import _latest_voice_archive_tool_result
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.audio_original import Originals, digest, original_bytes
from app.models.domain import PhoneCallRecording, TelegramVoiceArchive
from app.models.watch_voice import WatchVoiceNote

DATA = b"synthetic audio"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_download(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("no external fallback on damaged local bytes")

    monkeypatch.setattr(Originals, "connect", forbidden)


@pytest.mark.anyio
@pytest.mark.parametrize("model", [PhoneCallRecording, TelegramVoiceArchive, WatchVoiceNote])
async def test_local_integrity_including_absent_metadata(model):
    row = model(data=DATA, size_bytes=len(DATA), sha256=digest(DATA))
    assert await original_bytes(row, None) == DATA
    row.size_bytes = None
    assert await original_bytes(row, None) is None
    row.size_bytes = len(DATA)
    row.sha256 = None
    assert await original_bytes(row, None) is None
    row.data = None
    assert await original_bytes(row, None) is None


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["call", "voice", "voice-local"])
@pytest.mark.parametrize("kind", ["audio", "file", "transcript"])
@pytest.mark.parametrize("data", [DATA, DATA[:-1], b"X" + DATA[1:]])
async def test_corruption_blocks_export_without_hiding_saved_text(source, kind, data):
    account, project = uuid4(), uuid4()
    principal = Principal(
        "synthetic", "oauth2", frozenset(),
        AccessScope("synthetic", frozenset({account}), frozenset({project})),
    )
    settings = Settings(_env_file=None, GATE_WORKSPACE_ID="synthetic", DROPBOX_CALL_ACCOUNT_ID="a")
    fields = dict(
        id=uuid4(), data=data, size_bytes=len(DATA), sha256=digest(DATA),
        project_id=project, filename="test.ogg", media_type="audio/ogg",
        transcription_status="transcribed", transcript_text="saved",
    )
    if source == "call":
        row = PhoneCallRecording(**fields, source_account_id="a", workspace_key="synthetic")
        response = await _latest_phone_call_tool_result(
            request_id=1, principal=principal, settings=settings, payload_kind=kind,
            session=SimpleNamespace(scalar=AsyncMock(return_value=row)),
        )
    else:
        row = TelegramVoiceArchive(**fields, account_id=account)
        result = SimpleNamespace(one_or_none=lambda: (row, SimpleNamespace(id=account, alias="ru")))
        response = await _latest_voice_archive_tool_result(
            request_id=1, principal=principal, account_alias="ru",
            session=SimpleNamespace(execute=AsyncMock(return_value=result)),
            settings=None if source == "voice-local" and kind != "transcript" else settings,
            transcript_payload=kind == "transcript", file_payload=kind == "file",
        )
    output = response["result"]
    if kind == "transcript":
        assert output["isError"] is False
        assert output["content"] == [{"type": "text", "text": "saved"}]
    elif data == DATA:
        assert output["isError"] is False
        assert b64encode(DATA).decode() in str(output["content"])
    else:
        assert output["isError"] is True
        assert output["structuredContent"] == {"error": "original_unavailable"}
        assert b64encode(data).decode() not in str(output)
    assert row.data == data and row.sha256 == digest(DATA)


@pytest.mark.anyio
async def test_large_local_original_validates_without_copying():
    data = DATA * 100_000
    row = TelegramVoiceArchive(data=data, size_bytes=len(data), sha256=digest(data))
    assert await original_bytes(row, None) is data
    row.sha256 = "0" * 64
    assert await original_bytes(row, None) is None
