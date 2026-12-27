"""Process liveness, deployment readiness, and redacted worker health routes."""

import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.api.admin_auth import require_admin_bearer
from app.application.readiness import (
    CheckReadinessService,
    ReadinessComponentStatus,
    ReadinessFailureCode,
    ReadinessResult,
)
from app.application.route_health import summarize_routes
from app.application.worker_health import (
    WorkerHealthRegistry,
    WorkerRuntimeState,
)
from app.core.config import Settings, get_settings
from app.infrastructure.route_observations import read_routes

router = APIRouter()
settings_dependency = Depends(get_settings)


class ReadinessChecksResponse(BaseModel):
    """Public component states."""

    model_config = ConfigDict(extra="forbid")
    database: ReadinessComponentStatus
    migrations: ReadinessComponentStatus


class ReadinessResponse(BaseModel):
    """Explicit public schema for deployment readiness."""

    model_config = ConfigDict(extra="forbid")
    status: Literal["ready", "not_ready"]
    reason: ReadinessFailureCode | None
    checks: ReadinessChecksResponse


class WorkerHealthResponse(BaseModel):
    """One bounded worker observation without identities or exception details."""

    model_config = ConfigDict(extra="forbid")
    name: str
    enabled: bool
    state: WorkerRuntimeState
    consecutive_failures: int
    heartbeat_age_seconds: float | None
    last_error_code: str | None
    last_failure_age_seconds: float | None


class OperationsHealthResponse(BaseModel):
    """Owner-only aggregate worker health."""

    model_config = ConfigDict(extra="forbid")
    status: Literal["healthy", "degraded"]
    reason: Literal["worker_registry_unavailable"] | None
    workers: tuple[WorkerHealthResponse, ...]


def _get_readiness_service(request: Request) -> CheckReadinessService | None:
    service = getattr(request.app.state, "readiness_service", None)
    return service if isinstance(service, CheckReadinessService) else None


def _get_worker_health_registry(request: Request) -> WorkerHealthRegistry | None:
    registry = getattr(request.app.state, "worker_health_registry", None)
    return registry if isinstance(registry, WorkerHealthRegistry) else None


@router.get("/live")
async def live() -> dict[str, str]:
    """Report that the ASGI process can serve requests."""

    return {"status": "alive", "service": "gate"}


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def ready(request: Request) -> JSONResponse:
    """Report DB/schema readiness without leaking infrastructure details."""

    service = _get_readiness_service(request)
    result = (
        await service.execute()
        if service is not None
        else ReadinessResult(
            ready=False,
            database=ReadinessComponentStatus.UNKNOWN,
            migrations=ReadinessComponentStatus.UNKNOWN,
            reason=ReadinessFailureCode.CHECK_FAILED,
        )
    )
    payload = ReadinessResponse(
        status="ready" if result.ready else "not_ready",
        reason=result.reason,
        checks=ReadinessChecksResponse(
            database=result.database,
            migrations=result.migrations,
        ),
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK if result.ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )



@router.get(
    "/admin/ops/health",
    response_model=OperationsHealthResponse,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": OperationsHealthResponse},
    },
)
async def operations_health(
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    settings: Settings = settings_dependency,
) -> JSONResponse:
    """Return owner-only redacted worker degradation evidence."""

    require_admin_bearer(authorization=authorization, settings=settings)
    registry = _get_worker_health_registry(request)
    if registry is None:
        unavailable = OperationsHealthResponse(
            status="degraded",
            reason="worker_registry_unavailable",
            workers=(),
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=unavailable.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    snapshot = registry.snapshot(observed_at=datetime.now(UTC))
    payload = OperationsHealthResponse(
        status=snapshot.status,
        reason=None,
        workers=tuple(
            WorkerHealthResponse(
                name=worker.name,
                enabled=worker.enabled,
                state=worker.state,
                consecutive_failures=worker.consecutive_failures,
                heartbeat_age_seconds=worker.heartbeat_age_seconds,
                last_error_code=worker.last_error_code,
                last_failure_age_seconds=worker.last_failure_age_seconds,
            )
            for worker in snapshot.workers
        ),
    )
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if snapshot.status == "healthy"
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=payload.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/ops/routes", include_in_schema=False)
async def route_observations(
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    settings: Settings = settings_dependency,
) -> JSONResponse:
    """On-demand diagnostics only. Never participates in orchestrator readiness."""
    require_admin_bearer(authorization=authorization, settings=settings)
    registry = _get_worker_health_registry(request)
    try:
        db = await read_routes(request.app.state.database_runtime.session_factory)
    except Exception:
        db = None
    now = datetime.now(UTC)
    snapshot = registry.snapshot(observed_at=now) if registry is not None else None
    states = summarize_routes(
        snapshot, db, recovery_seconds=settings.gate_reply_send_recovery_stale_seconds,
    )
    sha = settings.deployment_sha
    return JSONResponse(
        headers={"Cache-Control": "no-store"},
        content={
            "source_sha": sha if re.fullmatch("[0-9a-f]{40}", sha) else None,
            "routes": states,
            "database": db,
            "volume": "unknown",
            "write_verified": False,
            "sequence_limit": settings.gate_reply_sequence_max_in_flight,
            "sequence_poll_seconds": settings.gate_reply_sequence_poll_seconds,
            "last_successful_poll_seconds": {
                name: registry.success_age(name, now) for name in states
                if snapshot and any(worker.name == name for worker in snapshot.workers)
            } if registry is not None else {},
            "heartbeat_seconds": {
                worker.name: worker.heartbeat_age_seconds
                for worker in snapshot.workers if worker.name in states
            } if snapshot is not None else {},
        },
    )
