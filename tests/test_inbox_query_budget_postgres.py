"""F3 and T07. Synthetic scoped reads in one disposable PostgreSQL schema."""

from datetime import timedelta
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.core.mcp_security import AccessScope
from app.infrastructure.mcp_inbox import build_unanswered_list, get_reply_context
from app.models.domain import (
    Conversation,
    Message,
    Person,
    PersonIdentity,
    ReplyTask,
)
from sqlalchemy import event, update
from sqlalchemy.engine import make_url

from test_reply_sends_postgres import _postgres_sessions, _seed_reply


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _fixture(sessions):
    seed = await _seed_reply(sessions, draft_count=0)
    person_id = uuid4()
    async with sessions.begin() as session:
        session.add(Person(id=person_id, display_name="fixture"))
        await session.flush()
        session.add(PersonIdentity(
            person_id=person_id, account_id=seed.account_id, platform="telegram",
            platform_user_id=seed.recipient_chat_id, is_verified=True,
        ))
        await session.execute(update(Conversation).where(
            Conversation.id == seed.conversation_id
        ).values(person_id=person_id))
        await session.execute(update(ReplyTask).where(
            ReplyTask.id == seed.task_id
        ).values(person_id=person_id))
        trigger = await session.get(Message, seed.trigger_message_id)
        now = trigger.received_at
        common = dict(
            bot_id=seed.bot_id, account_id=seed.account_id, project_id=seed.project_id,
            business_connection_id=seed.business_connection_id,
        )
        expected = [str(trigger.id)]
        for n in range(100):
            identifier = uuid4()
            if n < 3:
                expected.append(str(identifier))
            session.add(Message(
                **common, id=identifier, direction="outbound", source="telegram",
                event_type="business_message", chat_id=seed.recipient_chat_id,
                sender_id="999", recipient_id=seed.recipient_chat_id, text=f"out-{n}",
                sent_at=now+timedelta(seconds=n+1 if n < 3 else -n), payload={},
            ))
        tasks = []
        for n in range(99):
            dialog_id, trigger_id = uuid4(), uuid4()
            chat_id = str(50000+n)
            session.add(Conversation(
                **common, id=dialog_id, chat_id=chat_id, status="open",
                requires_reply=True, last_message_at=now, last_inbound_at=now,
            ))
            session.add(Message(
                **common, id=trigger_id, direction="inbound", source="telegram",
                event_type="business_message", chat_id=chat_id, sender_id=chat_id,
                text=f"in-{n}", received_at=now, payload={},
            ))
            tasks.append(ReplyTask(
                account_id=seed.account_id, project_id=seed.project_id,
                conversation_id=dialog_id, trigger_message_id=trigger_id,
                status="needs_reply", priority=100, reason="fixture",
            ))
        await session.flush()
        session.add_all(tasks)
    return seed, expected


@pytest.mark.anyio
async def test_fixed_statement_count_and_two_plus_two_history():
    url = Settings(_env_file=None).database_url
    if not url or make_url(url).host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("requires a local disposable PostgreSQL service")
    async with _postgres_sessions() as sessions:
        seed, expected = await _fixture(sessions)
        scope = AccessScope(
            workspace_id="mark-personal", account_ids=frozenset({seed.account_id}),
            project_ids=frozenset({seed.project_id}),
        )
        engine = sessions.kw["bind"].sync_engine
        calls = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            calls.append((id(conn), statement))

        event.listen(engine, "before_cursor_execute", observe)
        try:
            budgets = []
            async with sessions() as session, session.begin():
                transaction = session.get_transaction()

                async def history(limit, cursor=None):
                    result = await get_reply_context(
                        session=session, scope=scope, task_id=seed.task_id, limit=limit,
                        cursor=cursor, principal_subject="fixture",
                    )
                    assert result is not None
                    return result

                for size in (1, 10, 100):
                    calls.clear()
                    inbox = await build_unanswered_list(session=session, scope=scope, limit=size)
                    assert inbox["count"] == inbox["answered_count"] == size
                    inbox_count = len(calls)
                    assert (await history(size))["count"] == size
                    assert len({key for key, _ in calls}) == 1
                    assert session.get_transaction() is transaction
                    assert any("FROM telegram_voice_archives " in stmt for _, stmt in calls)
                    assert all("telegram_voice_archives.data" not in stmt for _, stmt in calls)
                    budgets.append((inbox_count, len(calls) - inbox_count))
                assert budgets[0][0] == 2 and len(set(budgets)) == 1

                first = await history(2)
                second = await history(2, first["next_cursor"])
                assert first == await history(2)
                assert second == await history(2, first["next_cursor"])
                assert [m["id"] for m in second["messages"] + first["messages"]] == expected
                assert not second["context_ready"] and second["context_snapshot"] is None
        finally:
            event.remove(engine, "before_cursor_execute", observe)
