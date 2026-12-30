"""Synthetic request → private owner command → one durable execution."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from app.api import acceptance_entry, mcp_metadata_routes
from app.application.acceptance_plan import NOTICE, TASK
from app.core.config import Settings
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_supervisor import TrialSupervisor
from app.infrastructure.acceptance_text import execute_text
from app.models.domain import AuditLog, SendAttempt
from app.services.telegram import TelegramClient
from sqlalchemy import select

from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER, _drafts
from test_acceptance_text import _ack, _probe, _sender
from trial_http_support import application, call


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
    snapshots = []

    async def authenticate(*, authorization, settings, lifetime):
        lifetime.expires = int(datetime.now(UTC).timestamp()) + 86400
        return OWNER

    auth = AsyncMock(side_effect=authenticate)
    monkeypatch.setattr(acceptance_entry, "authenticate_trial", auth)

    async def transport(req):
        data = json.loads(req.content)
        if req.url.path.endswith("/getBusinessConnection"):
            return httpx.Response(200, json=await _probe(data["business_connection_id"]))
        assert req.url.path.endswith("/sendMessage")
        if data["text"] != NOTICE:
            snapshots.append(await second.status())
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
            app = application(config, supervisor, factory, telegram, "service")
            return await call(app, acceptance_entry.NAME, args)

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
            links = [urlsplit(line) for line in preview.splitlines() if line.startswith("https:")]
            assert len(links) == 2 and "МСК" in preview
            assert all((u.netloc, u.path) == ("t.me", "/gate_m_bot") for u in links)
            command, stop = [parse_qs(u.query)["text"][0] for u in links]
            assert command == "/gate_test " + selected._pending.plan.fingerprint()
            assert stop == f"/gate_test_stop {TASK}"
            assert await selected.status() == "pending_here"
            watcher = selected._task
            assert (await submit(selected, raw))["structuredContent"]["preview"] == preview
            assert selected._task is watcher
            assert (await submit(selected, {"draft_ids": [str(uuid4())]}))["isError"]
            assert "Bearer" not in preview and str(ids[0]) not in preview
            assert not calls
            if mode == "shutdown":
                await selected.stop()
                await ingress(902, command)
                assert not calls and await second.status() == "no_decision"
                replacement = next(item for item in (first, second) if item is not selected)
                fresh = await submit(replacement, raw)
                assert not fresh["isError"] and fresh["structuredContent"]["preview"] != preview
                await ingress(903, command)
                assert await replacement.status() == "pending_here" and not calls
                return
            else:
                if mode == "revoke":
                    await ingress(901, stop)
                await ingress(902, command)
                await ingress(903, command)
                if mode != "revoke":
                    assert await second.status() == "approved_1_unreserved"
                decided.set()
                outcome = await asyncio.wait_for(selected._task, timeout=60)
                assert outcome == {"accept": "sent", "revoke": "revoked", "lost": "unknown"}[mode]
                assert len(calls) == {"accept": 2, "revoke": 0, "lost": 1}[mode]
            assert await first.status() == await second.status() == {
                "accept": "notice_confirmed", "revoke": "revoked",
                "lost": "approved_1_unknown",
            }[mode]
            assert snapshots == ([] if mode == "revoke" else ["approved_1_reserved"])
            previous = calls.copy()
            assert (await submit(TrialSupervisor(factory, config, telegram), raw))["isError"]
            assert previous == calls
        finally:
            await first.stop()
            await second.stop()


@pytest.mark.anyio
async def test_two_step_status_survives_restart_without_replay(trial):  # noqa: F811
    factory, ids, ingress = await _drafts(trial, SimpleNamespace(param=2))
    async with factory.begin() as s:
        pending, _ = await run.prepare(s, OWNER, ids, review_expiry=await run._now(s) + 3600)
    await ingress(920, "/gate_test " + pending.plan.fingerprint())
    async with factory.begin() as s:
        decision = await ledger._locked(s, TASK)
        active = await run.approved_execution(s, pending, decision)

    calls = []

    async def deliver(connection, recipient, content):
        calls.append(content)
        return _ack(content)

    async with factory() as s:
        assert await execute_text(
            _sender(s), active.plan, OWNER, active.proof, ids[0], probe=_probe, deliver=deliver
        ) == "sent"

    reader = TrialSupervisor(factory, settings(), None)
    assert await reader.status() == "approved_2_unreserved"
    proposal = run._proposal_id(pending.plan.fingerprint())
    async with factory.begin() as s:
        row = await s.get(AuditLog, proposal)
        original = row.metadata_
        row.metadata_ = {**original, "drafts": str(ids[0])}
    assert await reader.status() == "approved_check_receipts"
    async with factory.begin() as s:
        row = await s.get(AuditLog, proposal)
        row.metadata_ = original
        attempt = (await s.scalars(select(SendAttempt))).one()
        message_id = attempt.provider_message_id
        attempt.provider_message_id = ""
    assert await reader.status() == "approved_check_receipts"
    async with factory.begin() as s:
        attempt = (await s.scalars(select(SendAttempt))).one()
        attempt.provider_message_id = message_id
        target = attempt.target_chat_id
        attempt.target_chat_id = "30303"
    assert await reader.status() == "approved_check_receipts"
    async with factory.begin() as s:
        attempt = (await s.scalars(select(SendAttempt))).one()
        attempt.target_chat_id = target
        marker = await s.get(AuditLog, ledger._id("projected", ids[0]))
        await s.delete(marker)
    assert await reader.status() == "approved_1_projection_pending"
    async with factory.begin() as s:
        attempt = (await s.scalars(select(SendAttempt))).one()
        attempt.status = "unknown"
    assert await reader.status() == "approved_check_receipts"
    assert len(calls) == 1 and reader._task is None
