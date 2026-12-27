"""T28. No real database, webhooks, message queues or third-party calls."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app import main
from fastapi import FastAPI

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def runtime(monkeypatch):
    events = []
    app = FastAPI()
    settings = SimpleNamespace(
        database_url="synthetic", telegram_bot_token="synthetic",
        gate_telegram_worker_enabled=True,
    )

    @asynccontextmanager
    async def database(_url: str) -> AsyncIterator[SimpleNamespace]:
        events.append("open.db")
        try:
            yield SimpleNamespace(engine=object(), session_factory=object())
        finally:
            events.append("close.db")

    @asynccontextmanager
    async def http() -> AsyncIterator[object]:
        events.append("open.http")
        try:
            yield object()
        finally:
            events.append("close.http")

    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "database_runtime_lifespan", database)
    monkeypatch.setattr(main, "build_telegram_http_client", http)
    monkeypatch.setattr(main, "build_readiness_service", lambda _: object())
    monkeypatch.setattr(main, "TelegramClient", lambda **_: object())
    monkeypatch.setattr(main, "_reconcile_all_telegram_webhooks", AsyncMock())
    monkeypatch.setattr(main, "run_telegram_worker_managed_loop", AsyncMock())
    return app, settings, events


def assert_released(app):
    for attribute in (
        "watch_wake_event", "watch_update_wake", "dropbox_call_wake_event",
        "worker_health_registry", "database_runtime", "telegram_client", "http_client",
        "beta_model_http_client", "readiness_service",
    ):
        assert not hasattr(app.state, attribute), attribute


@pytest.mark.parametrize("stage", ["database", "http", "audio"])
async def test_partial_start_failure_releases_resources(runtime, monkeypatch, stage):
    app, _, events = runtime
    before = asyncio.all_tasks()

    def fail(*_args, **_kwargs):
        raise RuntimeError("startup failure")

    monkeypatch.setattr(main, {
        "database": "database_runtime_lifespan",
        "http": "build_telegram_http_client",
        "audio": "_start_audio_workers",
    }[stage], fail)
    with pytest.raises(RuntimeError, match="startup failure"):
        async with main.lifespan(app):
            pytest.fail("unavailable resource")
    assert events == {
        "database": [], "http": ["open.db", "close.db"],
        "audio": ["open.db", "open.http", "close.http", "close.db"],
    }[stage]
    assert not asyncio.all_tasks() - before
    assert_released(app)


async def test_reentry_does_not_replace_active_runtime_or_duplicate_consumers(runtime):
    app, settings, events = runtime
    async with main.lifespan(app):
        original = app.state.database_runtime
        with pytest.raises(RuntimeError, match="already active"):
            async with main.lifespan(app):
                pytest.fail("duplicate consumer")
        assert app.state.database_runtime is original
    assert_released(app)
    settings.gate_telegram_worker_enabled = False
    async with main.lifespan(app):
        assert app.state.database_runtime is not original
    assert events == ["open.db", "open.http", "close.http", "close.db"] * 2
    main.run_telegram_worker_managed_loop.assert_called_once()
    assert_released(app)


async def test_failed_worker_does_not_skip_other_consumers(runtime, monkeypatch, caplog):
    app, settings, events = runtime
    settings.gate_reply_sequence_worker_enabled = True
    entered = asyncio.Event()
    started = []

    async def busy(*_args, **_kwargs):
        started.append(asyncio.current_task())
        entered.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            events.append("sql.rollback")

    async def fail(**_kwargs):
        await entered.wait()
        raise RuntimeError("private marker")

    monkeypatch.setattr(main, "run_telegram_worker_managed_loop", busy)
    monkeypatch.setattr(main, "run_reply_sequence_worker_loop", fail)
    try:
        with pytest.raises(RuntimeError, match="private marker"):
            async with main.lifespan(app):
                await entered.wait()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        assert events[-3:] == ["sql.rollback", "close.http", "close.db"]
        assert "reply_sequence" in caplog.text
        assert "private marker" not in caplog.text
        assert_released(app)
    finally:
        for task in started:
            task.cancel()
        await asyncio.gather(*started, return_exceptions=True)


async def test_webhook_failure_drains_sibling_rpc_before_http_close(monkeypatch):
    siblings = []
    started = asyncio.Event()

    async def blocked(*_):
        siblings.append(asyncio.current_task())
        if len(siblings) == 3:
            started.set()
        await asyncio.Future()

    async def fail(*_):
        await started.wait()
        raise RuntimeError("synthetic webhook failure")

    monkeypatch.setattr(main, "reconcile_telegram_webhook_with_retries", fail)
    for name in ("alpha", "beta", "become"):
        monkeypatch.setattr(main, f"reconcile_{name}_telegram_webhook_with_retries", blocked)
    try:
        with pytest.raises((ExceptionGroup, RuntimeError)):
            await asyncio.wait_for(main._reconcile_all_telegram_webhooks(None, None), 2)
        assert len(siblings) == 3 and all(task.cancelled() for task in siblings)
    finally:
        for task in siblings:
            task.cancel()
        await asyncio.gather(*siblings, return_exceptions=True)


async def test_second_stop_waits_for_active_rpc_cleanup(runtime, monkeypatch):
    app, _, events = runtime
    entered = asyncio.Event()
    draining = asyncio.Event()
    allow_release = asyncio.Event()

    async def busy(*_args, **_kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await allow_release.wait()
            events.append("rpc.release")

    async def serve():
        async with main.lifespan(app):
            await asyncio.Future()

    monkeypatch.setattr(main, "run_telegram_worker_managed_loop", busy)
    task = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.wait_for(draining.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert events == ["open.db", "open.http"]
    finally:
        allow_release.set()
        if not task.cancelling():
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert events[-3:] == ["rpc.release", "close.http", "close.db"]
    assert_released(app)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ("off", []),
        ("telegram", ["worker", "reply_sequence", "reply_document_cleanup"]),
        ("watch", ["watch_wake", "watch_mark"]),
        ("archive", ["watch_wake", "watch_mark", "watch_archive"]),
        ("full", [
            "alpha_transcription", "beta_space", "worker", "reply_sequence",
            "reply_document_cleanup", "watch_voice", "watch_wake", "watch_mark",
            "watch_archive", "watch_transcription", "dropbox_call",
        ]),
    ],
)
async def test_consumer_profiles(runtime, monkeypatch, profile, expected):
    from pydantic import SecretStr

    app, settings, _ = runtime
    full = profile == "full"
    telegram = full or profile == "telegram"
    settings.gate_telegram_worker_enabled = telegram
    settings.gate_reply_sequence_worker_enabled = telegram
    settings.gate_document_cleanup_enabled = telegram
    settings.gate_watch_voice_enabled = full
    settings.gate_dropbox_call_intake_enabled = full
    settings.gate_beta_connector_enabled = full
    settings.telegram_beta_bot_token = SecretStr("synthetic")
    settings.gate_watch_webhook_enabled = full or profile in {"watch", "archive"}
    # A configured downstream flag must never start a child when its parent is off.
    settings.gate_watch_webhook_archive_enabled = profile != "watch"
    settings.gate_watch_webhook_transcription_admission = SecretStr(
        "" if profile == "archive" else "synthetic"
    )
    monkeypatch.setattr(main, "notice_generation", lambda: None)
    monkeypatch.setattr(main, "_alpha_transcription_configured", lambda _: full)
    if full:
        monkeypatch.setattr(
            "app.infrastructure.beta_connector_binding.reconcile_beta_connector_binding",
            AsyncMock(),
        )
    monkeypatch.setattr(main, "reconcile_beta_katya_space_binding", AsyncMock())
    calls = []

    async def tick(*_args, **_kwargs):
        calls.append(asyncio.current_task().get_name())
        await asyncio.Future()

    for name in (
        "_reconcile_all_telegram_webhooks",
        "run_alpha_transcription_worker_loop",
        "run_telegram_worker_managed_loop", "run_reply_sequence_worker_loop",
        "run_reply_document_cleanup_loop", "run_watch_voice_worker_loop",
        "run_watch_webhook_loop", "run_watch_mark_loop", "run_watch_archive_loop",
        "run_watch_transcription_loop", "run_dropbox_call_worker_loop",
    ):
        monkeypatch.setattr(main, name, tick)
    if full:
        monkeypatch.setattr("app.worker.beta_space.run_beta_space_worker_loop", tick)
    before = asyncio.all_tasks()
    async with main.lifespan(app):
        await asyncio.sleep(0)
        assert calls == ["reconciliation", *expected]
    assert not asyncio.all_tasks() - before
    assert_released(app)


async def test_admission_stops_before_draining_every_active_task():
    from app.bootstrap.workers import WorkerTasks

    tasks = WorkerTasks()
    started = []
    stopping = []
    both = asyncio.Event()

    async def consume():
        started.append(asyncio.current_task().get_name())
        try:
            await asyncio.Future()
        finally:
            stopping.append(asyncio.current_task().get_name())
            if len(stopping) == 2:
                both.set()
            await both.wait()

    tasks.start("first", consume)
    with pytest.raises(RuntimeError):
        tasks.start("first", consume)
    tasks.start("second", consume)
    await asyncio.sleep(0)
    await asyncio.wait_for(tasks.stop(), 2)
    with pytest.raises(RuntimeError):
        tasks.start("third", consume)
    assert started == ["first", "second"]
    assert stopping == ["second", "first"]


async def test_compatibility_exports_share_the_same_operations():
    from app.application import watch_source
    from app.infrastructure import dropbox_audio, watch_voice_operations
    from app.worker import dropbox_calls, watch_voice

    assert dropbox_calls.DropboxCallWorkerError is dropbox_audio.DropboxCallWorkerError
    assert dropbox_calls._verify_account_id is dropbox_audio._verify_account_id
    assert dropbox_calls._refresh_access_token is dropbox_audio._refresh_access_token
    assert watch_voice.source_entry is watch_source.source_entry
    assert watch_voice.transcribe_claimed_note is watch_voice_operations.transcribe_claimed_note
    assert watch_voice.process_watch_voice is watch_voice_operations.process_watch_voice
