"""Apply the additive notification tables on the existing RU database."""

from __future__ import annotations

import asyncio
import os
from typing import cast

from sqlalchemy import Table

from app.infrastructure.database import database_runtime_lifespan
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.ru_event_store import DeliveryRow, SubscriptionRow, UpdateStateRow
from app.personal_telegram.runtime_cli import S2_SCHEMA_LOCK, require_s2_database
from app.personal_telegram.s2_session_vault import require_s2_mount
from app.personal_telegram.s3_stage import S3_MIGRATION

EVENT_TABLES = [SubscriptionRow.__table__, DeliveryRow.__table__, UpdateStateRow.__table__]


async def main() -> None:
    require_s2_mount(os.environ)
    if os.environ.get("GATE_PERSONAL_PRODUCT_RU_EVENTS_SCHEMA_UPGRADE") != "true":
        raise CommandRuntimeError("ru_events_schema_upgrade_not_enabled")
    dsn = os.environ.get("GATE_PERSONAL_PRODUCT_DATABASE_URL", "")
    require_s2_database(dsn)
    async with database_runtime_lifespan(dsn) as database, database.engine.begin() as conn:
        lock = await conn.exec_driver_sql(f"SELECT pg_try_advisory_xact_lock({S2_SCHEMA_LOCK})")
        if lock.scalar_one() is not True:
            raise CommandRuntimeError("ru_events_schema_busy")
        heads = (await conn.exec_driver_sql("SELECT version_num FROM alembic_version")).scalars()
        if heads.all() != [S3_MIGRATION]:
            raise CommandRuntimeError("ru_events_schema_unexpected_head")
        for table in EVENT_TABLES:
            await conn.run_sync(cast(Table, table).create, checkfirst=True)
    print("RU event tables ready")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        raise SystemExit("RU event schema upgrade failed") from None
