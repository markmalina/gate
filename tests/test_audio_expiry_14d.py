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


def test_postgres_expiry_boundaries() -> None:
    url = os.getenv("PERSONAL_COMMAND_TEST_DATABASE_URL", "")
    if not url.startswith("postgresql+asyncpg://"):
        pytest.skip("CI PostgreSQL required")
    asyncio.run(_check(url))


async def _check(url: str) -> None:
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
