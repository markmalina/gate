"""H3 duplicate burst. Only an ephemeral PostgreSQL 18 cluster on loopback."""

import asyncio
import hashlib
import importlib.util
import json
import math
import os
import platform
import random
import resource
import sys
import time
import tracemalloc
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import sqlalchemy
from app.application.telegram_processing import AcceptTelegramReceiptCommand
from app.core.telegram_connectors import TelegramConnectorKey
from app.infrastructure import telegram_processing as candidate
from app.models.domain import TelegramOutboxEvent as EventRow
from app.models.domain import TelegramReceipt as Receipt
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from test_reply_sends_postgres import Base, _seed_reply

BASELINE = "0f933c83a02feced459c6e4f710302e1710a1e4881a4fda3d52a2367603e6fac"
SAMPLE = ContextVar("sample", default=None)
clock = time.perf_counter_ns


def emit(**data):
    print(json.dumps(data, sort_keys=True), flush=True)


def check(ok):
    if not ok:
        raise RuntimeError("H3 invariant failed")


def isolated_cluster():
    env = os.environ
    lab = Path(env["GATE_LAB_WORK"])
    data = lab / "data"
    url = make_url(env["DATABASE_URL"])
    check(lab.name.startswith("cluster-18-") and data == Path(env["PGDATA"]))
    check((data / "PG_VERSION").read_text().strip() == "18")
    check(url.drivername == "postgresql+asyncpg" and not url.query and url.database == "gate")
    check(url.host == "127.0.0.1" and url.port == int(env["PGPORT"]))
    check(int((data / "postmaster.pid").read_text().splitlines()[3]) == url.port)

    def guard(action, args):
        if action == "socket.connect" and args[1] != (url.host, url.port):
            raise RuntimeError("off-cluster connection denied")
        if action in ("socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system"):
            raise RuntimeError("external operation denied")

    sys.addaudithook(guard)
    return url, data


def baseline(path):
    check(hashlib.sha256(path.read_bytes()).hexdigest() == BASELINE)
    spec = importlib.util.spec_from_file_location("reference_receipts", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def distribution(values):
    series = sorted(values)
    return {
        label: round(series[math.ceil(q * len(series)) - 1] / 1e6, 4)
        for label, q in (("p50", 0.50), ("p95", 0.95), ("p99", 0.99), ("max", 1.0))
    }


class TimedPool(AsyncAdaptedQueuePool):
    def connect(self):
        sample = SAMPLE.get()
        start = clock()
        conn = super().connect()
        if sample is not None:
            sample["pool"].append(clock() - start)
        return conn


def instrument(engine):
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def begin(conn, cursor, statement, params, context, many):
        if SAMPLE.get() is not None:
            check(
                statement.startswith(
                    (
                        "SELECT ",
                        "INSERT INTO telegram_receipts ",
                        "INSERT INTO telegram_outbox_events ",
                    )
                )
            )
            context.started = clock()

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def end(conn, cursor, statement, params, context, many):
        sample = SAMPLE.get()
        if sample is not None:
            sample["sql"].append(clock() - context.started)
            check(cursor.rowcount >= 0)
            sample["read" if statement.startswith("SELECT ") else "written"] += cursor.rowcount


async def burst(sessions, store, commands, indices, pairs, duplicate):
    jobs = iter(indices)
    sample = dict(sql=[], pool=[], read=0, written=0)
    queue, calls = [], []
    start = clock()

    async def worker():
        for i in jobs:
            issued = clock()
            queue.append(issued - start)
            async with sessions() as session:
                ack = await store(session).create_if_absent(commands[i])
            calls.append(clock() - issued)
            check(ack.duplicate is duplicate)
            pair = (ack.receipt_id, ack.outbox_event_id)
            if duplicate:
                check(pairs[i] == pair)
            else:
                check(i not in pairs)
                pairs[i] = pair

    token = SAMPLE.set(sample)
    try:
        async with asyncio.timeout(120), asyncio.TaskGroup() as group:
            for _ in range(4):
                group.create_task(worker())
    except BaseException as error:
        emit(
            failure=type(error).__name__,
            elapsed_ms=round((clock() - start) / 1e6, 4),
            in_flight=len(queue) - len(calls),
            pending=len(indices) - len(queue),
            load=os.getloadavg(),
            completed=len(calls),
            unfinished=len(indices) - len(calls),
            duplicate=duplicate,
        )
        raise
    finally:
        SAMPLE.reset(token)
    elapsed = clock() - start
    pool, sql = sample.pop("pool"), sample.pop("sql")
    check(len(calls) == len(pool) == len(indices))
    check(sample["written"] == (0 if duplicate else 20))
    return dict(
        sample,
        wall_ms=round(elapsed / 1e6, 4),
        completed=len(calls),
        sql_calls=len(sql),
        queue_ms=distribution(queue),
        call_ms=distribution(calls),
        sql_ms=distribution(sql),
        sql_total_ms=round(sum(sql) / 1e6, 4),
        pool_ms=distribution(pool),
        pool_total_ms=round(sum(pool) / 1e6, 4),
    )


async def validate(sessions, commands, pairs):
    async with sessions() as reader:
        for table in (Receipt, EventRow):
            check(await reader.scalar(select(func.count()).select_from(table)) == 10)
        rows = (
            await reader.execute(
                select(Receipt, EventRow).join(EventRow, EventRow.receipt_id == Receipt.id)
            )
        ).all()
        check(len(rows) == len(set(pairs.values())) == 10)
        for receipt, outbox in rows:
            i = receipt.update_id - 1008
            check(0 <= i < 10 and pairs[i] == (str(receipt.id), str(outbox.id)))
            check(commands[i].payload == receipt.payload and commands[i].bot_key == receipt.bot_key)
            check(receipt.status == "received" and outbox.status == "pending")
            check(receipt.attempt_count == outbox.attempt_count == 0)
            check(outbox.event_type == "telegram_update_received")
        return sorted((str(r.id), str(e.id), r.received_at, e.available_at) for r, e in rows)


async def state(sessions):
    # Synthetic data never leaves PostgreSQL. Verify the rest of the fixture is unchanged.
    async with sessions() as reader:
        result = {}
        for table in Base.metadata.tables.values():
            if table not in (Receipt.__table__, EventRow.__table__):
                name = table.name
                check(name.isidentifier() and not table.schema)
                result[name] = await reader.scalar(
                    text(
                        "SELECT md5(string_agg(to_jsonb(t)::text,chr(10) "
                        "ORDER BY to_jsonb(t)::text)) "
                        f'FROM "{name}" t'
                    )
                )
        return result


async def run(engine, stores, version, start):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    seed = await _seed_reply(sessions)
    commands = [
        AcceptTelegramReceiptCommand(
            bot_key=TelegramConnectorKey.BUSINESS.value,
            update_id=i + 1008,
            received_at=datetime(2026, 12, 27, tzinfo=UTC),
            payload={
                "update_id": i + 1008,
                "business_message": {
                    "business_connection_id": seed.business_connection_id,
                    "chat": {"id": 12345},
                    "from": {"id": 12345},
                    "message_id": i + 1,
                    "text": "synthetic",
                },
            },
        )
        for i in range(10)
    ]
    indices = list(range(10)) * 100
    random.Random(1008).shuffle(indices)
    original = await state(sessions)
    emit(
        script=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        reference=BASELINE,
        candidate=hashlib.sha256(Path(candidate.__file__).read_bytes()).hexdigest(),
        postgres=version,
        python=platform.python_version(),
        sqlalchemy=sqlalchemy.__version__,
        asyncpg=asyncpg.__version__,
        cpu=list(os.sched_getaffinity(0)),
        address_limit=resource.getrlimit(resource.RLIMIT_AS),
        other_tables=len(original),
        resume_at=start,
        seed=1008,
        pool=5,
        workers=4,
        load=os.getloadavg(),
    )
    instrument(engine)
    for block in range((start - 1) // 30 + 1, 4):
        for index in range(-3, 32 if block == 3 else 31):
            if index > 0 and 30 * (block - 1) + index < start:
                continue
            mode = (
                "cold"
                if index == -3
                else "warmup"
                if index <= 0
                else ("memory" if index == 31 else "measure")
            )
            for name in list(stores) if (block + index) % 2 == 0 else list(reversed(stores)):
                async with sessions.begin() as writer:
                    await writer.execute(delete(EventRow))
                    await writer.execute(delete(Receipt))
                if mode == "cold":
                    await engine.dispose()
                store = stores[name].SqlTelegramReceiptStore
                pairs = {}
                initial = await burst(sessions, store, commands, range(10), pairs, False)
                before = await validate(sessions, commands, pairs)
                if mode == "memory":
                    tracemalloc.start()
                repeat = await burst(sessions, store, commands, indices, pairs, True)
                peak = None
                if mode == "memory":
                    peak = tracemalloc.get_traced_memory()[1]
                    tracemalloc.stop()
                check(before == await validate(sessions, commands, pairs))
                check(engine.pool.checkedout() == 0)
                emit(
                    variant=name,
                    block=block,
                    mode=mode,
                    index=index,
                    initial=initial,
                    repeat=repeat,
                    pairs=10,
                    duplicates=1000,
                    failures=0,
                    unfinished=0,
                    skipped=0,
                    timeouts=0,
                    rpc=0,
                    cost=0,
                    python_peak=peak,
                    rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    load=os.getloadavg()[0],
                )
        check(await state(sessions) == original)
        emit(block_verified=block)


async def main():
    start = int(sys.argv[2]) if len(sys.argv) == 3 else 1
    check(2 <= len(sys.argv) <= 3 and 1 <= start <= 90)
    url, data = isolated_cluster()
    stores = {"before": baseline(Path(sys.argv[1])), "after": candidate}
    schema = f"h3_{uuid4().hex}"
    engine = create_async_engine(
        url,
        poolclass=TimedPool,
        pool_size=5,
        max_overflow=0,
        pool_timeout=5,
        hide_parameters=True,
        connect_args={
            "ssl": False,
            "server_settings": {
                "search_path": schema,
                "jit": "off",
                "max_parallel_workers_per_gather": "0",
                "statement_timeout": "15000",
                "lock_timeout": "3000",
            },
        },
    )
    try:
        async with engine.begin() as conn:
            version, directory, database = (
                await conn.execute(
                    text(
                        "SELECT current_setting('server_version'),"
                        "current_setting('data_directory'),"
                        "current_database()"
                    )
                )
            ).one()
            check(version.startswith("18.") and Path(directory) == data and database == "gate")
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            check(await conn.scalar(text("SELECT current_schema()")) == schema)
            await conn.run_sync(Base.metadata.create_all)
        await run(engine, stores, version, start)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
