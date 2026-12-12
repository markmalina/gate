"""Private archive retention. Only synthetic audio and a disposable PostgreSQL schema."""

import asyncio
import base64
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from app.api.mcp_reply_context import _get_reply_context_tool_result
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.audio_original import Original, Originals, UnsafeOriginal, digest
from app.models.billing import BillingBudgetReservationModel
from app.models.canonical import Workspace
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    Account,
    PhoneCallRecording,
    Project,
    TelegramOutboxEvent,
    TelegramReceipt,
    TelegramVoiceArchive,
)
from app.models.watch_voice import (
    WatchEarlyCard,
    WatchVoiceNote,
    WatchVoicePostPaymentClaim,
    WatchVoiceRecoveryClaim,
    WatchWorkText,
)
from app.worker.audio_retention import (
    Batch,
    Permit,
    Selection,
    apply_one,
    coverage,
    eligible,
    prepare,
    snapshot,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATA = b"synthetic test voice"
META = {"id": "id:synthetic", "rev": "abc", "size": len(DATA)}
NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=7)
SETTINGS = Settings(GATE_WORKSPACE_ID="synthetic", DROPBOX_CALL_ACCOUNT_ID="owner")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def call():
    return PhoneCallRecording(
        id=uuid4(),
        workspace_key="synthetic",
        project_id=UNCLASSIFIED_PROJECT_ID,
        source_account_id="owner",
        source_kind="phone_call_dropbox",
        source_file_id=META["id"],
        source_revision=META["rev"],
        source_path="/test",
        filename="test.ogg",
        media_type="audio/ogg",
        data=DATA,
        size_bytes=len(DATA),
        sha256=digest(DATA),
        received_at=OLD - timedelta(hours=1),
        transcription_status="transcribed",
        transcript_text="complete transcript",
        transcription_reason_code="telegram_voice_transcribed",
        transcribed_at=OLD,
        text_saved_at=OLD,
        summary_status="summarized",
        summarized_at=OLD,
        summary_text="short",
    )


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("transcription_status", "unknown"),
        ("transcription_status", "processing"),
        ("transcription_status", "rejected"),
        ("text_saved_at", OLD + timedelta(microseconds=1)),
        ("transcription_reason_code", "audio_identical_source_reused"),
        ("transcribed_at", None),
        ("transcript_text", "  "),
        ("data", None),
        ("summary_status", "pending"),
        ("transcription_stopped_at", OLD),
        ("project_id", uuid4()),
        ("source_account_id", "other"),
        ("recognition_started_at", NOW),
        ("workspace_key", "other"),
    ],
)
def test_exact_age_and_exclusions(field, bad):
    row = call()
    assert eligible(row, SETTINGS, NOW)
    setattr(row, field, bad)
    assert not eligible(row, SETTINGS, NOW)


def test_separate_delivery_and_completion_clocks():
    watch = WatchVoiceNote(
        account_id="owner",
        workspace_key="synthetic",
        data=DATA,
        transcript="ok",
        transcription_state="transcribed",
        delivery_state="pending",
        transcribed_at=OLD,
        received_at=OLD,
        delivered_at=OLD,
    )
    assert not eligible(watch, SETTINGS, NOW)
    watch.delivery_state = "delivered"
    assert eligible(watch, SETTINGS, NOW)
    voice = TelegramVoiceArchive(
        account_id=TELEGRAM_MARK_RU_ACCOUNT_ID,
        project_id=UNCLASSIFIED_PROJECT_ID,
        data=DATA,
        transcript_text="ok",
        transcription_status="transcribed",
        transcribed_at=OLD,
        received_at=OLD,
        transcription_reason_code="telegram_voice_transcribed",
        summary_status="summarized",
        summary_text="ok",
        summarized_at=OLD,
    )
    assert not eligible(voice, SETTINGS, NOW)
    voice.text_saved_at = OLD
    assert eligible(voice, SETTINGS, NOW)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure", ["missing", "denied", "rev", "id", "short", "timeout", "hash", "shared"]
)
async def test_dropbox_fails_closed(failure):
    def respond(request):
        assert request.url.path.endswith("/download")
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic")
        if failure in ("missing", "denied"):
            return httpx.Response(409 if failure == "missing" else 403)
        meta = META.copy()
        if failure in ("rev", "id"):
            meta[failure] = "id:changed"
        if failure == "shared":
            meta["sharing_info"] = {"read_only": True}
        data = DATA[:-1] if failure == "short" else b"x" * len(DATA) if failure == "hash" else DATA
        return httpx.Response(200, headers={"Dropbox-API-Result": json.dumps(meta)}, content=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises((UnsafeOriginal, httpx.HTTPError)):
            await Originals(http, "test").read(
                Original("id:synthetic", "abc"), len(DATA), digest(DATA)
            )


@pytest.mark.anyio
async def test_uncertain_import_reconciles_paginated_inventory_without_duplicate():
    writes = []

    def respond(request):
        if request.url.path.endswith("/upload"):
            args = json.loads(request.headers["Dropbox-API-Arg"])
            assert args["mode"] == "add" and not args["autorename"] and args["strict_conflict"]
            writes.append(args["path"])
            raise httpx.ReadTimeout("after commit")
        if request.url.path.endswith("/list_folder"):
            return httpx.Response(200, json={"has_more": True, "entries": [], "cursor": "second"})
        assert request.url.path.endswith("/continue")
        entry = {**META, ".tag": "file", "content_hash": digest(hashlib.sha256(DATA).digest())}
        return httpx.Response(200, json={"has_more": False, "entries": [entry] if writes else []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        store = Originals(http, "test")
        with pytest.raises(UnsafeOriginal):
            await store.locate(DATA)
        assert not writes
        with pytest.raises(httpx.ReadTimeout):
            await store.locate(DATA, upload=True)
        assert await store.locate(DATA, upload=True) == Original("id:synthetic", "abc")
        assert len(writes) == 1


@pytest.fixture
async def factory():
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("disposable PostgreSQL required")
    schema = "audio_test_" + uuid4().hex
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as conn:
            for model in (
                Project,
                PhoneCallRecording,
                Workspace,
                BillingBudgetReservationModel,
                Account,
                TelegramReceipt,
                TelegramOutboxEvent,
                TelegramVoiceArchive,
                WatchVoiceNote,
                WatchEarlyCard,
                WatchWorkText,
                WatchVoiceRecoveryClaim,
                WatchVoicePostPaymentClaim,
            ):
                await conn.run_sync(model.__table__.create)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as session:
            session.add(
                Project(id=UNCLASSIFIED_PROJECT_ID, alias="test", name="Test", adapter_type="test")
            )
        yield sessions
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.anyio
async def test_real_postgres_race_restore_readback_and_restart(factory, monkeypatch):
    row = call()
    async with factory.begin() as session:
        session.add(row)
    async with factory() as session:
        _, covered = await snapshot(session, SETTINGS, Selection(kind="call", id=row.id))
        lsn = await session.scalar(text("select pg_current_wal_insert_lsn()::text"))
    changed = False

    def respond(req):
        if req.url.path.endswith("/download"):
            return httpx.Response(
                200, headers={"Dropbox-API-Result": json.dumps(META)}, content=DATA
            )
        assert req.url.path.endswith("/get_metadata")
        return httpx.Response(200, json={**META, "rev": "new"} if changed else META)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        store = Originals(http, "test")
        item = await prepare(factory, SETTINGS, store, covered)
        batch = Batch(items=(item,), restore_comment_988=1)
        approved = digest(batch.model_dump_json().encode())
        restored = coverage([covered])
        permit = Permit(batch=batch, lsn=lsn, measured_at=datetime.now(UTC), free_bytes=500_000_000)

        async def run():
            return await apply_one(factory, SETTINGS, store, permit, approved, restored)

        with pytest.raises(UnsafeOriginal):
            await apply_one(factory, SETTINGS, store, permit, "", restored)
        with pytest.raises(UnsafeOriginal):
            await apply_one(factory, SETTINGS, store, permit, approved, "")
        with pytest.raises(UnsafeOriginal, match="reserve"):
            await apply_one(
                factory,
                SETTINGS,
                store,
                permit.model_copy(update={"free_bytes": 1}),
                approved,
                restored,
            )
        # Enforce the separate one-record pilot envelope on a small volume.
        pilot = permit.model_copy(update={"free_bytes": 151_000_000})
        async with factory() as s:
            await pilot.guard(s)
            for updates in (
                {"free_bytes": 150_000_000},
                {"measured_at": datetime.now(UTC) - timedelta(seconds=121)},
                {"batch": batch.model_copy(update={"items": (item, item)})},
                {
                    "batch": batch.model_copy(
                        update={"items": (item.model_copy(update={"size": 1_048_577}),)}
                    )
                },
            ):
                with pytest.raises(UnsafeOriginal, match="reserve"):
                    await pilot.model_copy(update=updates).guard(s)
            with pytest.raises(UnsafeOriginal, match="wal_stop"):
                await pilot.model_copy(update={"lsn": "0/0"}).guard(s)
        permit = pilot
        changed = True
        with pytest.raises(UnsafeOriginal, match="revision"):
            await run()
        changed = False
        async with factory.begin() as session:
            current = await session.get(PhoneCallRecording, row.id)
            assert current.data == DATA and current.original_receipt is None
            current.transcript_text = "changed"
        with pytest.raises(UnsafeOriginal, match="changed"):
            await run()
        async with factory.begin() as session:
            (await session.get(PhoneCallRecording, row.id)).transcript_text = row.transcript_text
        results = await asyncio.gather(run(), run(), return_exceptions=True)
        assert results.count(len(DATA)) == 1 and all(
            isinstance(r, UnsafeOriginal) or r in (0, len(DATA)) for r in results
        )
        assert await run() == 0
        async with factory() as session:
            retained = await session.get(PhoneCallRecording, row.id)
            assert retained.data is None and retained.original_receipt["batch"] == approved
            assert retained.text_saved_at == OLD and retained.sha256 == digest(DATA)
            assert retained.transcript_text == row.transcript_text

        async def connect(*args):
            return store

        monkeypatch.setattr(Originals, "connect", connect)

        async def read(payload, allowed=True):
            scope = AccessScope(
                "synthetic",
                frozenset({uuid4()}),
                frozenset({UNCLASSIFIED_PROJECT_ID if allowed else uuid4()}),
            )
            async with factory() as session:
                return (
                    await _get_reply_context_tool_result(
                        request_id=1,
                        arguments={"task_id": f"call:{payload}:{row.id}"},
                        settings=SETTINGS,
                        session=session,
                        principal=Principal("test", "test", frozenset(), scope),
                    )
                )["result"]

        assert (await read("file", False))["isError"]
        result = await read("file")
        assert base64.b64decode(json.loads(result["content"][0]["text"])["data_base64"]) == DATA
        assert result["structuredContent"]["original_ref"] == f"call:file:{row.id}"
        assert (await read("transcript"))["content"][0]["text"] == row.transcript_text


@pytest.mark.anyio
async def test_loop_ignores_absent_and_unchanged_grants(monkeypatch, tmp_path):
    from app.worker import audio_retention as worker

    assert not SETTINGS.gate_audio_retention_poll
    monkeypatch.setattr(worker, "INBOX", tmp_path)
    assert worker.read_grant(SETTINGS) is None
    calls = []
    ticks = []

    async def record(settings, factory):
        calls.append(settings.gate_audio_retention_permit.get_secret_value())

    async def tick(seconds):
        assert seconds == 60
        ticks.append(seconds)
        if len(ticks) == 2:
            (tmp_path / "permit.json").write_text("new")
        if len(ticks) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(worker, "process_approved_batch", record)
    monkeypatch.setattr(worker.asyncio, "sleep", tick)
    (tmp_path / "permit.json").write_text("first")
    (tmp_path / "approval.sha256").write_text("approval")
    (tmp_path / "restore.sha256").write_text("restore")
    with pytest.raises(asyncio.CancelledError):
        await worker.retention_loop(SETTINGS, None)
    assert calls == ["first", "new"]


@pytest.mark.anyio
async def test_live_dependencies_and_each_scoped_read_path(factory, monkeypatch):
    from app.worker.audio_inventory import inventory, preview_watch
    from app.worker.audio_retention import process_approved_batch
    from pydantic import SecretStr

    receipt_id = uuid4()
    common = dict(
        filename="test.ogg",
        media_type="audio/ogg",
        size_bytes=len(DATA),
        data=DATA,
        sha256=digest(DATA),
        received_at=OLD,
        transcribed_at=OLD,
        text_saved_at=OLD,
    )
    watch = WatchVoiceNote(
        **common,
        id=str(uuid4()),
        workspace_key="synthetic",
        account_id="owner",
        file_id=META["id"],
        revision=META["rev"],
        source_path="/test",
        dropbox_modified_at=OLD,
        transcription_state="transcribed",
        transcript="watch text",
        delivery_state="delivered",
        delivered_at=OLD,
    )
    voice = TelegramVoiceArchive(
        **common,
        id=uuid4(),
        account_id=TELEGRAM_MARK_RU_ACCOUNT_ID,
        project_id=UNCLASSIFIED_PROJECT_ID,
        receipt_id=receipt_id,
        telegram_update_id=20,
        telegram_message_id=21,
        direction="inbound",
        chat_id="synthetic",
        business_connection_id="synthetic",
        duration_seconds=1,
        transcription_status="transcribed",
        transcript_text="voice text",
        transcription_reason_code="telegram_voice_transcribed",
        summary_status="summarized",
        summary_text="ok",
        summarized_at=OLD,
    )
    event = TelegramOutboxEvent(receipt_id=receipt_id, status="pending", available_at=OLD)
    async with factory.begin() as s:
        s.add(Account(id=voice.account_id, alias="test", owner="test", account_type="test"))
        s.add(
            TelegramReceipt(
                id=receipt_id,
                bot_key="test",
                update_id=20,
                payload={},
                status="processed",
                processed_at=OLD,
                received_at=OLD,
            )
        )
        await s.flush()
        s.add_all([event, watch, voice])
    keys = [Selection(id=voice.id, kind="voice"), Selection(id=watch.id, kind="watch")]
    async with factory() as s:
        with pytest.raises(UnsafeOriginal, match="telegram_incomplete"):
            await snapshot(s, SETTINGS, keys[0])
    async with factory.begin() as s:
        out = await s.get(TelegramOutboxEvent, event.id)
        out.status = "delivered"
        out.delivered_at = OLD
    async with factory() as s:
        rows = [(await snapshot(s, SETTINGS, k))[1] for k in keys]
        lsn = await s.scalar(text("select pg_current_wal_insert_lsn()::text"))
    unavailable = False

    def respond(req):
        if req.url.path.endswith("/list_folder"):
            entry = {**META, ".tag": "file", "content_hash": digest(hashlib.sha256(DATA).digest())}
            return httpx.Response(200, json={"has_more": False, "entries": [entry]})
        if req.url.path.endswith("/download"):
            if unavailable:
                return httpx.Response(409)
            return httpx.Response(
                200, headers={"Dropbox-API-Result": json.dumps(META)}, content=DATA
            )
        assert req.url.path.endswith("/get_metadata")
        return httpx.Response(200, json=META)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        store = Originals(http, "test")

        async def connect(*args):
            return store

        monkeypatch.setattr(Originals, "connect", connect)
        assert await preview_watch(factory, SETTINGS, store) == {
            "verified": 1,
            "bytes": len(DATA),
            "approved": 0,
        }
        assert await preview_watch(
            factory, SETTINGS.model_copy(update={"gate_workspace_id": "other"}), store
        ) == {"verified": 0, "bytes": 0, "approved": 0}
        unavailable = True
        with pytest.raises(httpx.HTTPStatusError):
            await preview_watch(factory, SETTINGS, store)
        unavailable = False
        items = [await prepare(factory, SETTINGS, store, k) for k in rows]
        batch = Batch(items=tuple(items), restore_comment_988=1)
        permit = Permit(batch=batch, lsn=lsn, measured_at=datetime.now(UTC), free_bytes=500_000_000)
        settings = SETTINGS.model_copy(
            update={
                "gate_audio_approved_digest": digest(batch.model_dump_json().encode()),
                "gate_audio_restored_digest": coverage(rows),
                "gate_audio_retention_permit": SecretStr(permit.model_dump_json()),
            }
        )
        await process_approved_batch(settings, factory)
        assert sum(r["records"] for r in await inventory(factory) if r["external"]) == 2
        assert (await preview_watch(factory, SETTINGS, store))["verified"] == 0

        async def read(selector, account=voice.account_id):
            scope = AccessScope(
                "synthetic", frozenset({account}), frozenset({UNCLASSIFIED_PROJECT_ID})
            )
            async with factory() as s:
                return (
                    await _get_reply_context_tool_result(
                        request_id=1,
                        arguments={"task_id": selector},
                        settings=settings,
                        session=s,
                        principal=Principal("test", "test", frozenset(), scope),
                    )
                )["result"]

        assert (await read(f"voice:file:{voice.id}", uuid4()))["isError"]
        for selector in (f"voice:file:{voice.id}", f"watch-voice-file:{watch.id}"):
            res = await read(selector)
            assert res["structuredContent"]["original_ref"] == selector
            assert base64.b64decode(json.loads(res["content"][0]["text"])["data_base64"]) == DATA
        unavailable = True
        assert (await read(f"voice:file:{voice.id}"))["isError"]
        assert (await read(f"watch-voice-file:{watch.id}"))["isError"]
        assert (await read(f"voice:transcript:{voice.id}"))["content"][0]["text"] == "voice text"
        assert "watch text" in (await read(f"watch-voice:{watch.id}"))["content"][0]["text"]


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["not_found", "no_permission", "changed"])
async def test_protect_missing_only_on_confirmed_absence(reason):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/get_metadata"):
            if json.loads(request.content)["path"] == "id:old":
                if reason == "changed":
                    return httpx.Response(200, json={**META, "id": "id:old", "rev": "other"})
                return httpx.Response(
                    409, json={"error": {".tag": "path", "path": {".tag": reason}}}
                )
            return httpx.Response(200, json=META)
        if request.url.path.endswith("/list_folder"):
            return httpx.Response(200, json={"has_more": False, "entries": []})
        if request.url.path.endswith("/upload"):
            return httpx.Response(200, json=META)
        assert request.url.path.endswith("/download")
        return httpx.Response(200, headers={"Dropbox-API-Result": json.dumps(META)}, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        store = Originals(http, "test")
        if reason == "not_found":
            assert await store.protect_missing(Original("id:old", "old"), DATA) is None
            assert paths.count("/2/files/upload") == 1
        else:
            with pytest.raises((UnsafeOriginal, httpx.HTTPError)):
                await store.protect_missing(Original("id:old", "old"), DATA)
            assert len(paths) == 1
