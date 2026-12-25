"""Only the attested retired RU deployment may be recovered."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.personal_telegram import product_bridge as bridge
from app.personal_telegram.command_scope import CommandRuntimeError


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_retirement_requires_exact_lease_window_service_and_no_running(monkeypatch):
    stamp = datetime.fromisoformat("2026-12-24T23:21:15+00:00")
    now = datetime.fromisoformat("2026-12-25T00:10:00+00:00")
    monkeypatch.setattr(bridge, "utc_now", lambda: now)
    row = SimpleNamespace(
        id=uuid4(), lease_owner=uuid4(), session_generation=5, lease_generation=12,
        custody_state="prepared", last_verified_generation=12, last_verified_at=stamp,
        lease_expires_at=stamp + timedelta(seconds=30),
    )
    db = SimpleNamespace(get=AsyncMock(return_value=row), scalar=AsyncMock(return_value=None))

    @asynccontextmanager
    async def sessions():
        yield db

    release = AsyncMock()
    journal = SimpleNamespace(
        scope=SimpleNamespace(binding_id=row.id),
        store=SimpleNamespace(sessions=sessions, release_disconnected_owner=release),
    )
    env = {
        "RAILWAY_PROJECT_ID": "4d14a47e-0f3c-47cf-9eb9-893fae7e2044",
        "RAILWAY_ENVIRONMENT_ID": "2a0553a2-7d97-4297-a783-58e154b76730",
        "RAILWAY_SERVICE_ID": "0a53bcba-9be8-459d-bca9-14c55c4b1b96",
        "RAILWAY_DEPLOYMENT_ID": str(uuid4()),
    }
    recover = bridge.recover_retired_owner_1064
    await recover(journal, env)
    release.assert_not_awaited()
    monkeypatch.setattr(bridge, "_RETIRED_1064", bridge.lease_fingerprint(row))
    for key in env:
        await recover(journal, {k: v for k, v in env.items() if k != key})
    for key, changed in (
        ("lease_owner", uuid4()), ("lease_generation", 13), ("session_generation", 6),
        ("custody_state", "revoked"), ("last_verified_generation", 11),
        ("last_verified_at", stamp - timedelta(hours=2)), ("lease_expires_at", now),
    ):
        original = getattr(row, key)
        setattr(row, key, changed)
        await recover(journal, env)
        setattr(row, key, original)
    db.scalar.return_value = uuid4()
    await recover(journal, env)
    db.scalar.return_value = None
    now += timedelta(days=1)
    await recover(journal, env)
    release.assert_not_awaited()
    now -= timedelta(days=1)
    await recover(journal, env)
    release.assert_awaited_once_with(bridge.LeaseToken(row.lease_owner, 12))
    release.side_effect = CommandRuntimeError("session_ownership_lost")
    with pytest.raises(CommandRuntimeError, match="session_ownership_lost"):
        await recover(journal, env)
