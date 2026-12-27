"""H3. Run only on a disposable loopback PG cluster. No external traffic."""

import asyncio
import json
import os
import random
import resource
import tracemalloc
from contextlib import AsyncExitStack
from time import perf_counter

import httpx
from app.infrastructure.database import database_runtime_lifespan
from app.services.telegram import TelegramClient, build_telegram_http_client
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import TimeoutError as PoolTimeout


def ms(start):
    return round(1000 * (perf_counter() - start), 3)


async def measure(url):
    calls = 0
    open_streams = set()

    async def hang(reader, writer):
        nonlocal calls
        open_streams.add(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            calls += 1
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            open_streams.discard(writer)

    async with AsyncExitStack() as stack:
        server = await stack.enter_async_context(await asyncio.start_server(hang, "127.0.0.1", 0))
        port = server.sockets[0].getsockname()[1]
        client = await stack.enter_async_context(build_telegram_http_client())
        bot = TelegramClient("fixture", f"http://127.0.0.1:{port}", http_client=client)
        db = await stack.enter_async_context(database_runtime_lifespan(url))
        pool = db.engine.pool
        if pool.size() != 5:
            raise RuntimeError("unexpected pool")
        holders = [await stack.enter_async_context(db.engine.connect()) for _ in range(14)]
        default_timeout = client.timeout

        async def stalled(default=False):
            before = calls
            client.timeout = default_timeout if default else httpx.Timeout(2, read=0.08)
            start = perf_counter()
            try:
                await bot.send_plain_message(chat_id="1", text="fixture")
            except httpx.ReadTimeout:
                wall = ms(start)
            else:
                raise RuntimeError("expected HTTP timeout")
            async with asyncio.timeout(2):
                while open_streams:
                    await asyncio.sleep(0.001)
            if calls - before != 1:
                raise RuntimeError("unexpected attempt count")
            return dict(wall=wall, rpc=1, timeout=1, rows=0, sql=0, pool=0)

        async def saturated(default=False):
            async def release():
                await asyncio.sleep(0.05)
                await blocker.close()

            async with db.engine.connect() as blocker:
                if pool.checkedout() != len(holders) + 1:
                    raise RuntimeError("unexpected occupancy")
                start = perf_counter()
                task = None if default else asyncio.create_task(release())
                try:
                    async with db.engine.connect() as conn:
                        wait = ms(start)
                        sql = perf_counter()
                        if (await conn.execute(text("SELECT 1"))).scalar_one() != 1:
                            raise RuntimeError("unexpected query result")
                        duration = ms(sql)
                    if default:
                        raise RuntimeError("expected pool timeout")
                    return dict(wall=ms(start), pool=wait, sql=duration, rows=1, rpc=0, timeout=0)
                except PoolTimeout:
                    if not default:
                        raise
                    elapsed = ms(start)
                    return dict(wall=elapsed, pool=elapsed, sql=0, rows=0, rpc=0, timeout=1)
                finally:
                    if task:
                        await task

        profiles = {"pool": saturated, "http": stalled}
        order = list(profiles)
        rng = random.Random(1008)
        for i in range(-4, 90):
            rng.shuffle(order)
            for name in order:
                row = await profiles[name]()
                print(json.dumps(dict(profile=name, iteration=i, **row)), flush=True)
        for name, run in profiles.items():
            tracemalloc.start()
            await run()
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            row = await run(default=True)
            print(json.dumps(dict(profile=name, peak=peak, default=True, **row)), flush=True)
        for holder in holders:
            await holder.close()
        async with db.engine.connect() as recovered:
            if (await recovered.execute(text("SELECT 1"))).scalar_one() != 1:
                raise RuntimeError("pool not recovered")
        if pool.checkedout() or open_streams or calls != 96:
            raise RuntimeError("resource mismatch")


if __name__ == "__main__":
    dsn = os.environ["DATABASE_URL"]
    parsed = make_url(dsn)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host != "127.0.0.1"
        or not parsed.port
        or parsed.query
        or os.getenv("GATE_ENV") != "ci"
        or os.getenv("GATE_H3_DISPOSABLE") != "yes"
    ):
        raise SystemExit("requires an isolated loopback PostgreSQL lab")
    resource.setrlimit(resource.RLIMIT_AS, (2**31, 2**31))
    asyncio.run(measure(dsn))
