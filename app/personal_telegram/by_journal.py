"""A separate BY operations database. Never creates or accesses RU credentials."""

import os
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Column, MetaData, Table, Uuid, event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from app.personal_telegram.command_store import CommandPayloadCipher, RuntimeOperationRow


@dataclass(frozen=True)
class ByScope:
    binding_id: UUID
    owner_subject: str


@dataclass(frozen=True)
class ByStore:
    scope: ByScope
    sessions: async_sessionmaker[AsyncSession]
    _cipher: CommandPayloadCipher


@asynccontextmanager
async def by_store(path: Path, scope: ByScope, key: bytes) -> AsyncIterator[ByStore]:
    # The BY vault is single-writer. BEGIN IMMEDIATE serializes admission even
    # across processes. Never retain a DB transaction during a Telegram RPC.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise OSError("private journal required")
    finally:
        os.close(fd)
    engine = create_async_engine("sqlite+aiosqlite:///" + str(path), hide_parameters=True)

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection: Any, record: Any) -> None:
        connection.isolation_level = None
        connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine.sync_engine, "begin")
    def begin(connection: object) -> None:
        from sqlalchemy import Connection

        assert isinstance(connection, Connection)
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    try:
        # Only the operation schema is shared. The local FK has no session fields.
        metadata = MetaData()
        binding = Table("personal_command_bindings", metadata,
                        Column("id", Uuid, primary_key=True))
        source = RuntimeOperationRow.__table__
        assert isinstance(source, Table)
        operations = source.to_metadata(metadata)
        async with engine.begin() as connection:
            await connection.execute(CreateTable(binding, if_not_exists=True))
            await connection.execute(CreateTable(operations, if_not_exists=True))
            await connection.execute(binding.insert().prefix_with("OR IGNORE"),
                                     {"id": scope.binding_id})
        yield ByStore(scope, async_sessionmaker(engine, expire_on_commit=False),
                      CommandPayloadCipher(key))
    finally:
        await engine.dispose()
