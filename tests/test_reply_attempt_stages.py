"""Synthetic transport and SQL recorder for the post-admission sender boundary."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.infrastructure import reply_sends as adapter
from app.models.domain import Conversation
from sqlalchemy.dialects import postgresql

from test_reply_formatting_send import _context
from test_reply_send_application import _command


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Session:
    def __init__(self, ctx, fault):
        self.live = False
        self.fault = fault
        self.log = []
        self.ctx = ctx
        self.attempt = SimpleNamespace(
            id=uuid4(), reply_draft_id=ctx.draft_id, reply_task_id=ctx.task_id,
            account_id=ctx.account_id, project_id=ctx.project_id,
            conversation_id=ctx.conversation_id, account_label=ctx.account_label,
            target_chat_id=ctx.target_chat_id, status="sending", provider_message_id=None,
            error_code=None, error_detail=None,
        )
        self.dialog = SimpleNamespace(
            status="open", requires_reply=True, last_outbound_at=None, last_message_at=None,
        )
        self.draft = SimpleNamespace(
            prompt_context={}, draft_text=ctx.draft_text, status=ctx.draft_status,
        )

    def in_transaction(self):
        return self.live

    @asynccontextmanager
    async def begin(self):
        assert not self.live
        self.live = True
        self.log.append("begin")
        try:
            yield
            self.log.append("commit")
            if self.fault == "lost_ack":
                self.fault = None
                raise OSError("lost commit response")
        finally:
            self.live = False

    async def rollback(self):
        assert not self.live
        self.log.append("rollback")

    async def get(self, model, key):
        assert self.live and model is Conversation and key == self.ctx.conversation_id
        self.log.append("get dialog")
        return self.dialog

    async def execute(self, statement):
        assert self.live
        sql = " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        value = None
        if sql.startswith("UPDATE reply_tasks "):
            self.log.append("mark covered")
        elif "FROM send_attempts " in sql:
            assert sql.endswith("FOR UPDATE")
            self.log.append("lock attempt")
            value = self.attempt
        elif "FROM conversations " in sql:
            assert sql.endswith("FOR UPDATE")
            self.log.append("lock dialog")
            value = self.dialog
        elif "FROM reply_tasks " in sql:
            if "ORDER BY reply_tasks.id FOR UPDATE" in sql:
                self.log.append("lock tasks")
            else:
                assert "LIMIT" in sql and "FOR UPDATE" not in sql
                self.log.append("remaining")
        elif "FROM reply_drafts " in sql:
            assert sql.endswith("FOR UPDATE")
            self.log.append("lock draft")
            value = self.draft
        else:
            pytest.fail("unexpected SQL statement")
        return SimpleNamespace(scalar_one_or_none=lambda: value)

    def add(self, row):
        assert self.live
        self.log.append(type(row).__name__)


def ready(monkeypatch, fault=None, size=1):
    ctx = _context()
    session = Session(ctx, fault)
    entering = asyncio.Event()
    calls = []

    async def ingress(current):
        assert current is session and session.live
        session.log.append("ingress")

    async def send_plain_message(**kwargs):
        assert not session.live
        calls.append(kwargs)
        session.log.append("dispatch")
        entering.set()
        if fault == "cancel":
            await asyncio.Event().wait()
        return {"ok": True, "result": {"message_id": 17, "text": ctx.draft_text}}

    monkeypatch.setattr(adapter, "lock_dialog_ingress", ingress)
    sender = adapter.SqlTelegramReplySender(
        session=session, telegram=SimpleNamespace(send_plain_message=send_plain_message),
        settings=None,
    )
    reservation = adapter._Reservation(
        context=ctx, attempt=adapter._snapshot_attempt(session.attempt),
        business_connection_id=ctx.origin_connection_id, connections=(),
        covered_task_ids=(ctx.task_id, *(uuid4() for _ in range(size - 1))),
    )

    async def preflight(command):
        session.log.append("prepare")
        return adapter._SendIntent(ctx, (), reservation.covered_task_ids)

    async def probe(intent):
        session.log.append("probe")

    async def reserve(**kwargs):
        session.log.append("reserve")
        return reservation

    async def admit(**kwargs):
        session.log.append("admit")

    monkeypatch.setattr(sender, "_preflight", preflight)
    monkeypatch.setattr(sender, "_probe_connection", probe)
    monkeypatch.setattr(sender, "_reserve", reserve)
    monkeypatch.setattr(sender, "_admit_dispatch", admit)
    return sender, session, entering, calls


START = ["prepare", "probe", "reserve", "admit", "dispatch"]
SUCCESS = [
    "begin", "get dialog", "ingress", "lock attempt", "lock dialog", "lock tasks",
    "lock draft", "mark covered", "remaining", "Message", "AuditLog", "commit",
]


@pytest.mark.anyio
@pytest.mark.parametrize("size", [1, 10, 100])
async def test_attempt_receipt_preserves_lock_order_and_statement_count(monkeypatch, size):
    sender, session, _, calls = ready(monkeypatch, size=size)
    result = await sender.send(_command())
    assert result.sent and result.provider_message_id == "17" and not result.idempotent_replay
    assert len(calls) == 1 and not session.live
    assert session.log == START + SUCCESS


@pytest.mark.anyio
async def test_lost_commit_response_keeps_confirmed_attempt_without_redispatch(monkeypatch):
    sender, session, _, calls = ready(monkeypatch, fault="lost_ack")
    result = await sender.send(_command())
    assert result.sent and result.idempotent_replay and result.provider_message_id == "17"
    assert session.attempt.status == "sent" and len(calls) == 1 and not session.live
    assert session.log == START + SUCCESS + ["rollback", "begin", "lock attempt", "commit"]


@pytest.mark.anyio
async def test_cancellation_inside_dispatch_leaves_reservation_for_recovery(monkeypatch):
    sender, session, entering, calls = ready(monkeypatch, fault="cancel")
    job = asyncio.create_task(sender.send(_command()))
    await asyncio.wait_for(entering.wait(), timeout=3)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert session.attempt.status == "sending" and len(calls) == 1
    assert not session.live and session.log == START


@pytest.mark.anyio
async def test_failed_result_projection_cannot_unwrite_a_confirmed_receipt(monkeypatch):
    sender, session, _, calls = ready(monkeypatch)
    project = sender._attempt_result

    def broken(**kwargs):
        session.log.append("project")
        raise ValueError("synthetic presentation failure")

    monkeypatch.setattr(sender, "_attempt_result", broken)
    with pytest.raises(ValueError, match="synthetic presentation failure"):
        await sender.send(_command())
    assert session.log == START + SUCCESS + ["project"]
    assert session.attempt.status == "sent" and len(calls) == 1 and not session.live
    replay = project(
        attempt=adapter._snapshot_attempt(session.attempt),
        context=session.ctx, idempotent_replay=True,
    )
    assert replay.sent and replay.provider_message_id == "17" and replay.idempotent_replay
