"""Reapprove stopped replies through the real MCP router and a synthetic Telegram sender."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from app.api import mcp_routes
from app.core.config import get_settings
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.models.domain import SendAttempt
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from sqlalchemy import select

from test_dialog_snapshots_postgres import receive
from test_reply_sends_postgres import _command, _postgres_sessions, _seed_reply, _settings
from test_reply_sequence_tailstop_postgres import Recorder, clock, tick

sequence_clock = clock


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def mcp(sessions, seed, telegram, monkeypatch) -> AsyncIterator:
    """Replace only the authenticated principal and provider transport."""
    principal = _command(seed, seed.draft_ids[0]).principal
    principal = replace(principal, scopes=principal.scopes | {
        "gate:status:read", "gate:inbox:read", "gate:drafts:write",
    })
    settings = _settings().model_copy(update={"gate_mcp_enabled": True})

    async def authorize(*, required_scope, **kwargs):
        assert required_scope in principal.scopes
        return principal

    async def session_dependency():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(mcp_routes, "_require_mcp_principal", authorize)
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[mcp_routes.get_db_session] = session_dependency
    app.dependency_overrides[mcp_routes.get_telegram_client] = lambda: telegram
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        listing = await client.post("/mcp", json={"id": 0, "method": "tools/list"})
        assert listing.status_code == 200
        tools = {item["name"]: item for item in listing.json()["result"]["tools"]}

        async def call(name, arguments):
            Draft202012Validator(tools[name]["inputSchema"]).validate(arguments)
            response = await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert response.status_code == 200, response.text
            result = response.json()["result"]["structuredContent"]
            Draft202012Validator(tools[name]["outputSchema"]).validate(result)
            return result

        yield call


async def context(call, seed):
    result = await call("gate_get_reply_context", {"task_id": str(seed.task_id)})
    assert result["context_ready"], result
    return result


async def prepare(call, seed, review, *texts):
    drafts = []
    for value in texts:
        draft = await call("gate_save_reply_draft", {
            "task_id": str(seed.task_id),
            "expected_context_snapshot": review["context_snapshot"],
            "expected_context_revision": review["context_revision"],
            "text_format": "plain",
            "text": value,
            "follow_up": True,
        })
        assert not draft["sent"], draft
        drafts.append(draft)
    return drafts


async def approve(call, seed, review, drafts, mode, *, previous=None):
    return await call("gate_queue_approved_reply_sequence", {
        "dispatch_mode": mode,
        "expected_context_revision": review["context_revision"],
        "expected_account": "RU",
        "expected_recipient_chat_id": seed.recipient_chat_id,
        "interval_seconds": 60,
        "confirmed": True,
        "draft_ids": [draft["draft_id"] for draft in drafts],
        "expected_payload_sha256s": [draft["formatting"]["payload_sha256"] for draft in drafts],
        **({"continues_sequence_id": previous["sequence_id"]} if previous else {}),
    })


async def send(call, draft, sequence=None):
    return await call("gate_send_approved_reply", {
        "confirmed": True,
        "draft_id": draft["draft_id"],
        **draft["confirmation"],
        **({"sequence_id": sequence["sequence_id"]} if sequence else {}),
    })


def sequence_status(review, sequence):
    return next(
        item for item in review["reply_sequences"] if item["sequence_id"] == sequence["sequence_id"]
    )


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "change"), [
    ("scheduled", "inbound"), ("scheduled", "owner"), ("scheduled", None),
    ("work", "inbound"), ("work", "owner"), ("work", None), ("work", "edit"),
    ("work", "other_work"),
])
async def test_reapprove_exact_tail_and_stop_again(
    mode, change, sequence_clock, monkeypatch,  # noqa: F811
):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        class SpacedReceipts(Recorder):
            async def send_plain_message(self, **kwargs):
                await super().send_plain_message(**kwargs)
                return {"ok": True, "result": {"message_id": 1000 + len(self.plain_calls) * 10}}

        telegram = SpacedReceipts()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B", "C")
            assert (await send(call, drafts[0]))["error"] == "sequence_approval_required"
            initial = await approve(call, seed, review, drafts, mode)
            assert initial["queued"] and not initial["sent"]

            async def deliver(draft, series):
                if mode == "work":
                    assert await tick(sessions, telegram, now) == 0
                    return (await send(call, draft, series))["sent"]
                return await tick(sessions, telegram, now) == 1

            now[0] = datetime.fromisoformat(initial["items"][0]["scheduled_at"]) + timedelta(
                seconds=1,
            )
            assert await deliver(drafts[0], initial), await context(call, seed)
            await receive(sessions, seed, update_id=1011, content={
                "voice": {"file_id": "synthetic-voice"},
            })
            reviewed = await context(call, seed)
            stopped = sequence_status(reviewed, initial)
            assert stopped["stop_reason"] == "recipient_replied"
            assert stopped["stop_event_ref"] == reviewed["dialog_events"][-1]["event_ref"]
            assert stopped["sent_count"] == 1
            assert [(item["state"], item.get("text")) for item in stopped["items"]] == [
                ("sent", None), ("cancelled", "B"), ("cancelled", "C"),
            ]
            if mode == "work":
                refused = await send(call, drafts[1], initial)
                assert refused["error"] == "context_changed" and refused["sent"] is False
            assert await tick(sessions, telegram, now) == 0

            tail = await prepare(call, seed, reviewed, "B", "C")
            reversed_tail = await approve(call, seed, reviewed, tail[::-1], mode, previous=initial)
            assert reversed_tail["error"] == "continuation_mismatch"
            continued = await approve(call, seed, reviewed, tail, mode, previous=initial)
            assert continued["queued"]
            duplicate = await prepare(call, seed, reviewed, "B", "C")
            assert (await approve(
                call, seed, reviewed, duplicate, mode, previous=initial,
            ))["error"] == "continuation_unavailable"
            now[0] += timedelta(minutes=1)
            assert await deliver(tail[0], continued)
            assert [item["text"] for item in telegram.plain_calls] == ["A", "B"]

            # A late echo of A belongs to the same logical series even after a
            # fresh approval of B and C created a new delivery journal entry.
            await receive(sessions, seed, owner=True, update_id=1012, content={
                "message_id": 1010, "text": "A",
            })
            b_id = 1020
            # The exact confirmed echo is part of the series. A duplicate webhook
            # and a distinct webhook for that same confirmed send do not stop C.
            for update_id in (1013, 1013, 1014):
                await receive(sessions, seed, owner=True, update_id=update_id, content={
                    "message_id": b_id, "text": "B",
                })
            if change == "edit":
                await receive(
                    sessions, seed, owner=True, update_id=1015, kind="edited_business_message",
                    content={"message_id": b_id, "text": "B edited"},
                )
            elif change == "other_work":
                latest = await context(call, seed)
                independent = await call("gate_save_reply_draft", {
                    "task_id": str(seed.task_id), "follow_up": True,
                    "expected_context_snapshot": latest["context_snapshot"],
                    "text_format": "plain", "text": "Independent approved reply",
                })
                assert (await send(call, independent))["sent"]
            elif change is not None:
                await receive(
                    sessions, seed, owner=change == "owner", update_id=1015,
                    content={"message_id": 1021, "text": "Another dialog event"},
                )

            now[0] += timedelta(minutes=2)
            delivered = await deliver(tail[1], continued)
            if change is not None:
                assert not delivered
                final_review = await context(call, seed)
                new_stop = sequence_status(final_review, continued)
                assert new_stop["stop_reason"] == {
                    "owner": "owner_sent", "inbound": "recipient_replied", "edit": "dialog_edited",
                    "other_work": "other_work_send",
                }[change]
                assert new_stop["items"][1]["state"] == "cancelled"
                last = await prepare(call, seed, final_review, "C")
                final = await approve(call, seed, final_review, last, mode, previous=continued)
                assert final["queued"]
                now[0] += timedelta(minutes=1)
                assert await deliver(last[0], final)
            else:
                assert delivered
                last, final = tail[1:], continued
            if mode == "work":
                replay = await send(call, last[0], final)
                assert replay["sent"] and replay["idempotent_replay"]
            expected = ["A", "B", "C"]
            if change == "other_work":
                expected.insert(2, "Independent approved reply")
            assert [item["text"] for item in telegram.plain_calls] == expected


@pytest.mark.anyio
async def test_single_work_reapproval_races_at_final_admission(monkeypatch):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            original = await prepare(call, seed, review, "A")
            first = await approve(call, seed, review, original, "work")
            await receive(sessions, seed, update_id=100)
            assert (await send(call, original[0], first))["error"] == "context_changed"
            next_review = await context(call, seed)
            tail = await prepare(call, seed, next_review, "A")
            continued = await approve(call, seed, next_review, tail, "work", previous=first)
            entered, proceed = asyncio.Event(), asyncio.Event()
            admit = SqlTelegramReplySender._admit_dispatch

            async def wait_for_inbound(self, **kwargs):
                entered.set()
                await proceed.wait()
                return await admit(self, **kwargs)

            monkeypatch.setattr(SqlTelegramReplySender, "_admit_dispatch", wait_for_inbound)
            pending = asyncio.create_task(send(call, tail[0], continued))
            await asyncio.wait_for(entered.wait(), timeout=5)
            await receive(sessions, seed, owner=True, update_id=101)
            proceed.set()
            result = await asyncio.wait_for(pending, timeout=5)
            assert result["error"] == "context_changed" and result["sent"] is False
            stopped = sequence_status(result["current_context"], continued)
            assert stopped["ambiguous_count"] == 0
            assert stopped["items"][0]["error_code"] == "context_changed"
            assert telegram.plain_calls == []


@pytest.mark.anyio
async def test_unknown_work_delivery_cannot_be_reapproved(monkeypatch):
    class LostAck(Recorder):
        async def send_plain_message(self, **kwargs):
            await super().send_plain_message(**kwargs)
            raise httpx.ReadTimeout("synthetic response lost")

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = LostAck()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B")
            initial = await approve(call, seed, review, drafts, "work")
            result = await send(call, drafts[0], initial)
            assert result["status"] == "unknown" and not result["sent"]
            await receive(sessions, seed, update_id=100)
            next_review = await context(call, seed)
            stopped = sequence_status(next_review, initial)
            assert stopped["ambiguous_count"] == 1
            assert stopped["items"][0]["state"] == "unknown"
            fresh = await prepare(call, seed, next_review, "A", "B")
            denied = await approve(call, seed, next_review, fresh, "work", previous=initial)
            assert denied["error"] == "continuation_unavailable"
            assert len(telegram.plain_calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("missing", ["provider_message_id", "finished_at"])
async def test_incomplete_receipt_agrees_with_stop_without_resending(monkeypatch, missing):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B")
            initial = await approve(call, seed, review, drafts, "work")
            assert (await send(call, drafts[0], initial))["sent"]
            proven = await send(call, drafts[0], initial)
            assert proven["idempotent_replay"] and proven["sent"]
            assert sequence_status(await context(call, seed), initial)["sent_count"] == 1

            async with sessions.begin() as session:
                attempt = (await session.scalars(select(SendAttempt))).one()
                assert attempt.status == "sent"
                assert attempt.provider_message_id and attempt.finished_at
                setattr(attempt, missing, None)

            replay = await send(call, drafts[0], initial)
            assert replay["idempotent_replay"] and not replay["sent"]
            assert replay["status"] == "unknown"
            await receive(sessions, seed, update_id=1011)
            stopped = await call("gate_stop_reply_sequence", stop_request(seed, initial))
            latest = await context(call, seed)
            history = sequence_status(latest, initial)
            for result in (stopped, history):
                assert result["state"] == "stopped" and not result["auto_resume"]
                assert result["unknown_count"] == 1 and result["sent_count"] == 0
            assert history["items"][0]["state"] == "unknown"
            assert history["ambiguous_count"] == 1
            tail = await prepare(call, seed, latest, "B")
            denied = await approve(call, seed, latest, tail, "work", previous=initial)
            assert denied["error"] == "continuation_unavailable"
            assert [item["text"] for item in telegram.plain_calls] == ["A"]
            async with sessions() as session:
                stored = (await session.scalars(select(SendAttempt))).one()
                assert stored.status == "sent" and getattr(stored, missing) is None


@pytest.mark.anyio
async def test_new_same_id_event_invalidates_prepared_continuation(monkeypatch):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A")
            first = await approve(call, seed, review, drafts, "work")
            await receive(sessions, seed, update_id=100)
            current = await context(call, seed)
            tail = await prepare(call, seed, current, "A")
            await receive(
                sessions, seed, update_id=101, kind="edited_business_message",
                content={"message_id": 100, "text": "Edited after review"},
            )
            rejected = await approve(call, seed, current, tail, "work", previous=first)
            assert rejected["error"] == "context_changed" and rejected["sent"] is False
            latest = rejected["current_context"]
            assert latest["context_snapshot"] == current["context_snapshot"]
            assert latest["context_revision"] != current["context_revision"]
            assert sequence_status(latest, first)["continued_by"] is None
            assert telegram.plain_calls == []


def stop_request(seed, sequence):
    from uuid import uuid4

    return {
        "request_id": str(uuid4()), "reply_task_id": str(seed.task_id),
        "sequence_id": sequence["sequence_id"], "expected_account": "RU",
        "expected_recipient_chat_id": seed.recipient_chat_id, "intent": "stop",
    }


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["scheduled", "work"])
@pytest.mark.parametrize("dest", ["scheduled", "work"])
async def test_minute_follows_approved_tail_across_modes(
    source, dest, monkeypatch, sequence_clock,  # noqa: F811
):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B")
            initial = await approve(call, seed, review, drafts, source)
            first = datetime.fromisoformat(initial["items"][0]["scheduled_at"])
            now[0] = first + timedelta(seconds=2, microseconds=125000)
            if source == "work":
                assert (await send(call, drafts[0], initial))["sent"]
            else:
                assert await tick(sessions, telegram, now) == 1
            finished = now[0]
            await receive(sessions, seed, update_id=1011)
            latest = await context(call, seed)
            tail = await prepare(call, seed, latest, "B")
            second = await approve(call, seed, latest, tail, dest, previous=initial)
            due = datetime.fromisoformat(second["items"][0]["scheduled_at"])
            assert due == finished + timedelta(seconds=60)
            replaced = await call("gate_stop_reply_sequence", stop_request(seed, initial))
            assert replaced["state"] == "replaced"
            assert replaced["continued_by"] == second["sequence_id"]
            for elapsed in (0, 5, 59.999):
                now[0] = finished + timedelta(seconds=elapsed)
                if dest == "work":
                    refused = await send(call, tail[0], second)
                    assert refused["error"] == "sequence_not_due" and refused["sent"] is False
                assert await tick(sessions, telegram, now) == 0
                assert len(telegram.plain_calls) == 1
            now[0] = due
            if dest == "work":
                assert (await send(call, tail[0], second))["sent"]
            else:
                assert await tick(sessions, telegram, now) == 1
            now[0] += timedelta(seconds=1)
            assert await tick(sessions, telegram, now) == 0
            assert [x["text"] for x in telegram.plain_calls] == ["A", "B"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["scheduled", "work"])
async def test_exact_owner_stop_is_sticky_and_idempotent(
    mode, monkeypatch, sequence_clock,  # noqa: F811
):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B", "C")
            original = await approve(call, seed, review, drafts, mode)
            now[0] = datetime.fromisoformat(original["items"][0]["scheduled_at"])
            if mode == "work":
                assert (await send(call, drafts[0], original))["sent"]
            else:
                assert await tick(sessions, telegram, now) == 1
            args = stop_request(seed, original)
            for change in ({"expected_account": "BY"}, {"expected_recipient_chat_id": "23456"}):
                result = await call("gate_stop_reply_sequence", {**args, **change})
                assert result == {"error": "sequence_unavailable"}
            for replay in (False, True):
                result = await call("gate_stop_reply_sequence", args)
                assert result["sent_count"] == 1 and result["stopped_count"] == 2
                assert result["idempotent_replay"] is replay
            now[0] += timedelta(minutes=5)
            assert await tick(sessions, telegram, now) == 0
            assert await tick(sessions, telegram, now) == 0
            if mode == "work":
                assert (await send(call, drafts[1], original))["error"] == "context_changed"
            status = sequence_status(await context(call, seed), original)
            assert status["stop_reason"] == "owner_cancelled" and not status["auto_resume"]
            assert status["stopped_count"] == 2 and status["pending_count"] == 0
            assert [x["text"] for x in telegram.plain_calls] == ["A"]


@pytest.mark.anyio
async def test_empty_middle_tail_keeps_first_receipt(
    monkeypatch, sequence_clock,  # noqa: F811
):
    now = sequence_clock
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B")
            original = await approve(call, seed, review, drafts, "work")
            now[0] = datetime.fromisoformat(original["items"][0]["scheduled_at"])
            assert (await send(call, drafts[0], original))["sent"]
            due = now[0] + timedelta(minutes=1)
            previous = original
            for update in (1011, 1012):
                await receive(sessions, seed, update_id=update)
                latest = await context(call, seed)
                tail = await prepare(call, seed, latest, "B")
                previous = await approve(call, seed, latest, tail, "work", previous=previous)
                assert datetime.fromisoformat(previous["items"][0]["scheduled_at"]) == due
            assert (await send(call, tail[0], previous))["error"] == "sequence_not_due"
            args = stop_request(seed, original)
            assert (await call("gate_stop_reply_sequence", args))["state"] == "replaced"
            conflict = await call("gate_stop_reply_sequence", {
                **args, "sequence_id": previous["sequence_id"],
            })
            assert conflict["error"] == "sequence_unavailable"
            now[0] = due
            assert (await send(call, tail[0], previous))["sent"]
            assert [x["text"] for x in telegram.plain_calls] == ["A", "B"]


@pytest.mark.anyio
async def test_owner_stop_before_final_admission(monkeypatch):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        telegram = Recorder()
        async with mcp(sessions, seed, telegram, monkeypatch) as call:
            review = await context(call, seed)
            drafts = await prepare(call, seed, review, "A", "B")
            initial = await approve(call, seed, review, drafts, "work")
            admit = SqlTelegramReplySender._admit_dispatch

            async def stop_first(self, **kwargs):
                status = await call("gate_stop_reply_sequence", stop_request(seed, initial))
                assert status["in_flight_count"] == 1 and status["stopped_count"] == 1
                return await admit(self, **kwargs)

            monkeypatch.setattr(SqlTelegramReplySender, "_admit_dispatch", stop_first)
            result = await send(call, drafts[0], initial)
            assert result["error"] == "context_changed" and result["sent"] is False
            assert telegram.plain_calls == []
