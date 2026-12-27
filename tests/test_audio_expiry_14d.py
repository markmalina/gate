"""Private retention boundaries. Never execute against a persistent table."""

import asyncio
import os

import pytest
from app.worker import audio_expiry as policy
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


def test_installation() -> None:
    env = dict(policy._TARGET)
    assert policy.enabled("mark-personal", env)
    assert not policy.enabled("another", env)
    assert not policy.enabled("mark-personal", {})
    assert not policy.enabled("mark-personal", env | {"GATE_AUDIO_EXPIRY_DISABLED": "1"})
    for key in env:
        assert not policy.enabled("mark-personal", env | {key: "other"})
    with pytest.raises(KeyError):
        policy._statement("messages")


def _test_database():
    from sqlalchemy.engine import make_url

    target = os.getenv("PERSONAL_COMMAND_TEST_DATABASE_URL")
    if not target:
        if os.getenv("GATE_ENV") == "ci":
            # The synthetic merge runs the same isolated service under DATABASE_URL.
            target = os.getenv("DATABASE_URL")
            if not target:
                pytest.fail("missing isolated PostgreSQL")
        else:
            pytest.skip("CI PostgreSQL required")
    url = make_url(target)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in ("localhost", "127.0.0.1")
        or url.query
        or url.database != "gate"
    ):
        pytest.fail("local PostgreSQL required for audio integrity checks")
    return url.set(host="127.0.0.1")


def test_postgres_expiry_boundaries() -> None:
    asyncio.run(_check(_test_database()))


async def _check(url) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as db:
            for name in policy._SCOPE:
                await db.execute(
                    text(f"""CREATE TEMPORARY TABLE {name} (
                    id int PRIMARY KEY, workspace_key text, account_id uuid,
                    received_at timestamptz, original_receipt jsonb, data bytea,
                    size_bytes int, sha256 text, transcript text, summary text
                ) ON COMMIT DROP""")
                )
                await db.execute(
                    text(f"""INSERT INTO pg_temp.{name}
                    SELECT n, CASE WHEN n=4 THEN 'other' ELSE 'mark-personal' END,
                    CASE WHEN n=4 THEN '11111111-1111-1111-1111-111111111111'::uuid
                    ELSE '0d8e025f-323d-5e86-a44c-a620f690ae4f'::uuid END,
                    transaction_timestamp() - interval '336 hours'
                    + CASE n WHEN 2 THEN interval '0' WHEN 3 THEN interval '1 microsecond'
                      ELSE interval '-1 microsecond' END,
                    CASE WHEN n=5 THEN '{{}}'::jsonb END, 'abc'::bytea, 3,
                    CASE WHEN n=6 THEN 'bad' ELSE encode(sha256('abc'::bytea),'hex') END,
                    NULL,'kept'
                    FROM generate_series(1,6) n""")
                )
                stmt = policy._statement(name).replace("public.", "pg_temp.")
                assert "public." not in stmt and "UPDATE pg_temp." in stmt
                assert await db.scalar(text(stmt), {"available": 2}) is None
                assert await db.scalar(text(stmt), {"available": 3}) == 3
                assert await db.scalar(text(stmt), {"available": 3}) is None
                row = (
                    await db.execute(
                        text(f"""SELECT id,original_receipt,summary
                    FROM pg_temp.{name} WHERE data IS NULL""")
                    )
                ).one()
                assert row.id == 1 and row.summary == "kept"
                assert row.original_receipt["disposition"] == "gate_expired_14d_v1"
                assert row.original_receipt["row"] == "1"
                assert row.original_receipt["size_bytes"] == 3
                assert row.original_receipt["reason"] == "Удалён как неактуальный для очистки базы"
            usage = policy._USAGE.replace("public.", "pg_temp.")
            assert await db.scalar(text(f"SELECT sum(size_bytes) FROM ({usage}) q")) == 9
    finally:
        await engine.dispose()


@pytest.mark.parametrize("damage", ["checksum", "size"])
@pytest.mark.parametrize("damaged", [1, 2, 5])
def test_corrupt_head_does_not_hide_valid_successor(damage, damaged, monkeypatch, caplog):
    """Run the real worker transaction only against session-local test tables."""
    url = _test_database()
    original_text = policy.text

    def temporary(sql):
        return original_text(sql.replace("public.", "pg_temp."))

    monkeypatch.setattr(policy, "text", temporary)
    asyncio.run(_check_successor(url, damage, damaged))
    observed = [r.message for r in caplog.records if "audio_expiry_14d integrity" in r.message]
    assert observed == [
        f"audio_expiry_14d integrity mismatch table={name}"
        for name in policy._SCOPE
        for _ in range(damaged)
    ]


async def _check_successor(url, damage, damaged):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    engine = create_async_engine(url)
    try:
        async with engine.begin() as db:
            sessions = async_sessionmaker(bind=db, join_transaction_mode="create_savepoint")
            await db.execute(text("CREATE TEMP TABLE accounts (id uuid) ON COMMIT DROP"))
            for table in policy._SCOPE:
                id_type = "varchar(36)" if table == "watch_voice_notes" else "uuid"
                await db.execute(
                    text(f"""
                    CREATE TEMP TABLE {table} (
                        id {id_type} PRIMARY KEY, workspace_key text, account_id uuid,
                        received_at timestamptz, original_receipt jsonb, data bytea,
                        size_bytes int, sha256 text, transcript text
                    ) ON COMMIT DROP
                """)
                )
            for table in policy._SCOPE:
                id_type = "varchar(36)" if table == "watch_voice_notes" else "uuid"
                await db.execute(
                    text(f"""
                    INSERT INTO pg_temp.{table}
                    SELECT lpad(n::text,32,'0')::uuid::{id_type}, 'mark-personal',
                      '0d8e025f-323d-5e86-a44c-a620f690ae4f'::uuid,
                      transaction_timestamp() - interval '337 hours',
                      NULL, 'abc'::bytea,
                      CASE WHEN n<=:damaged AND :damage='size' THEN 2 ELSE 3 END,
                      CASE WHEN n<=:damaged AND :damage='checksum' THEN repeat('0',64)
                           ELSE encode(sha256('abc'::bytea),'hex') END,
                      'unchanged'
                    FROM generate_series(1,:last) n
                """),
                    {"damage": damage, "damaged": damaged, "last": damaged + 2},
                )
                cursors = {}
                for _ in range(damaged // 2):
                    assert await policy.expire_one(sessions, cursors=cursors) is None
                    assert set(cursors) == {table}
                assert await policy.expire_one(sessions, cursors=cursors) == (table, 3)
                rows = (
                    await db.execute(
                        text(f"""
                    SELECT data, original_receipt IS NOT NULL, transcript
                    FROM pg_temp.{table} ORDER BY received_at, id
                """)
                    )
                ).all()
                preserved = (b"abc", False, "unchanged")
                assert [tuple(row) for row in rows] == [preserved] * damaged + [
                    (None, True, "unchanged"),
                    preserved,
                ]
                # Finish the pass and verify that the cursor is forgotten.
                assert await policy.expire_one(sessions, cursors=cursors) == (table, 3)
                assert await policy.expire_one(sessions, cursors=cursors) is None
                assert not cursors
                await db.execute(text(f"TRUNCATE pg_temp.{table}"))
    finally:
        await engine.dispose()


def test_database_scope(monkeypatch):
    monkeypatch.setenv("GATE_ENV", "ci")
    monkeypatch.delenv("PERSONAL_COMMAND_TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(pytest.fail.Exception, match="missing isolated"):
        _test_database()
    prefix = "postgresql+asyncpg://"
    for target in ("fixture.invalid/gate", "127.0.0.1/other", "localhost/gate?host=fixture"):
        monkeypatch.setenv("DATABASE_URL", prefix + target)
        with pytest.raises(pytest.fail.Exception, match="local PostgreSQL"):
            _test_database()
    monkeypatch.setenv("DATABASE_URL", prefix + "localhost/gate")
    assert _test_database().host == "127.0.0.1"
    monkeypatch.setenv("PERSONAL_COMMAND_TEST_DATABASE_URL", prefix + "fixture.invalid/gate")
    with pytest.raises(pytest.fail.Exception, match="local PostgreSQL"):
        _test_database()
