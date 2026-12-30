"""One-snapshot C3 page boundaries without any transport or delivery."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from app.infrastructure import reply_sequence_discovery as discovery
from app.models.domain import ReplyDraft, SendAttempt
from app.worker import reply_sequences as worker
from sqlalchemy import insert, update

from test_reply_sends_postgres import _postgres_sessions, _seed_reply

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _add(
    sessions, seed, number, *, seconds=-120, first="unknown", peer=None, count=2,
    principal="synthetic", sequence=None, mode=None, appointment=None, finished=120,
):
    scope = dict(
        account_id=seed.account_id, project_id=seed.project_id,
        conversation_id=seed.conversation_id, reply_task_id=seed.task_id,
    )
    recipient = peer or str(number)
    drafts = []
    for position in range(count):
        meta = dict(
            id=str(sequence or number), workspace_id="synthetic", principal_subject=principal,
            position=position, size=count, interval_seconds=60,
            scheduled_at=appointment or (NOW + timedelta(seconds=seconds + position)).isoformat(),
            state="stopped" if not position and first == "stop" else "scheduled",
            expected_account="RU", expected_recipient_chat_id=recipient,
        )
        if mode:
            meta["dispatch_mode"] = mode
        drafts.append(dict(
            **scope, id=UUID(int=number * 100 + position),
            trigger_message_id=seed.trigger_message_id, source="synthetic",
            draft_text="synthetic", prompt_context={"reply_sequence": meta},
        ))
    async with sessions.begin() as writer:
        await writer.execute(insert(ReplyDraft), drafts)
        if first and first != "stop":
            writer.add(SendAttempt(
                **scope, reply_draft_id=drafts[0]["id"], principal_subject=principal,
                status=first, account_label="RU", target_chat_id=recipient,
                business_connection_id=seed.business_connection_id,
                finished_at=NOW - timedelta(seconds=finished),
                provider_message_id="1" if first == "sent" else None,
            ))


@pytest.mark.anyio
async def test_whole_journals_behind_blocked_pages_and_global_peer_winner(monkeypatch):
    monkeypatch.setattr(discovery, "FETCH_ROWS", 3)
    async with _postgres_sessions() as sessions:
        assert await worker._discover_due_items(sessions, now=NOW) == ()
        seed = await _seed_reply(sessions)
        for i, status in enumerate(("unknown", "sending", "failed", "stop"), start=1):
            await _add(sessions, seed, i, seconds=-400, first=status)
        # Shared peer needs the global due order, not the earliest scheduled time.
        await _add(sessions, seed, 5, first="sent", seconds=-300, finished=61, peer="0051")
        await _add(sessions, seed, 6, first="sent", seconds=-260, finished=59.999)
        await _add(sessions, seed, 7, first=None, seconds=-180, peer="51")
        await _add(sessions, seed, 8, first="sent", seconds=-140, finished=60)
        await _add(sessions, seed, 9, first=None, seconds=-180, sequence=1, principal="other")
        await _add(sessions, seed, 10, first=None, seconds=100)
        await _add(sessions, seed, 11, first=None, appointment="invalid")
        await _add(sessions, seed, 12, first=None, mode="work")
        await _add(sessions, seed, 13, first=None, appointment=(
            NOW - timedelta(seconds=1)
        ).astimezone(timezone(timedelta(hours=3))).isoformat())
        await _add(sessions, seed, 14, first=None, seconds=0.000001)
        reference = worker._due_items(await worker._discover_sequence_rows(sessions), now=NOW)
        assert [x.draft_id.int for x in reference] == [700, 900, 1300, 801]
        await _add(sessions, seed, 15, first=None, count=51)
        observed = []
        original = worker._page_rows

        def observe(page):
            assert len(page) == 2
            observed.extend(row.draft_id.int for row in page)
            return original(page)

        monkeypatch.setattr(worker, "_page_rows", observe)
        assert await worker._discover_due_items(sessions, now=NOW) == reference
        assert {400, 401}.issubset(observed)
        assert not {100, 200, 300}.intersection(observed)
        assert not {1000, 1200, 1500}.intersection(observed)
        assert set(observed).issuperset({800, 801, 900, 901})


@pytest.mark.anyio
async def test_page_snapshot_does_not_mix_commits_and_is_closed_before_dispatch(monkeypatch):
    monkeypatch.setattr(discovery, "FETCH_ROWS", 1)
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        await _add(sessions, seed, 1, seconds=-240, first="stop")
        await _add(sessions, seed, 2, first=None)
        async with sessions() as reader:
            pages = discovery.journal_pages(reader, now=NOW)
            assert {r.draft_id.int for r in await anext(pages)} == {100, 101}
            async with sessions.begin() as writer:
                await writer.execute(update(ReplyDraft).where(
                    ReplyDraft.id.in_([UUID(int=200), UUID(int=201)])
                ).values(prompt_context={}))
            assert {r.draft_id.int for r in await anext(pages)} == {200, 201}
            with pytest.raises(StopAsyncIteration):
                await anext(pages)
        assert await worker._discover_due_items(sessions, now=NOW) == ()


@pytest.mark.anyio
async def test_attempt_lookup_keeps_unknown_middle_and_sent_predecessors(monkeypatch):
    """The active index is only for finding journals, never filtering their history."""
    from sqlalchemy import text

    monkeypatch.setattr(discovery, "FETCH_ROWS", 2)
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        for i in range(1, 5):
            await _add(sessions, seed, i, count=3, first="sent")
        async with sessions.begin() as writer:
            for i, status in enumerate(("unknown", "sending", "sent", "sent"), start=1):
                writer.add(SendAttempt(
                    account_id=seed.account_id, project_id=seed.project_id,
                    conversation_id=seed.conversation_id, reply_task_id=seed.task_id,
                    reply_draft_id=UUID(int=i * 100 + 1), principal_subject="synthetic",
                    status=status, account_label="RU", target_chat_id=str(i),
                    business_connection_id=seed.business_connection_id,
                    finished_at=NOW - timedelta(seconds=59 if i == 3 else 60),
                    provider_message_id="2" if status == "sent" else None,
                ))
        for ddl in (None, "CREATE INDEX lab_active ON reply_drafts(reply_task_id) WHERE "
                    + discovery._ACTIVE, "DROP INDEX lab_active"):
            if ddl:
                async with sessions.begin() as writer:
                    await writer.execute(text(ddl))
            due = await worker._discover_due_items(sessions, now=NOW)
            assert [item.draft_id.int for item in due] == [402]
