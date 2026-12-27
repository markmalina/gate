"""GATE-A03. Distinct async sessions, isolated schema and a synthetic provider."""

import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.application.alpha_transcription_product import PartWindow, sha256_bytes
from app.application.telegram_voice_transcription import ProviderTranscript
from app.infrastructure.alpha_media_chunking import PreparedChunk, PreparedMedia
from app.models.alpha_transcription import AlphaTranscriptionJobModel as Job
from app.models.alpha_transcription import AlphaTranscriptionPartModel as Part
from app.models.canonical import Workspace
from app.models.domain import Base
from app.worker import alpha_transcriptions as worker
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
async def sessions():
    raw = os.getenv("DATABASE_URL")
    if not raw or os.getenv("GATE_ENV") != "ci":
        pytest.skip("requires a local disposable CI database")
    url = make_url(raw)
    if url.host not in ("localhost", "127.0.0.1") or url.database != "gate" or url.query:
        pytest.skip("requires a local disposable CI database")
    schema = f"tx_{uuid4().hex}"
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            tables = [t.__table__ for t in (Workspace, Job, Part)]
            await conn.run_sync(Base.metadata.create_all, tables=tables)
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("expired", [False, True])
async def test_second_worker_during_provider_call(sessions, expired, monkeypatch, tmp_path):
    class SkewedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=-5 if expired else 5)

    monkeypatch.setattr(worker, "datetime", SkewedClock)
    wid, jid, pid = uuid4(), uuid4(), uuid4()
    source = tmp_path / "synthetic.mp3"
    source.write_bytes(b"test")
    digest = sha256_bytes(source.read_bytes())
    chunk = PreparedChunk(PartWindow(0, 0, 2000), source, digest, 4)
    async with sessions.begin() as db:
        db.add(Workspace(id=wid, key="synthetic", display_name="test"))
        await db.flush()
        now = await db.scalar(text("SELECT clock_timestamp()"))
        db.add(Job(
            id=jid, workspace_id=wid, state="transcribing", source_path="/synthetic",
            source_filename=source.name, source_media_type="audio/mpeg", title="test",
            chunk_count=1, next_attempt_at=now + timedelta(hours=2),
        ))
        await db.flush()
        db.add(Part(
            id=pid, job_id=jid, state="queued", part_index=0, start_millis=0,
            end_millis=2000, source_sha256=digest, source_size_bytes=4,
        ))

    async def once():
        # Exercise the actual startup and stop before a second iteration.
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_configured", lambda _: True)
            patch.setattr(worker, "_process_job", AsyncMock(side_effect=asyncio.CancelledError))
            patch.setattr(worker, "asyncio", SimpleNamespace(
                CancelledError=asyncio.CancelledError,
                sleep=AsyncMock(side_effect=asyncio.CancelledError)
            ))
            with pytest.raises(asyncio.CancelledError):
                await worker.run_alpha_transcription_worker_loop(
                    settings=object(), session_factory=sessions,
                )
            worker._process_job.assert_not_called()

    async def provider_call(**kwargs):
        async with sessions() as db:
            job = await db.get(Job, jid)
            now = await db.scalar(text("SELECT clock_timestamp()"))
            assert timedelta(minutes=119) < job.next_attempt_at - now <= timedelta(hours=2)
        if expired:
            async with sessions.begin() as db:
                job = await db.get(Job, jid, with_for_update=True)
                job.next_attempt_at = now - timedelta(seconds=1)
                # A locked job is skipped, including while its expiry is being committed.
                assert await worker._claim_next_job(sessions) is None
            assert await asyncio.gather(
                worker._claim_next_job(sessions), worker._claim_next_job(sessions)
            ) == [None, None]
        await once()
        async with sessions() as db:
            job, part = await db.get(Job, jid), await db.get(Part, pid)
            assert job.state == ("unknown" if expired else "transcribing")
            assert part.state == ("unknown" if expired else "running")
            assert job.provider_attempts == part.attempts == 1
        return ProviderTranscript("synthetic", billed_quantity=3, actual_microusd=5)

    provider = SimpleNamespace(transcribe_part=AsyncMock(side_effect=provider_call))
    storage = SimpleNamespace(upload_bytes=AsyncMock())
    complete = await worker._transcribe_parts(
        session_factory=sessions, job_id=jid, prepared=PreparedMedia(2000, (chunk,)),
        storage=storage, provider=provider,
    )
    assert complete is (not expired)
    assert provider.transcribe_part.await_count == 1
    assert storage.upload_bytes.await_count == int(not expired)
    if expired:
        assert await worker._claim_next_job(sessions) is None
        assert not await worker._complete_part(
            session_factory=sessions, part_id=pid, job_id=jid, path="/late",
            transcript=b"late", provider_ref=None, billed_quantity=3, actual_microusd=5,
        )
        await worker._mark_part_provider_error(
            session_factory=sessions, part_id=pid, job_id=jid, code="late", unknown=False,
        )
    async with sessions() as db:
        job, part = await db.get(Job, jid), await db.get(Part, pid)
        assert job.state == ("unknown" if expired else "assembling")
        assert part.state == ("unknown" if expired else "completed")
        assert job.provider_attempts == part.attempts == 1
        assert job.completed_chunk_count == int(not expired)
        if not expired:
            now = await db.scalar(text("SELECT clock_timestamp()"))
            assert timedelta(minutes=119) < job.next_attempt_at - now <= timedelta(hours=2)
        assert job.actual_microusd == part.actual_microusd == (0 if expired else 5)
        if expired:
            assert job.next_attempt_at is None
            assert job.error_code == part.error_code == (
                "alpha_transcription_interrupted_outcome_unknown"
            )
