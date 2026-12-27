"""Owner diagnostics on isolated storage with no transport or caller data."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.api.health_routes import router
from app.application.route_health import summarize_routes
from app.application.telegram_processing import AcceptTelegramReceiptCommand
from app.application.worker_health import TELEGRAM_WORKER
from app.bootstrap.telegram import build_worker_health
from app.core.config import Settings, get_settings
from app.core.telegram_connectors import TelegramConnectorKey
from app.infrastructure.route_observations import read_routes
from app.infrastructure.telegram_processing import SqlTelegramReceiptStore
from app.models.domain import AuditLog
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

from test_reply_sends_postgres import _postgres_sessions, _seed_reply


@pytest.fixture
def anyio_backend():
    return "asyncio"


def health():
    registry = build_worker_health(True, False, lambda: None)
    registry.record_success(TELEGRAM_WORKER, observed_at=datetime.now(UTC))
    return registry


def test_route_failures_are_distinct():
    registry = health()
    db = dict(read_only=False, queue_permissions=True, missing_lease_time=0,
              unclassified=0, dead_letters=0, due_over_600s=0, due_120_to_600s=0,
              leases=0, due=0)

    def state(values, **kwargs):
        return summarize_routes(registry.snapshot(), values, recovery_seconds=900, **kwargs)

    assert state(db)["telegram"] == "idle"
    assert state(None)["telegram"] == "database_unknown"
    assert state(db, volume_full=True)["telegram"] == "volume_full"
    assert state(db | {"read_only": True})["telegram"] == "read_only"
    assert state(db | {"queue_permissions": False})["telegram"] == "missing_queue_grants"
    assert state(db | {"missing_lease_time": 1})["telegram"] == "unknown"
    assert state(db | {"due": 1})["telegram"] == "processing"
    assert state(db | {"due_120_to_600s": 2})["telegram"] == "due_age_warning"
    registry.record_success(TELEGRAM_WORKER, observed_at=datetime.now(UTC) - timedelta(days=1))
    assert state(db)["telegram"] == "unknown"
    assert state(None)["reply_sequence_notice"] == "disabled"


@pytest.mark.anyio
async def test_read_only_routes_do_not_load_or_return_private_fields():
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        marker = "fixture_message_not_for_health"
        async with sessions() as writer:
            writer.add(AuditLog(actor=marker, action="reply_sequence_owner_notice",
                                metadata_={"state": "unknown", "private": marker}))
            await writer.commit()
            for index, seconds in enumerate((5, 180, 640)):
                body = {"business_connection_id": seed.business_connection_id,
                        "chat": {"id": 12345}, "from": {"id": 12345},
                        "message_id": index + 1, "text": marker}
                await SqlTelegramReceiptStore(writer).create_if_absent(AcceptTelegramReceiptCommand(
                    bot_key=TelegramConnectorKey.BUSINESS.value, update_id=index + 1,
                    payload={"update_id": index + 1, "business_message": body},
                    received_at=datetime.now(UTC) - timedelta(seconds=seconds),
                ))
        app = FastAPI()
        app.include_router(router)
        app.state.worker_health_registry = health()
        app.state.database_runtime = SimpleNamespace(session_factory=sessions)
        app.dependency_overrides[get_settings] = lambda: Settings(
            _env_file=None, ADMIN_BEARER_TOKEN=marker, RAILWAY_GIT_COMMIT_SHA=marker,
        )
        seen = []

        @event.listens_for(sessions.kw["bind"].sync_engine, "before_cursor_execute")
        def collect(_conn, _cursor, statement, *_):
            seen.append(statement.strip())

        url = "/admin/ops/routes"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(url)).status_code == 403
            assert not seen
            client.headers["authorization"] = "Bearer " + marker
            result = await client.get(url)
            assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
            assert marker not in result.text and "12345" not in result.text
            assert result.json()["source_sha"] is None
            db = result.json()["database"]
            assert db["due"] == 3 and db["unknown_notices"] == 1
            assert db["due_under_120s"] == db["due_120_to_600s"] == db["due_over_600s"] == 1
            assert result.json()["routes"]["telegram"] == "due_age_critical"
            assert seen[0] == "SET TRANSACTION READ ONLY"
            assert len(seen) == 3 and "payload" not in seen[2]
            assert (await read_routes(sessions))["oldest_due_seconds"] >= 640
            del app.state.database_runtime
            unavailable = (await client.get(url)).json()
            assert unavailable["database"] is None
            assert unavailable["routes"]["telegram"] == "database_unknown"
