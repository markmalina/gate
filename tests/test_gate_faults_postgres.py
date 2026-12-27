"""A3. Synthetic RU journal faults in a fresh loopback PostgreSQL database.

The crash supervisor is a separate, single-threaded interpreter. It forks only
between event loops, with all DB handles closed. No grants or sessions are
shared with a live installation. BY is a denial case for this RU-only store.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import random
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from app.core.mcp_security import AccessScope, Principal
from app.models.domain import TELEGRAM_MARK_BY_ACCOUNT_ID as BY
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID as RU
from app.personal_telegram.command_scope import (
    CommandDelegation,
    CommandRuntimeError,
    PeerIdentity,
    RuCommandScope,
    personal_client_namespace,
)
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    RuntimeBindingRow,
    SqlCommandStore,
)
from app.personal_telegram.grant_registry import SqlGrantRegistry
from cryptography.fernet import Fernet
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
CUTS = ("claim", "reserved", "before_rpc", "accepted", "before_commit", "committed")
# Repeated cuts with varied workspaces, recipient and virtual time.
SEEDS = random.Random(1008).sample(range(20), 20)
EPOCH = datetime(2026, 12, 27, tzinfo=UTC)
TTL = timedelta(seconds=30)


def local_url(value):
    try:
        url = make_url(value)
        if (
            url.drivername == "postgresql+asyncpg"
            and url.host in ("localhost", "127.0.0.1")
            and url.database == "gate"
            and url.port
            and 0 < url.port <= 65535
            and not url.query
            and url.username
            and url.password
        ):
            return url.set(host="127.0.0.1")
    except Exception:
        pass
    raise ValueError("A3 requires a local disposable PostgreSQL test service")


@pytest.mark.parametrize(
    "suffix",
    [
        "db.example:5432/gate",
        "localhost:5432/prod",
        "127.0.0.1:5432/gate?host=db.example",
        "",
    ],
)
def test_fault_lab_refuses_external_database(suffix):
    with pytest.raises(ValueError, match="A3 requires"):
        local_url("postgresql+asyncpg://test:test@" + suffix)


def test_postgres_crash_boundaries():
    url = local_url(os.getenv("DATABASE_URL", ""))
    marker = uuid4().hex
    # Keep application settings, proxy variables and provider tokens out of the lab.
    result = subprocess.run(
        [sys.executable, "-B", __file__],
        cwd=ROOT,
        capture_output=True,
        timeout=360,
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "DATABASE_URL": url.render_as_string(hide_password=False),
            "FAULT_MARKER": marker,
            "GATE_ENV": "ci",
            "TELEGRAM_BOT_USERNAME": "gate_m_bot",
        },
    )
    if marker.encode() in result.stdout + result.stderr:
        pytest.fail("fault marker in lab output", pytrace=False)
    if result.returncode:
        # Never echo application exceptions, connection strings or payloads.
        stages = [s for s in result.stdout.splitlines() if s.startswith(b"A3 seed ")]
        pytest.fail(f"A3 lab failure after {len(stages)} starts", pytrace=False)
    assert result.stdout.splitlines()[-1] == b"A3 20/20"


def guard_port(port):
    def audit(action, args):
        if action in ("socket.connect", "socket.sendto") and args[1] != ("127.0.0.1", port):
            raise RuntimeError("A3 network denied")
        if action == "socket.getaddrinfo" and args[0] != "127.0.0.1":
            raise RuntimeError("A3 DNS denied")

    sys.addaudithook(audit)


async def connect(url):
    return await asyncpg.connect(
        host=url.host,
        port=url.port,
        user=url.username,
        password=url.password,
        database=url.database,
        ssl=False,
        timeout=10,
        command_timeout=15,
    )


async def create_db(url, tag):
    db = await connect(url)
    try:
        await db.execute(f'CREATE DATABASE "{tag}" TEMPLATE template0')
        return await db.fetchval("SELECT oid FROM pg_database WHERE datname=$1", tag)
    finally:
        await db.close()


async def remove_db(url, tag, oid):
    db = await connect(url)
    try:
        # No FORCE and no cleanup of a pre-existing or replaced database.
        current = await db.fetchval("SELECT oid FROM pg_database WHERE datname=$1", tag)
        if not oid or current != oid:
            raise RuntimeError("database identity changed")
        await db.execute(f'DROP DATABASE "{tag}"')
    finally:
        await db.close()


@contextmanager
def sandbox(url):
    tag = "gate_a3_" + uuid4().hex
    oid = asyncio.run(create_db(url, tag))
    try:
        yield url.set(database=tag)
    finally:
        asyncio.run(remove_db(url, tag, oid))


def migrate(url, target):
    env = dict(os.environ, DATABASE_URL=url.render_as_string(hide_password=False))
    env.pop("FAULT_MARKER")
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from test_gate_faults_postgres import guard_port; "
            f"guard_port({url.port}); from alembic.config import main; main()",
            "upgrade",
            target,
        ],
        env=dict(env, PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests")))),
        check=True,
        timeout=60,
        capture_output=True,
    )


def principal(scope, account=RU):
    return Principal(
        "synthetic",
        "oauth2",
        frozenset({"gate:personal:send_text", "gate:personal:jobs:read"}),
        AccessScope(scope.workspace, frozenset({account}), frozenset()),
        "https://test.invalid/",
        "synthetic-client",
    )


def peer(seed):
    return PeerIdentity("user", 42 + seed % 2)


def request(seed, grant):
    return dict(
        principal=principal(grant.scope),
        delegation=grant,
        capability="send_text",
        peer=peer(seed),
        request_key=f"request-{seed}",
        payload={"text": os.environ["FAULT_MARKER"]},
    )


def store_for(engine, grant, key):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    registry = SqlGrantRegistry(sessions, scope=grant.scope, policy_key=key, key_version="test")
    return SqlCommandStore(
        sessions,
        scope=grant.scope,
        payload_cipher=CommandPayloadCipher(key),
        grants=registry,
    )


async def prepare(url, key):
    engine = create_async_engine(url)
    cases = {}
    try:
        for seed in SEEDS:
            pair = []
            for name in ("WS_A", "WS_B"):
                scope = RuCommandScope(f"{name}_{seed}", RU, uuid4(), "synthetic")
                grant = CommandDelegation(
                    uuid4(),
                    scope,
                    personal_client_namespace(principal(scope)),
                    frozenset({"send_text"}),
                    frozenset({"user:42", "user:43"}),
                    EPOCH + timedelta(hours=1),
                )
                store = store_for(engine, grant, key)
                async with store.sessions.begin() as session:
                    session.add(
                        RuntimeBindingRow(
                            id=scope.binding_id,
                            workspace=scope.workspace,
                            account_id=str(RU),
                            owner_subject=scope.owner_subject,
                            session_generation=1,
                            ciphertext=b"",
                            revision=0,
                            key_version="test",
                            custody_state="prepared",
                        )
                    )
                await store.grants.install_approved_grant(grant, approval_ref="test", now=EPOCH)
                req = request(seed, grant)
                with pytest.raises(CommandRuntimeError, match="ru_scope_denied"):
                    await store.prepare(**(req | {"principal": principal(scope, BY)}), now=EPOCH)
                op = await store.prepare(**req, now=EPOCH)
                pair.append((grant, op.operation_id))
            if random.Random(seed).getrandbits(1):
                pair.reverse()
            (grant, op_id), (other, other_id) = pair
            assert op_id != other_id
            store = store_for(engine, grant, key)
            with pytest.raises(CommandRuntimeError, match="ru_scope_denied"):
                await store.status(op_id, principal=principal(other.scope))
            cases[seed] = (grant, op_id, other_id)
        return cases
    finally:
        await engine.dispose()


@dataclass
class Clock:
    elapsed: int

    def utc(self):
        return EPOCH + timedelta(milliseconds=self.elapsed)

    def monotonic(self):
        return self.elapsed / 1000


async def actor(channel, url, key, seed, case, replay):
    grant, op_id, _ = case
    clock = Clock((seed + 1 + 60 * replay) * 1000)
    now = clock.utc()
    engine = create_async_engine(url)
    store = store_for(engine, grant, key)

    def barrier(name, *data):
        channel.send((name, *data))
        assert channel.recv() == "go"
        clock.elapsed += 1

    try:
        repeated = await store.prepare(**request(seed, grant), now=now)
        assert repeated.replay and repeated.operation_id == op_id
        await store.execute(op_id, principal=principal(grant.scope), now=now)
        token = await store.acquire_owner(now=now, ttl=TTL)
        await store.renew_owner(token, now=now, ttl=TTL, health="ready", verified=True)
        barrier("claim", token)
        claims = await asyncio.gather(
            *(store.claim(token, now=now, operation_id=op_id) for _ in range(2))
        )
        claimed = [c for c in claims if c is not None]
        if claimed:
            (command,) = claimed
            barrier("reserved")
            deadline = await store.require_dispatch(command, token, now=clock.utc())
            io_deadline = clock.monotonic() + (deadline - clock.utc()).total_seconds()
            barrier("before_rpc")
            assert clock.monotonic() < io_deadline
            # The supervisor owns the transport log outside the dying process.
            barrier("call", command.operation_id, command.peer_key, command.random_id)
            barrier("accepted")
            event.listen(
                engine.sync_engine,
                "commit",
                lambda _: barrier("before_commit"),
                once=True,
            )
            await store.finish(
                command, token, now=clock.utc(), state="succeeded", receipt_ref="test"
            )
            barrier("committed")
        elif repeated.state == "unknown":
            # The same recipient remains quarantined, even for a different request key.
            tail = request(seed, grant) | {"request_key": "tail"}
            pending = await store.prepare(**tail, now=clock.utc())
            queued = await store.execute(
                pending.operation_id,
                principal=principal(grant.scope),
                now=clock.utc(),
            )
            assert queued.state == "queued"
            assert await store.claim(token, now=clock.utc()) is None
        await store.release_disconnected_owner(token)
        barrier("done")
    finally:
        await engine.dispose()


def run_actor(*args):
    asyncio.run(actor(*args))


async def supervise(channel, url, seed, case, cut, log):
    grant, op_id, _ = case
    db = await connect(url)
    try:
        while True:
            if not channel.poll(20):
                raise TimeoutError("actor missed barrier")
            step, *data = channel.recv()
            if step == "claim":
                (token,) = data
            if step == "call":
                sent_id, recipient, random_id = data
                assert sent_id == op_id and recipient == peer(seed).key
                log.append((sent_id, recipient, random_id))
            if step == cut:
                return token
            if step == "claim":
                async with db.transaction():
                    await db.fetchval(
                        "SELECT id FROM personal_command_bindings WHERE id=$1 FOR UPDATE",
                        grant.scope.binding_id,
                    )
                    channel.send("go")
                    # Both claimants must be waiting on real locks before we release.
                    async with asyncio.timeout(10):
                        waiters = """
                            SELECT count(DISTINCT pid) FROM pg_locks
                            WHERE database = (SELECT oid FROM pg_database
                                              WHERE datname=current_database())
                              AND relation = 'personal_command_bindings'::regclass
                              AND cardinality(pg_blocking_pids(pid)) > 0
                        """
                        while await db.fetchval(waiters) != 2:
                            await asyncio.sleep(0.01)
                continue
            channel.send("go")
            if step == "done":
                assert cut is None
                return None
    finally:
        await db.close()


def attempt(url, key, seed, case, cut, log):
    ctx = multiprocessing.get_context("fork")
    channel, child = ctx.Pipe()
    worker = ctx.Process(target=run_actor, args=(child, url, key, seed, case, cut is None))
    worker.start()
    child.close()
    try:
        token = asyncio.run(supervise(channel, url, seed, case, cut, log))
        if cut is not None:
            worker.kill()
        worker.join(timeout=10)
        assert worker.exitcode == (-9 if cut else 0)
        return token
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        channel.close()


async def disconnect(url, key, grant, token):
    # Only after kill + join, never an inference from elapsed lease time.
    engine = create_async_engine(url)
    try:
        await store_for(engine, grant, key).release_disconnected_owner(token)
    finally:
        await engine.dispose()


async def verify(url, case, cut, log):
    _, op_id, other_id = case
    expected = "succeeded" if cut in ("claim", "committed") else "unknown"
    expected_calls = int(cut not in ("reserved", "before_rpc"))
    assert len(log) == expected_calls
    db = await connect(url)
    try:
        rows = await db.fetch(
            """
            SELECT o.state, a.state, a.random_id, o.receipt_ref
            FROM personal_command_operations o
            JOIN personal_command_attempts a ON a.operation_id=o.id WHERE o.id=$1
        """,
            op_id,
        )
        (row,) = rows
        assert tuple(row[:2]) == (expected, expected)
        remaining = await db.fetchval(
            "SELECT count(*) FROM personal_command_operations "
            "WHERE binding_id=$1 AND state='queued'",
            case[0].scope.binding_id,
        )
        assert remaining == int(expected == "unknown")
        assert row[3] == ("test" if expected == "succeeded" else None)
        if log:
            assert row[2] == str(log[0][2])
        assert (
            await db.fetchval(
                "SELECT state FROM personal_command_operations WHERE id=$1",
                other_id,
            )
            == "prepared"
        )
    finally:
        await db.close()


def main():
    url = local_url(os.environ["DATABASE_URL"])
    guard_port(url.port)
    key = Fernet.generate_key()
    with sandbox(url) as fresh:
        migrate(fresh, "head")
        asyncio.run(prepare(fresh, key))
    with sandbox(url) as isolated:
        migrate(isolated, "0130_audio_original")
        cases = asyncio.run(prepare(isolated, key))
        migrate(isolated, "head")
        for seed in SEEDS:
            print(f"A3 seed {seed}", flush=True)
            case, cut, log = cases[seed], CUTS[seed % len(CUTS)], []
            token = attempt(isolated, key, seed, case, cut, log)
            asyncio.run(disconnect(isolated, key, case[0], token))
            attempt(isolated, key, seed, case, None, log)
            asyncio.run(verify(isolated, case, cut, log))
            assert os.environ["FAULT_MARKER"] not in repr(log)
    print("A3 20/20")


if __name__ == "__main__":
    main()
