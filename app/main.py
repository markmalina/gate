"""Application factory for the Gate backend."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from app.api import acceptance_entry
from app.application.worker_health import WorkerHealthRegistry
from app.bootstrap.audio import build_watch_signals
from app.bootstrap.resources import reserve_lifespan
from app.bootstrap.routing import install_routes
from app.bootstrap.telegram import build_worker_health
from app.bootstrap.workers import WorkerTasks
from app.core.config import Settings, get_settings
from app.infrastructure.acceptance_supervisor import TrialSupervisor
from app.infrastructure.beta_space import reconcile_beta_katya_space_binding
from app.infrastructure.database import DatabaseRuntime, database_runtime_lifespan
from app.infrastructure.openai_project_budget import ProjectBudget, bind_project_budget
from app.infrastructure.readiness import build_readiness_service
from app.infrastructure.sequence_notice import generation as notice_generation
from app.services.telegram import TelegramClient, build_telegram_http_client
from app.services.telegram_alpha_webhook import (
    reconcile_alpha_telegram_webhook_with_retries,
)
from app.services.telegram_become_webhook import (
    reconcile_become_telegram_webhook_with_retries,
)
from app.services.telegram_beta_webhook import (
    reconcile_beta_telegram_webhook_with_retries,
)
from app.services.telegram_webhook import reconcile_telegram_webhook_with_retries
from app.worker.alpha_transcriptions import run_alpha_transcription_worker_loop
from app.worker.dropbox_calls import run_dropbox_call_worker_loop
from app.worker.openai_recovery import run_batch
from app.worker.reply_documents import run_reply_document_cleanup_loop
from app.worker.reply_sequences import run_reply_sequence_worker_loop
from app.worker.telegram_processing import (
    run_telegram_worker_managed_loop,
)
from app.worker.watch_voice import run_watch_voice_worker_loop
from app.worker.watch_webhook import run_watch_mark_loop, run_watch_webhook_loop
from app.worker.watch_webhook_archive import run_watch_archive_loop
from app.worker.watch_webhook_transcription import run_watch_transcription_loop

logger = logging.getLogger(__name__)


async def _reconcile_all_telegram_webhooks(
    settings: Settings,
    http_client: httpx.AsyncClient,
) -> None:
    async with asyncio.TaskGroup() as group:
        for reconcile in (
            reconcile_telegram_webhook_with_retries,
            reconcile_alpha_telegram_webhook_with_retries,
            reconcile_beta_telegram_webhook_with_retries,
            reconcile_become_telegram_webhook_with_retries,
        ):
            group.create_task(reconcile(settings, http_client))


def _configured_value(settings: object, attribute: str) -> bool:
    value = getattr(settings, attribute, None)
    if value is None:
        return False
    reveal = getattr(value, "get_secret_value", None)
    if callable(reveal):
        return bool(reveal())
    return bool(value)


def _alpha_transcription_configured(settings: object) -> bool:
    return all(
        _configured_value(settings, attribute)
        for attribute in (
            "openai_api_key",
            "dropbox_call_app_key",
            "dropbox_call_app_secret",
            "dropbox_call_refresh_token",
            "dropbox_call_account_id",
        )
    )


def _start_message_workers(
    tasks: WorkerTasks,
    *,
    settings: Settings,
    database_runtime: DatabaseRuntime,
    telegram: TelegramClient,
    worker_health: WorkerHealthRegistry,
    telegram_worker_enabled: bool,
    reply_sequence_worker_enabled: bool,
) -> None:
    if telegram_worker_enabled:
        tasks.start(
            "worker",
            partial(
                run_telegram_worker_managed_loop,
                settings,
                health_reporter=worker_health,
            )
        )
    if reply_sequence_worker_enabled:
        tasks.start(
            "reply_sequence",
            partial(
                run_reply_sequence_worker_loop,
                settings=settings,
                session_factory=database_runtime.session_factory,
                telegram=telegram,
                health_reporter=worker_health,
            )
        )
    if getattr(settings, "gate_document_cleanup_enabled", False):
        tasks.start(
            "reply_document_cleanup",
            partial(run_reply_document_cleanup_loop, database_runtime.session_factory)
        )


def _start_audio_workers(
    tasks: WorkerTasks,
    *,
    settings: Settings,
    database_runtime: DatabaseRuntime,
    watch_wake_event: asyncio.Event,
    watch_wake_enabled: bool,
    watch_mark_wake: asyncio.Event,
    watch_archive_wake: asyncio.Event | None,
    watch_transcription_wake: asyncio.Event | None,
    watch_update_wake: asyncio.Event | None,
    dropbox_call_worker_enabled: bool,
    dropbox_call_wake_event: asyncio.Event,
) -> None:
    permit = getattr(settings, "gate_audio_retention_permit", None)
    if getattr(settings, "gate_audio_retention_poll", False):
        from app.worker.audio_retention import retention_loop

        tasks.start(
            "audio_retention",
            partial(retention_loop, settings, database_runtime.session_factory)
        )
    elif permit and permit.get_secret_value():
        from app.worker.audio_retention import process_approved_batch

        tasks.start(
            "audio_retention",
            partial(process_approved_batch, settings, database_runtime.session_factory)
        )
    else:
        from app.worker.audio_expiry import enabled, expiry_loop

        if enabled(getattr(settings, "gate_workspace_id", "")):
            tasks.start(
                "audio_expiry_14d",
                partial(expiry_loop, database_runtime.session_factory)
            )
    if getattr(settings, "gate_watch_voice_enabled", False):
        tasks.start(
            "watch_voice",
            partial(
                run_watch_voice_worker_loop,
                settings=settings,
                session_factory=database_runtime.session_factory,
            )
        )
    if watch_wake_enabled:
        tasks.start(
            "watch_wake",
            partial(
                run_watch_webhook_loop,
                settings, database_runtime.session_factory,
                watch_wake_event,
                watch_archive_wake, watch_mark_wake,
            )
        )
        tasks.start(
            "watch_mark",
            partial(
                run_watch_mark_loop,
                settings, database_runtime.session_factory, watch_mark_wake
            )
        )
    if watch_archive_wake is not None:
        tasks.start(
            "watch_archive",
            partial(
                run_watch_archive_loop,
                settings, database_runtime.session_factory, watch_archive_wake,
                watch_transcription_wake, watch_update_wake,
            )
        )
    if watch_transcription_wake is not None:
        tasks.start(
            "watch_transcription",
            partial(
                run_watch_transcription_loop,
                settings, database_runtime.session_factory, watch_transcription_wake,
                mark_wake=watch_update_wake,
            )
        )
    if dropbox_call_worker_enabled:
        tasks.start(
            "dropbox_call",
            partial(
                run_dropbox_call_worker_loop,
                settings=settings,
                session_factory=database_runtime.session_factory,
                intake_wake=dropbox_call_wake_event,
            )
        )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Permit sequential restarts but never two consumer sets for one app."""

    with reserve_lifespan(_app):
        async with _running_lifespan(_app):
            yield


@asynccontextmanager
async def _running_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    telegram_worker_enabled = getattr(settings, "gate_telegram_worker_enabled", False)
    reply_sequence_worker_enabled = getattr(
        settings,
        "gate_reply_sequence_worker_enabled",
        False,
    )
    dropbox_call_worker_enabled = getattr(
        settings,
        "gate_dropbox_call_intake_enabled",
        False,
    )
    beta_enabled = getattr(settings, "gate_beta_connector_enabled", False)
    signals = build_watch_signals(settings)
    _app.state.watch_wake_event = asyncio.Event()
    _app.state.dropbox_call_wake_event = asyncio.Event()
    _app.state.watch_update_wake = signals.update
    alpha_transcription_enabled = _alpha_transcription_configured(settings)
    worker_health = build_worker_health(
        telegram_worker_enabled, reply_sequence_worker_enabled, notice_generation
    )
    _app.state.worker_health_registry = worker_health
    async with database_runtime_lifespan(settings.database_url) as database_runtime:
        _app.state.database_runtime = database_runtime
        production_budget = getattr(settings, "gate_env", "") == "production"
        try:
            if getattr(settings, "gate_become_connector_enabled", False):
                from app.infrastructure.become_connector_binding import (
                    reconcile_become_connector_binding,
                )

                await reconcile_become_connector_binding(
                    settings,
                    database_runtime.session_factory,
                )
            if beta_enabled:
                from app.infrastructure.beta_connector_binding import (
                    reconcile_beta_connector_binding,
                )
                from app.worker.beta_space import run_beta_space_worker_loop

                await reconcile_beta_connector_binding(
                    settings,
                    database_runtime.session_factory,
                )
                await reconcile_beta_katya_space_binding(
                    settings,
                    database_runtime.session_factory,
                )
            async with build_telegram_http_client() as http_client:
                tasks = WorkerTasks()
                try:
                    # Neutral process-wide name for shared outbound HTTP. Keep the
                    # Beta alias until its ingress is migrated independently.
                    _app.state.http_client = http_client
                    _app.state.beta_model_http_client = http_client
                    api_base_url = os.getenv(
                        "TELEGRAM_API_BASE_URL",
                        "https://api.telegram.org",
                    )
                    _app.state.telegram_client = TelegramClient(
                        credential=settings.telegram_bot_token,
                        api_base_url=api_base_url,
                        http_client=http_client,
                    )
                    if production_budget:
                        bind_project_budget(ProjectBudget(
                            database_runtime.session_factory, settings.gate_workspace_id,
                            _app.state.telegram_client if (
                                settings.gate_send_enabled and settings.gate_account_ru_send_enabled
                                and api_base_url == "https://api.telegram.org"
                            ) else None,
                        ))
                    if beta_enabled:
                        _app.state.beta_telegram_client = TelegramClient(
                            credential=settings.telegram_beta_bot_token.get_secret_value(),
                            api_base_url=api_base_url,
                            http_client=http_client,
                        )
                    _app.state.readiness_service = build_readiness_service(
                        database_runtime.engine
                    )
                    tasks.start(
                        "reconciliation",
                        partial(
                            _reconcile_all_telegram_webhooks,
                            settings,
                            http_client,
                        )
                    )
                    if alpha_transcription_enabled:
                        tasks.start(
                            "alpha_transcription",
                            partial(
                                run_alpha_transcription_worker_loop,
                                settings=settings,
                                session_factory=database_runtime.session_factory,
                            )
                        )
                    if beta_enabled:
                        tasks.start(
                            "beta_space",
                            partial(
                                run_beta_space_worker_loop,
                                settings=settings,
                                sessions=database_runtime.session_factory,
                                telegram=_app.state.beta_telegram_client,
                                http_client=http_client,
                            )
                        )
                    _start_message_workers(
                        tasks,
                        settings=settings,
                        database_runtime=database_runtime,
                        telegram=_app.state.telegram_client,
                        worker_health=worker_health,
                        telegram_worker_enabled=telegram_worker_enabled,
                        reply_sequence_worker_enabled=reply_sequence_worker_enabled,
                    )
                    _start_audio_workers(
                        tasks,
                        settings=settings,
                        database_runtime=database_runtime,
                        watch_wake_event=_app.state.watch_wake_event,
                        watch_wake_enabled=signals.enabled,
                        watch_mark_wake=signals.mark,
                        watch_archive_wake=signals.archive,
                        watch_transcription_wake=signals.transcription,
                        watch_update_wake=signals.update,
                        dropbox_call_worker_enabled=dropbox_call_worker_enabled,
                        dropbox_call_wake_event=_app.state.dropbox_call_wake_event,
                    )
                    if production_budget and getattr(settings, "gate_archive_990_grant", ""):
                        tasks.start(
                            "archive990",
                            partial(
                                run_batch, settings, database_runtime.session_factory, http_client
                            ),
                        )
                    if acceptance_entry.configured(settings) and api_base_url == "https://api.telegram.org":
                        _app.state.owner_trial = TrialSupervisor(
                            database_runtime.session_factory, settings, _app.state.telegram_client
                        )
                    yield
                finally:
                    try:
                        try:
                            if hasattr(_app.state, "owner_trial"):
                                supervisor = _app.state.owner_trial
                                delattr(_app.state, "owner_trial")
                                await supervisor.stop()
                        finally:
                            await tasks.stop()
                    finally:
                        if hasattr(_app.state, "readiness_service"):
                            delattr(_app.state, "readiness_service")
                        if hasattr(_app.state, "telegram_client"):
                            delattr(_app.state, "telegram_client")
                        if hasattr(_app.state, "beta_telegram_client"):
                            delattr(_app.state, "beta_telegram_client")
                        if hasattr(_app.state, "beta_model_http_client"):
                            delattr(_app.state, "beta_model_http_client")
                        if hasattr(_app.state, "http_client"):
                            delattr(_app.state, "http_client")
        finally:
            if production_budget:
                bind_project_budget(None)
            delattr(_app.state, "database_runtime")


async def telegram_http_exception_handler(
    request: Request,
    exc: Exception,
) -> Response:
    """Acknowledge valid but unsupported Telegram updates instead of retrying forever."""

    if not isinstance(exc, StarletteHTTPException):
        raise exc
    is_unsupported_telegram_update = (
        request.url.path == "/telegram/webhook"
        and exc.status_code == 400
        and exc.detail == "Unsupported Telegram update"
    )
    if not is_unsupported_telegram_update:
        return await http_exception_handler(request, exc)

    payload = await _safe_request_json(request)
    if not isinstance(payload, dict):
        return await http_exception_handler(request, exc)

    update_id = payload.get("update_id")
    if type(update_id) is not int:
        return await http_exception_handler(request, exc)

    update_types = _telegram_update_types(payload)
    logger.warning(
        "Acknowledging unsupported Telegram update: update_id=%s types=%s",
        update_id,
        ",".join(update_types) or "unknown",
    )
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "ignored": True,
            "reason": "unsupported_update",
            "update_id": update_id,
            "update_types": update_types,
        },
    )


async def telegram_unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> Response:
    """Acknowledge poison Telegram updates so Telegram can drain its retry queue."""

    if request.url.path != "/telegram/webhook":
        logger.exception("Unhandled request exception")
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal Server Error"},
        )

    payload = await _safe_request_json(request)
    update_id = payload.get("update_id") if isinstance(payload, dict) else None
    update_types = _telegram_update_types(payload) if isinstance(payload, dict) else []
    logger.exception(
        "Acknowledging failing Telegram update: update_id=%s types=%s error_type=%s",
        update_id if update_id is not None else "unknown",
        ",".join(update_types) or "unknown",
        exc.__class__.__name__,
    )
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "ignored": True,
            "reason": "handler_exception",
            "error_type": exc.__class__.__name__,
            "update_id": update_id,
            "update_types": update_types,
        },
    )


async def _safe_request_json(request: Request) -> object | None:
    try:
        body: object = await request.json()
        return body
    except Exception:
        return None


def _telegram_update_types(payload: dict[str, object]) -> list[str]:
    return sorted(str(key) for key in payload if key != "update_id")


def create_app() -> FastAPI:
    """Create the FastAPI app for cloud deployment."""

    app = FastAPI(
        title="Gate",
        description="Cloud-first FastAPI communication gateway backend.",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_exception_handler(StarletteHTTPException, telegram_http_exception_handler)
    app.add_exception_handler(Exception, telegram_unhandled_exception_handler)
    install_routes(app)
    return app


app = create_app()
