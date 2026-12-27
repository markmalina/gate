"""One ASGI process, healthy schema, no external database or actual worker."""

from datetime import UTC, datetime, timedelta

import pytest
from app.api.health_routes import router
from app.application.readiness import CheckReadinessService, ReadinessSnapshot
from app.application.worker_health import TELEGRAM_WORKER
from app.bootstrap.telegram import build_worker_health
from app.core.config import Settings, get_settings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


class _Ready:
    async def inspect(self) -> ReadinessSnapshot:
        heads = frozenset({"private_revision"})
        return ReadinessSnapshot(expected_heads=heads, current_heads=heads)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_green_api_does_not_hide_blocked_worker_or_expose_private_details() -> None:
    registry = build_worker_health(True, False, lambda: None)
    app = FastAPI()
    app.include_router(router)
    app.state.worker_health_registry = registry
    app.state.readiness_service = CheckReadinessService(_Ready())
    settings = Settings(_env_file=None, ADMIN_BEARER_TOKEN="synthetic-admin-token")
    app.dependency_overrides[get_settings] = lambda: settings
    owner = {"Authorization": "Bearer synthetic-admin-token"}
    now = datetime.now(UTC)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        registry.record_success(TELEGRAM_WORKER, observed_at=now - timedelta(minutes=5))
        live = await client.get("/live")
        ready = await client.get("/ready")
        assert live.status_code == ready.status_code == 200
        assert live.json()["status"] == "alive"
        assert ready.json()["status"] == "ready"
        assert "private_revision" not in ready.text
        assert (await client.get("/admin/ops/health")).status_code == 403

        stale = await client.get("/admin/ops/health", headers=owner)
        assert stale.status_code == 503
        assert stale.headers["cache-control"] == "no-store"
        workers = {w["name"]: w for w in stale.json()["workers"]}
        assert workers["telegram"]["last_error_code"] == "worker_heartbeat_stale"
        assert workers["reply_sequence"]["state"] == "disabled"
        assert workers["reply_sequence_notice"]["state"] == "disabled"

        registry.record_failure(TELEGRAM_WORKER, observed_at=now, error_code="chat_id_123456789")
        failed = await client.get("/admin/ops/health", headers=owner)
        assert failed.status_code == 503
        assert "worker_iteration_failed" in failed.text
        for response in (live, ready, stale, failed):
            assert "123456789" not in response.text
            assert "synthetic-admin-token" not in response.text

        registry.record_success(TELEGRAM_WORKER, observed_at=datetime.now(UTC))
        idle = await client.get("/admin/ops/health", headers=owner)
        assert idle.status_code == 200
        assert "123456789" not in idle.text


def test_future_heartbeat_cannot_keep_a_stopped_worker_healthy() -> None:
    registry = build_worker_health(True, False, lambda: None)
    now = datetime.now(UTC)
    registry.record_success(TELEGRAM_WORKER, observed_at=now + timedelta(hours=4))
    snapshot = registry.snapshot(observed_at=now)
    assert snapshot.status == "degraded"
    worker = next(w for w in snapshot.workers if w.name == TELEGRAM_WORKER)
    assert worker.last_error_code == "worker_heartbeat_unknown"
    assert worker.heartbeat_age_seconds is None
