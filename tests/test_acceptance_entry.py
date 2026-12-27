"""Synthetic request → private owner command → one durable execution."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from app.api import acceptance_entry, mcp_metadata_routes, mcp_routes
from app.application.acceptance_plan import NOTICE, TASK
from app.core.config import Settings
from app.infrastructure.acceptance_supervisor import TrialSupervisor
from app.services.telegram import TelegramClient

from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER, _drafts
from test_acceptance_text import _ack, _probe


@pytest.fixture
def anyio_backend():
    return "asyncio"


def settings():
    return Settings(
        _env_file=None,
        GATE_ENV="production",
        GATE_MCP_ENABLED=True,
        GATE_ACCOUNT_RU_SEND_ENABLED=True,
        GATE_ACCOUNT_BY_SEND_ENABLED=True,
        GATE_SEND_ENABLED=True,
        GATE_TELEGRAM_WORKER_ENABLED=True,
        GATE_REPLY_SEQUENCE_WORKER_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://test.invalid",
        MCP_PUBLIC_RESOURCE_URL="https://test.invalid/mcp",
        GATE_WATCH_VOICE_WORK_OWNER_SUBJECT=OWNER.subject,
        TELEGRAM_BOT_USERNAME="gate_m_bot",
        MCP_OAUTH_JWKS_URL="https://test.invalid/jwks",
    )


@pytest.mark.parametrize("personal", [False, True])
def test_business_preview_does_not_change_personal_command_diagnostics(personal):
    config = settings().model_copy(update={"gate_personal_command_tools_enabled": personal})
    before = mcp_metadata_routes._mcp_metadata(
        settings=config.model_copy(update={"gate_account_by_send_enabled": False})
    )
    after = mcp_metadata_routes._mcp_metadata(settings=config)
    assert before["personal_commands"]["enabled"] is personal
    assert after["personal_commands"] == before["personal_commands"]
    assert acceptance_entry.NAME not in before["write_tools"]
    assert after["write_tools"].count(acceptance_entry.NAME) == 1
    assert after["send_tools"] == before["send_tools"]
    assert after["read_only_tools"] == before["read_only_tools"]


def test_discovery_only_for_configured_service():
    config = settings()
    (descriptor,) = acceptance_entry.descriptors(config)
    assert descriptor["annotations"]["destructiveHint"]
    assert descriptor["annotations"]["openWorldHint"]
    assert not descriptor["annotations"]["readOnlyHint"]
    assert descriptor["inputSchema"]["properties"]["draft_ids"]["maxItems"] == 7
    for changes in (
        {"gate_env": "test"},
        {"deployment_service": "by"},
        {"gate_account_by_send_enabled": False},
        {"gate_reply_sequence_worker_enabled": False},
        {"gate_send_enabled": False},
        {"mcp_auth_mode": "temporary_bearer"},
    ):
        assert not acceptance_entry.descriptors(config.model_copy(update=changes))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["accept", "revoke", "shutdown", "lost", "deny"])
async def test_trial_entry(trial, request, monkeypatch, mode):  # noqa: F811
    factory, ids, ingress = await _drafts(trial, request)
    config = settings()
    decided = asyncio.Event()

    async def pause(seconds):
        assert 0 < seconds <= 15
        await decided.wait()

    monkeypatch.setattr("app.infrastructure.acceptance_supervisor._wait", pause)
    calls = []
    auth = AsyncMock(return_value=OWNER)
    monkeypatch.setattr(acceptance_entry, "authenticate_trial", auth)

    async def transport(req):
        data = json.loads(req.content)
        if req.url.path.endswith("/getBusinessConnection"):
            return httpx.Response(200, json=await _probe(data["business_connection_id"]))
        assert req.url.path.endswith("/sendMessage")
        calls.append(data["text"])
        if mode == "lost":
            raise httpx.ReadTimeout("synthetic")
        result = _ack(data["text"])
        if data["text"] == NOTICE:
            result["result"] = {
                "text": NOTICE,
                "message_id": 510,
                "chat": {"type": "private", "id": 10101},
            }
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        telegram = TelegramClient("fixture", "https://test.invalid", http_client=client)
        first = TrialSupervisor(factory, config, telegram)
        second = TrialSupervisor(factory, config, telegram)
        raw = {"draft_ids": [str(item) for item in ids]}

        async def submit(supervisor, args):
            state = SimpleNamespace(
                owner_trial=supervisor, database_runtime=SimpleNamespace(session_factory=factory)
            )
            return (
                await mcp_routes.mcp_endpoint(
                    payload={
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": acceptance_entry.NAME, "arguments": args},
                    },
                    request=SimpleNamespace(app=SimpleNamespace(state=state)),
                    authorization="Bearer synthetic",
                    settings=config,
                    telegram=telegram,
                    session=None,
                )
            )["result"]

        try:
            for bad in [
                None,
                {},
                {"draft_ids": [str(uuid4())] * 8},
                {**raw, "confirmed": True},
                {**raw, "executor": "fake"},
                {**raw, "text": "changed"},
            ]:
                assert (await submit(first, bad))["isError"]
            auth.assert_not_awaited()
            if mode == "deny":
                auth.side_effect = ValueError("sensitive")
                failure = await submit(first, raw)
                assert failure["isError"] and "sensitive" not in repr(failure)
                assert not calls and first._task is None
                return
            results = await asyncio.gather(submit(first, raw), submit(second, raw))
            assert sum(item["isError"] for item in results) == 1, results
            index = next(i for i, item in enumerate(results) if not item["isError"])
            selected = (first, second)[index]
            preview = results[index]["structuredContent"]["preview"]
            command = re.search(r"/gate_test [0-9a-f]{64}", preview).group()
            assert "Bearer" not in preview and str(ids[0]) not in preview
            assert not calls
            if mode == "shutdown":
                await selected.stop()
                await ingress(902, command)
                assert not calls
            else:
                if mode == "revoke":
                    await ingress(901, f"/gate_test_stop {TASK}")
                await ingress(902, command)
                await ingress(903, command)
                decided.set()
                outcome = await asyncio.wait_for(selected._task, timeout=60)
                assert outcome == {"accept": "sent", "revoke": "revoked", "lost": "unknown"}[mode]
                assert len(calls) == {"accept": 2, "revoke": 0, "lost": 1}[mode]
            previous = calls.copy()
            assert (await submit(TrialSupervisor(factory, config, telegram), raw))["isError"]
            assert previous == calls
        finally:
            await first.stop()
            await second.stop()
