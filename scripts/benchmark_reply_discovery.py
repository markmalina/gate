"""C3. Local synthetic PostgreSQL only. No Gate credentials, live tables or dispatch."""

import asyncio
import json
import statistics
import time
import tracemalloc
from datetime import UTC, datetime
from uuid import UUID

from app.infrastructure.reply_sequence_discovery import _ACTIVE
from app.worker.reply_sequences import _discover_due_items
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
EXPECTED = [UUID(int=i * 2) for i in range(1, 21)] + [UUID(int=i * 2 + 1) for i in range(21, 31)]
DDL = """
CREATE TEMP TABLE reply_drafts (
 id uuid PRIMARY KEY, account_id uuid, project_id uuid, conversation_id uuid,
 reply_task_id uuid, prompt_context jsonb, created_at timestamptz DEFAULT now()
);
CREATE TEMP TABLE send_attempts (
 id uuid PRIMARY KEY, reply_draft_id uuid UNIQUE, status varchar(32), finished_at timestamptz
);
INSERT INTO pg_temp.reply_drafts
SELECT lpad(to_hex(i*2+p),32,'0')::uuid, md5('account')::uuid, md5('project')::uuid,
 md5(i::text)::uuid, md5('task'||i)::uuid,
 jsonb_build_object('reply_sequence', jsonb_build_object(
 'workspace_id','test','principal_subject','lab','id',i::text,'position',p,'size',2,
 'expected_account','RU','expected_recipient_chat_id',i::text,'interval_seconds',60,
 'state',CASE WHEN i>100 OR (p=0 AND (i BETWEEN 21 AND 30 OR i BETWEEN 71 AND 80))
 THEN 'sent' WHEN i BETWEEN 31 AND 40 AND p=0 THEN 'stopped' ELSE 'scheduled' END,
 'scheduled_at',CASE WHEN i BETWEEN 81 AND 90 THEN '2027-01-01T10:00:00Z'
 ELSE '2026-12-30T11:58:00Z' END,
 'dispatch_mode',CASE WHEN i BETWEEN 91 AND 100 THEN 'work' ELSE 'scheduled' END)), now()
FROM generate_series(1,100100) i CROSS JOIN generate_series(0,1) p;
INSERT INTO pg_temp.send_attempts
SELECT id,id,CASE WHEN i BETWEEN 41 AND 50 THEN 'unknown'
 WHEN i BETWEEN 51 AND 60 THEN 'sending' WHEN i BETWEEN 61 AND 70 THEN 'failed'
 ELSE 'sent' END,CASE WHEN i BETWEEN 41 AND 60 THEN NULL
 WHEN i BETWEEN 71 AND 80 THEN '2026-12-30T11:59:01Z'::timestamptz
 ELSE '2026-12-30T11:59:00Z'::timestamptz END
FROM (SELECT lpad(to_hex(i*2+p),32,'0')::uuid id, i FROM generate_series(1,100100) i
 CROSS JOIN generate_series(0,1) p WHERE i>100 OR (p=0 AND
 (i BETWEEN 21 AND 30 OR i BETWEEN 41 AND 80))) s;
CREATE INDEX task_created ON pg_temp.reply_drafts(reply_task_id,created_at);
CREATE INDEX draft_conversation ON pg_temp.reply_drafts(conversation_id);
ANALYZE pg_temp.reply_drafts;
ANALYZE pg_temp.send_attempts;
"""
INDEX = "CREATE INDEX lab_scheduled ON pg_temp.reply_drafts (reply_task_id) WHERE " + _ACTIVE


async def run():
    engine = create_async_engine(
        "postgresql+asyncpg://127.0.0.1:5482/postgres", pool_size=1, max_overflow=0
    )
    captured = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture(conn, cursor, statement, params, context, many):
        if statement.startswith("WITH active_journals"):
            captured[:] = [(statement, params)]

    async with engine.connect() as conn:
        # Keep all benchmark objects in one backend. Fail closed if reconnecting.
        pid = await conn.scalar(text("select pg_backend_pid()"))
        await conn.exec_driver_sql("SET search_path = pg_temp")

        for stmt in DDL.split(";"):
            if stmt.strip():
                await conn.exec_driver_sql(stmt)
        await conn.commit()
        sessions = async_sessionmaker(conn)

        async def sample():
            if await conn.scalar(text("select pg_backend_pid()")) != pid:
                raise RuntimeError("Lost the isolated connection")
            await conn.rollback()
            t = time.perf_counter()
            found = await _discover_due_items(sessions, now=NOW)
            elapsed = (time.perf_counter() - t) * 1000
            if [r.draft_id for r in found] != EXPECTED:
                raise ValueError(f"Unexpected result: {len(found)} rows")
            return elapsed

        for name in ("before", "indexed", "rollback"):
            if name == "indexed":
                await conn.exec_driver_sql(INDEX)
                print(
                    "Index bytes",
                    await conn.scalar(text("SELECT pg_relation_size('pg_temp.lab_scheduled')")),
                )
            if name == "rollback":
                await conn.exec_driver_sql("DROP INDEX pg_temp.lab_scheduled")
            await conn.commit()
            print(name, "first", await sample())
            for _ in range(3):
                await sample()
            statement, params = captured[0]
            plan = await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, params
            )
            print(name, json.dumps(plan.scalar_one(), indent=2))
            await conn.rollback()
            if name == "rollback":
                break
            for _ in range(3):
                times = sorted([await sample() for _ in range(30)])
                print(name, "p50 p95", statistics.median(times), times[28])
            tracemalloc.start()
            await sample()
            print(name, "peak KiB", tracemalloc.get_traced_memory()[1] / 1024)
            tracemalloc.stop()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
