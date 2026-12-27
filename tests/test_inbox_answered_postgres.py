"""F3. Compare inline and batched answered pages on disposable PostgreSQL only."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from app.core.config import Settings
from app.core.mcp_security import AccessScope
from app.infrastructure.mcp_inbox import SqlInboxReader
from app.models.domain import (
    Conversation,
    Message,
    Person,
    PersonIdentity,
    ReplyTask,
    TelegramUpdate,
)
from sqlalchemy import event
from sqlalchemy.engine import make_url

from test_inbox_query_budget_postgres import _fixture
from test_reply_sends_postgres import _postgres_sessions, _seed_reply


@pytest.fixture
def anyio_backend():
    url = Settings(_env_file=None).database_url
    if not url or make_url(url).host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("requires a local disposable PostgreSQL service")
    return "asyncio"


def _scope(*seeds):
    return AccessScope(
        workspace_id="mark-personal",
        account_ids=frozenset(s.account_id for s in seeds),
        project_ids=frozenset(s.project_id for s in seeds),
    )


async def _seed_boundaries(sessions):
    left = await _seed_reply(sessions, draft_count=0)
    right = await _seed_reply(sessions, draft_count=0)
    now = datetime.now(UTC) + timedelta(days=1)
    other_dialog = uuid4()
    chat = left.recipient_chat_id
    assert chat == right.recipient_chat_id

    def message(n, seed=left, **changes):
        values = dict(
            id=UUID(int=n), account_id=seed.account_id, project_id=seed.project_id,
            bot_id=seed.bot_id, direction="outbound", source="telegram",
            event_type="business_message", sender_id="999", chat_id=chat, text="synthetic",
            sent_at=now if n % 2 else None, created_at=now, telegram_update_id=n, payload={},
        )
        return Message(**(values | changes))

    async with sessions.begin() as writer:
        person = Person(id=uuid4(), display_name="fixture")
        writer.add(person)
        writer.add(Conversation(
            id=other_dialog, account_id=left.account_id, project_id=left.project_id,
            bot_id=left.bot_id, business_connection_id="other", chat_id=chat,
            last_message_at=now,
        ))
        writer.add_all(message(n) for n in range(1, 12))
        writer.add_all([
            message(12, source="gate-approved-draft"),
            message(13, chat_id="no-task"),
            message(14, project_id=right.project_id),
            message(15, right),
            message(16, text="/inbox"),
            message(17, text=" "),
            message(18, chat_id="999"),
            message(19, source="unsupported"),
            message(20, text=None),
            TelegramUpdate(bot_id=left.bot_id, update_id=12, payload={}),
            TelegramUpdate(bot_id=right.bot_id, update_id=12, payload={}),
        ])
        tasks = []
        # Rank across connections by created_at and then by id, never by status.
        for n, dialog, account, project, offset in (
            (101, left.conversation_id, left.account_id, left.project_id, 0),
            (102, other_dialog, left.account_id, left.project_id, 0),
            (103, other_dialog, left.account_id, left.project_id, -1),
            # Malformed links must not import a task through either side of the join.
            (104, right.conversation_id, left.account_id, left.project_id, 1),
            (105, left.conversation_id, right.account_id, left.project_id, 1),
            (106, left.conversation_id, left.account_id, right.project_id, 1),
        ):
            trigger = message(n, direction="inbound")
            writer.add(trigger)
            tasks.append(ReplyTask(
                id=UUID(int=n), account_id=account, project_id=project, conversation_id=dialog,
                trigger_message_id=trigger.id, reason="fixture", status="dismissed",
                created_at=now + timedelta(seconds=offset),
            ))
        await writer.flush()
        writer.add_all(tasks)
        writer.add(PersonIdentity(
            person_id=person.id, account_id=left.account_id, platform="telegram",
            platform_user_id=chat, is_verified=True,
            metadata_={"telegram_contact_name": "fixture"},
        ))
    return left, right


@pytest.mark.anyio
async def test_answered_page_preserves_keys_order_and_each_callers_scope():
    async with _postgres_sessions() as sessions:
        left, right = await _seed_boundaries(sessions)
        async with sessions() as session, session.begin():
            both = SqlInboxReader(session, _scope(left, right))
            rows = await both.answered(100)
            assert [r[0].id.int for r in rows] == list(range(15, 0, -1))
            assert [r[3] for r in rows] == [right.task_id, None, None] + [UUID(int=102)] * 12
            assert rows[3][1].bot_id == left.bot_id
            assert rows[3][2].id == left.account_id
            assert rows[0][4] is None and rows[3][4] == "fixture"
            for limit in (1, 10, 11, 12):
                assert await both.answered(limit) == rows[:limit]
            assert await SqlInboxReader(session, _scope()).answered(100) == []
            assert await SqlInboxReader(session, _scope(right)).answered(100) == rows[:1]
            assert await SqlInboxReader(session, _scope(left)).answered(100) == rows[2:]
            assert await both.answered(100) == rows


@pytest.mark.anyio
async def test_many_answers_resolve_each_page_key_once_in_one_statement():
    async with _postgres_sessions() as sessions:
        seed, _ = await _fixture(sessions)
        async with sessions() as session, session.begin():
            conn = await session.connection()
            calls = []

            def record(which, cursor, statement, params, context, many):
                assert not many
                calls.append((statement, params))

            event.listen(conn.sync_connection, "before_cursor_execute", record)
            try:
                rows = await SqlInboxReader(session, _scope(seed)).answered(100)
            finally:
                event.remove(conn.sync_connection, "before_cursor_execute", record)
            assert len(rows) == 100 and {r[3] for r in rows} == {seed.task_id}
            assert len(calls) == 1
            query, params = calls[0]
            raw = (await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, params,
            )).scalar_one()
            plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
            nodes = [plan]
            for node in nodes:
                nodes.extend(node.get("Plans", []))
            windows = [node for node in nodes if node["Node Type"] == "WindowAgg"]
            assert [(node["Actual Loops"], node["Actual Rows"]) for node in windows] == [(1, 1)]
