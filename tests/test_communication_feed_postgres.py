"""Exercise the daily feed and explicit audio downloads through MCP on PostgreSQL."""

import json
from base64 import b64decode
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from random import Random
from uuid import UUID, uuid4

import pytest
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.core.config import Settings, get_settings
from app.main import app
from app.models.domain import (
    Account,
    Base,
    Bot,
    Message,
    PhoneCallRecording,
    Project,
    TelegramReceipt,
    TelegramVoiceArchive,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_daily_feed_does_not_read_audio_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = get_settings().database_url
    if not database_url or not database_url.startswith("postgresql+"):
        pytest.skip("A PostgreSQL DATABASE_URL is required for the daily feed regression test")

    schema = f"feed_test_{uuid4().hex}"
    admin_engine = create_async_engine(database_url)
    engine = create_async_engine(
        database_url, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        sessions = async_sessionmaker(engine, expire_on_commit=False)
        account_id, denied_account_id = uuid4(), uuid4()
        project_id, denied_project_id = uuid4(), uuid4()
        message_id, voice_id, call_id = (UUID(int=i) for i in (1, 2, 3))
        now = datetime(2026, 7, 25, 10, tzinfo=UTC)
        workspace = "synthetic-feed"
        call_transcript = "Synthetic call mentions +1 202 555 0142"
        originals = {TelegramVoiceArchive: b"voice-small", PhoneCallRecording: b"call-small"}
        async with sessions.begin() as session:
            bot = Bot(id=uuid4(), username="synthetic_feed_bot")
            session.add(bot)
            for id_, alias in ((account_id, "feed_ru"), (denied_account_id, "denied_ru")):
                session.add(Account(id=id_, alias=alias, owner=workspace, account_type="telegram"))
            for id_, alias in ((project_id, "allowed"), (denied_project_id, "denied")):
                session.add(Project(id=id_, alias=alias, name=alias, adapter_type="synthetic"))
            for n in range(2, 6):
                session.add(
                    TelegramReceipt(
                        id=UUID(int=100 + n),
                        bot_key="synthetic",
                        update_id=n,
                        received_at=now,
                        payload={},
                    )
                )
            await session.flush()
            for n, content in ((1, "Synthetic message"), (2, "Duplicate of archived voice")):
                session.add(
                    Message(
                        id=message_id if n == 1 else UUID(int=4),
                        bot_id=bot.id,
                        account_id=account_id,
                        project_id=project_id,
                        direction="inbound",
                        source="synthetic",
                        event_type="business_message",
                        chat_id="synthetic-chat",
                        business_connection_id="synthetic-connection",
                        telegram_message_id=n,
                        sender_id="synthetic-sender",
                        received_at=now + timedelta(seconds=n),
                        text=content,
                    )
                )
            for n, account, project, day_offset in (
                (2, account_id, project_id, 0),
                (3, denied_account_id, project_id, 0),
                (4, account_id, denied_project_id, 0),
                (5, account_id, project_id, -1),
            ):
                original = originals[TelegramVoiceArchive]
                session.add(
                    TelegramVoiceArchive(
                        id=voice_id if n == 2 else uuid4(),
                        receipt_id=UUID(int=100 + n),
                        account_id=account,
                        project_id=project,
                        direction="inbound",
                        telegram_update_id=n,
                        telegram_message_id=n,
                        chat_id="synthetic-chat",
                        business_connection_id="synthetic-connection",
                        duration_seconds=10,
                        filename="voice.ogg",
                        media_type="audio/ogg",
                        size_bytes=len(original),
                        sha256=sha256(original).hexdigest(),
                        data=original,
                        transcript_text="Synthetic voice",
                        transcription_status="transcribed",
                        summary_text="Voice summary",
                        summary_status="summarized",
                        received_at=now + timedelta(days=day_offset, seconds=n),
                    )
                )
            for n, workspace_key, project, day_offset in (
                (3, workspace, project_id, 0),
                (4, "denied-workspace", project_id, 0),
                (5, workspace, denied_project_id, 0),
                (6, workspace, project_id, -1),
            ):
                original = originals[PhoneCallRecording]
                session.add(
                    PhoneCallRecording(
                        id=call_id if n == 3 else uuid4(),
                        workspace_key=workspace_key,
                        project_id=project,
                        source_account_id="synthetic",
                        source_file_id=str(n),
                        source_revision="1",
                        source_path=f"/{n}.m4a",
                        filename="call.m4a",
                        media_type="audio/mp4",
                        size_bytes=len(original),
                        sha256=sha256(original).hexdigest(),
                        data=original,
                        transcript_text=call_transcript,
                        transcription_status="transcribed",
                        summary_status="pending",
                        received_at=now + timedelta(days=day_offset, seconds=n),
                    )
                )

        async def db_session() -> AsyncIterator[AsyncSession]:
            async with sessions() as session:
                yield session

        settings = Settings(
            GATE_MCP_ENABLED=True,
            GATE_WORKSPACE_ID=workspace,
            MCP_AUTH_MODE="temporary_bearer",
            MCP_READ_BEARER_TOKEN="synthetic-feed-token",
            MCP_READ_WORKSPACE_ID=workspace,
            MCP_READ_ACCOUNT_IDS=str(account_id),
            MCP_READ_PROJECT_IDS=str(project_id),
        )
        monkeypatch.setitem(app.dependency_overrides, get_db_session, db_session)
        monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
        monkeypatch.setitem(app.dependency_overrides, get_telegram_client, object)

        statements: list[str] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def record_sql(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            def request(selector: str) -> dict:
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "gate_get_reply_context",
                        "arguments": {"task_id": selector},
                    },
                }

            feed_request = request("feed:day:2026-07-25")
            unauthorized = await client.post("/mcp", json=feed_request)
            assert unauthorized.status_code == 401
            assert statements == []
            client.headers["Authorization"] = "Bearer synthetic-feed-token"

            small_feed = (await client.post("/mcp", json=feed_request)).raise_for_status().json()
            small_feed_sql = statements.copy()
            items = small_feed["result"]["structuredContent"]["items"]
            assert [item["source_ref"] for item in items] == [
                f"telegram-message:{message_id}",
                f"telegram-voice:{voice_id}",
                f"phone-call:{call_id}",
            ]
            assert [item["semantic_input_private"] for item in items] == [
                "Synthetic message",
                "Synthetic voice",
                call_transcript,
            ]
            assert items[2]["counterparty"] == "Собеседник не определён"
            assert "phone_number" not in items[2]
            assert [item["original_available"] for item in items] == [False, True, True]
            assert [item["summary_status"] for item in items] == [None, "summarized", "pending"]
            assert [item["transcript_status"] for item in items] == [
                None,
                "transcribed",
                "transcribed",
            ]

            generator = Random(946)
            async with sessions.begin() as session:
                for model, id_ in ((TelegramVoiceArchive, voice_id), (PhoneCallRecording, call_id)):
                    original = generator.randbytes(1024 * 1024)
                    originals[model] = original
                    await session.execute(
                        update(model)
                        .where(model.id == id_)
                        .values(
                            data=original,
                            size_bytes=len(original),
                            sha256=sha256(original).hexdigest(),
                        )
                    )
            statements.clear()
            large_feed = (await client.post("/mcp", json=feed_request)).raise_for_status().json()
            assert large_feed == small_feed
            large_feed_sql = statements.copy()

            for selector, model, media_type in (
                ("voice:latest-file:feed_ru", TelegramVoiceArchive, "audio/ogg"),
                ("call:latest-file", PhoneCallRecording, "audio/mp4"),
            ):
                statements.clear()
                response = (
                    (await client.post("/mcp", json=request(selector))).raise_for_status().json()
                )
                assert response["result"]["isError"] is False
                file = json.loads(response["result"]["content"][0]["text"])
                assert file["mime_type"] == media_type
                assert b64decode(file["data_base64"], validate=True) == originals[model]
                assert any(f"{model.__tablename__}.data" in sql for sql in statements)

                original = originals[model]
                changed = bytes([original[0] ^ 1]) + original[1:]
                async with sessions.begin() as session:
                    await session.execute(
                        update(model)
                        .where(model.id == (voice_id if model is TelegramVoiceArchive else call_id))
                        .values(data=changed)
                    )
                refused = (
                    (await client.post("/mcp", json=request(selector))).raise_for_status().json()
                )
                assert refused["result"]["isError"] is True
                assert refused["result"]["structuredContent"] == {"error": "original_unavailable"}
                assert len(refused["result"]["content"]) == 1
                assert refused["result"]["content"][0]["type"] == "text"

            for statements_for_feed in (small_feed_sql, large_feed_sql):
                assert len(statements_for_feed) == 3
                assert "FROM telegram_voice_archives " in statements_for_feed[1]
                assert "FROM phone_call_recordings " in statements_for_feed[2]
                assert not {
                    column
                    for column in ("telegram_voice_archives.data", "phone_call_recordings.data")
                    if any(column in sql for sql in statements_for_feed)
                }
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin_engine.dispose()
