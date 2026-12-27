"""Public MCP context, dispatcher health and synthetic journal boundary checks."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.api import mcp_dialog_errors, mcp_reply_context, mcp_routes
from app.application.worker_health import REPLY_SEQUENCE_WORKER, WorkerHealthRegistry
from app.core.config import Settings
from app.worker import reply_sequences as worker

from test_reply_sequences import _principal, _row


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("field", [
    "conversation_id", "account_id", "task_id", "project_id", "workspace_id", "principal_subject",
])
@pytest.mark.parametrize("blocked", [True, False])
def test_reused_id_never_joins_independent_journals(field, blocked):
    now = datetime.now(UTC)
    first = _row(sequence_id=str(uuid4()), position=0, scheduled_at=now)
    alternate = str(uuid4()) if isinstance(getattr(first, field), str) else uuid4()
    second = replace(first, draft_id=uuid4(), expected_recipient_chat_id="2", **{field: alternate})
    if blocked:
        first = replace(first, attempt_status="unknown")
    expected = {second.draft_id} if blocked else {first.draft_id, second.draft_id}
    for rows in [(first, second), (second, first)]:
        assert {item.draft_id for item in worker._due_items(rows, now=now)} == expected


def test_missing_predecessor_cannot_turn_a_tail_into_a_candidate():
    now = datetime.now(UTC)
    tail = _row(sequence_id=str(uuid4()), position=1, scheduled_at=now)
    assert not worker._due_items([tail], now=now + timedelta(hours=1))


@pytest.mark.anyio
async def test_context_and_freshness_refusal_pass_authenticated_subject(monkeypatch):
    subject = "synthetic-requester"
    principal = replace(_principal(), subject=subject, scopes=frozenset({"gate:inbox:read"}))
    task = uuid4()
    reader = AsyncMock(return_value=None)
    monkeypatch.setattr(mcp_reply_context, "get_reply_context", reader)
    monkeypatch.setattr(mcp_dialog_errors, "get_reply_context", reader)
    args = {"request_id": 1, "principal": principal, "session": AsyncMock()}
    await mcp_reply_context._get_reply_context_tool_result(
        arguments={"task_id": str(task)}, settings=Settings(_env_file=None), **args,
    )
    await mcp_routes._dialog_context_error_result(
        task_id=task, code="context_changed", message="", **args,
    )
    assert [call.kwargs.get("principal_subject") for call in reader.await_args_list] == [
        subject, subject,
    ]


@pytest.mark.anyio
async def test_dispatch_failure_has_an_independent_heartbeat(monkeypatch):
    registry = WorkerHealthRegistry()
    registry.register(REPLY_SEQUENCE_WORKER, enabled=True)
    registry.register("reply_sequence_notice", enabled=True)
    settings = SimpleNamespace(gate_reply_sequence_worker_enabled=True,
                               gate_reply_sequence_poll_seconds=1)
    monkeypatch.setenv("GATE_REPLY_SEQUENCE_NOTICE_GENERATION", str(uuid4()))
    monkeypatch.setattr(worker, "run_reply_sequence_once", AsyncMock(return_value=0))
    notice = AsyncMock(side_effect=[RuntimeError("private"), None])
    monkeypatch.setattr(worker, "dispatch_notice", notice)
    snapshots = []

    async def finish_iteration(_seconds):
        snapshots.append(registry.snapshot())
        if len(snapshots) == 2:
            settings.gate_reply_sequence_worker_enabled = False

    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(sleep=finish_iteration))
    await worker.run_reply_sequence_worker_loop(
        settings=settings, session_factory=None, telegram=None, health_reporter=registry,
    )
    assert notice.await_count == 2
    failed, recovered = snapshots
    assert failed.status == "degraded"
    states = {w.name: w for w in failed.workers}
    assert states[REPLY_SEQUENCE_WORKER].state == "healthy"
    signal = states["reply_sequence_notice"]
    assert signal.state == "degraded" and signal.consecutive_failures == 1
    assert signal.last_error_code == "sequence_notice_dispatch_failed"
    assert "private" not in repr(failed)
    assert recovered.status == "healthy"


@pytest.mark.anyio
async def test_hidden_parent_and_child_never_expose_unreadable_links():
    from app.infrastructure.reply_sequence_state import scoped_sequence_status

    principal = _principal()
    hidden = str(uuid4())
    visible = str(uuid4())
    draft = SimpleNamespace(id=uuid4(), prompt_context={"reply_sequence": {
        "id": visible, "position": 0, "state": "cancelled",
        "continued_by": hidden, "continues_sequence_id": hidden,
    }})
    result = SimpleNamespace(all=lambda: [(draft, None)])
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    status, = await scoped_sequence_status(
        session, scope=principal.access_scope, task_id=uuid4(), principal_subject=principal.subject,
    )
    assert status["sequence_id"] == visible
    assert status["current_sequence_id"] is None
    assert hidden not in repr(status)


@pytest.mark.anyio
async def test_missing_subject_cannot_read_approval_journal():
    from app.infrastructure.reply_sequence_state import scoped_sequence_status

    session = AsyncMock()
    assert await scoped_sequence_status(
        session, scope=_principal().access_scope, task_id=uuid4(), principal_subject=None,
    ) == []
    session.execute.assert_not_awaited()
