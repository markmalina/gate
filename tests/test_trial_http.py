"""Use the production router, including the transcription wrapper, over HTTP."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.api import acceptance_entry, mcp_routes
from app.application.worker_health import WorkerHealthRegistry
from app.infrastructure.acceptance_supervisor import TrialSupervisor

from test_acceptance_entry import settings
from test_acceptance_path import OWNER
from trial_http_support import application, call


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("profile", ["service", "transcription"])
async def test_trial_reaches_only_installed_supervisor(monkeypatch, profile):
    config = settings()
    supervisor = TrialSupervisor(None, config, None)
    preview = AsyncMock(return_value="exact synthetic preview")
    monkeypatch.setattr(supervisor, "preview", preview)
    app = application(config, None, None, None, profile)
    draft = uuid4()
    args = {"draft_ids": [str(draft)]}
    assert (await call(app, acceptance_entry.NAME, args))["isError"]
    preview.assert_not_awaited()
    app.state.owner_trial = supervisor
    result = await call(app, acceptance_entry.NAME, args)
    assert result["structuredContent"] == {"preview": "exact synthetic preview"}
    preview.assert_awaited_once()
    assert preview.await_args.args[0] == (draft,)


@pytest.mark.anyio
@pytest.mark.parametrize("profile", ["service", "transcription"])
async def test_readiness_uses_installed_worker_registry(monkeypatch, profile):
    app = application(settings(), None, None, None, profile)
    registry = WorkerHealthRegistry()
    app.state.worker_health_registry = registry
    observe = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(mcp_routes, "_require_mcp_principal", AsyncMock(return_value=OWNER))
    monkeypatch.setattr(mcp_routes, "build_owner_reply_readiness", observe)
    result = await call(app, "gate_get_owner_reply_readiness", {
        "account_alias": "RU", "recipient_chat_id": "12345",
    })
    assert not result["isError"]
    observe.assert_awaited_once()
    assert observe.await_args.kwargs["worker_registry"] is registry
