"""Inspect or explicitly upgrade the private RU staging schema before OAuth setup."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from collections.abc import Mapping
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.infrastructure.database import database_runtime_lifespan
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.release_source import RU_RELEASE_BRANCH, product_release_revision
from app.personal_telegram.runtime_cli import (
    S2_MIGRATION,
    S2_SCHEMA_LOCK,
    require_s2_database,
    upgrade_private_schema,
)
from app.personal_telegram.s2_session_vault import PROJECT_ID, SERVICE_ID
from app.personal_telegram.s3_stage import S3_MIGRATION

SUPPORTED_BASES = frozenset(
    {S2_MIGRATION, "0126_personal_standalone_fence", "0127_s3_operation_permit"}
)


async def schema_head(connection: AsyncConnection) -> str:
    heads = (await connection.exec_driver_sql("SELECT version_num FROM alembic_version")).scalars()
    values = heads.all()
    if len(values) != 1 or values[0] not in (SUPPORTED_BASES | {S3_MIGRATION}):
        raise CommandRuntimeError("s3_schema_unexpected_head")
    return str(values[0])


async def upgrade_schema(connection: AsyncConnection, dsn: str, expected: str) -> str:
    lock = await connection.exec_driver_sql(f"SELECT pg_try_advisory_lock({S2_SCHEMA_LOCK})")
    if lock.scalar_one() is not True:
        raise CommandRuntimeError("s3_schema_busy")
    try:
        previous = await schema_head(connection)
        if previous == S3_MIGRATION:
            return "already_current"
        if previous != expected:
            raise CommandRuntimeError("s3_schema_unexpected_head")
        # The session-level lock survives rollback. Close our read transaction
        # before Alembic starts its own transaction on another connection.
        await connection.rollback()
        if not await upgrade_private_schema(dsn, S3_MIGRATION):
            raise CommandRuntimeError("s3_schema_upgrade_failed")
        if await schema_head(connection) != S3_MIGRATION:
            raise CommandRuntimeError("s3_schema_upgrade_unverified")
        return "schema_upgraded"
    finally:
        await connection.rollback()
        await connection.exec_driver_sql(f"SELECT pg_advisory_unlock({S2_SCHEMA_LOCK})")


async def run_schema(
    action: Literal["inspect", "upgrade"],
    environment: Mapping[str, str],
    *,
    expected_head: str | None = None,
) -> dict[str, str | int]:
    if (
        environment.get("GATE_ENV") != "staging"
        or environment.get("RAILWAY_PROJECT_NAME") != "gate-mtproto-s2"
        or environment.get("RAILWAY_ENVIRONMENT_NAME") != "staging"
    ):
        raise CommandRuntimeError("s3_schema_wrong_railway_service")
    service = environment.get("RAILWAY_SERVICE_NAME")
    if service == "gate-ru-s3":
        prefix = "GATE_PERSONAL_S3_STAGE_"
    elif (
        service == "gate-ru-enrollment"
        and environment.get("RAILWAY_PROJECT_ID") == PROJECT_ID
        and environment.get("RAILWAY_SERVICE_ID") == SERVICE_ID
    ):
        prefix = "GATE_PERSONAL_PRODUCT_"
    else:
        raise CommandRuntimeError("s3_schema_wrong_railway_service")
    release_source = None
    if service == "gate-ru-enrollment":
        if action == "upgrade" and environment.get("RAILWAY_GIT_BRANCH") == RU_RELEASE_BRANCH:
            raise CommandRuntimeError("s3_schema_upgrade_not_enabled")
        release_source = product_release_revision(environment)
    source = release_source or environment.get(prefix + "SOURCE_REVISION", "")
    if not re.fullmatch(r"[a-f0-9]{40}", source) or source != environment.get(
        "RAILWAY_GIT_COMMIT_SHA"
    ):
        raise CommandRuntimeError("s3_source_revision_mismatch")
    if action == "upgrade" and (
        environment.get(prefix + "MIGRATION_ENABLED") != "true"
        or expected_head not in SUPPORTED_BASES
    ):
        raise CommandRuntimeError("s3_schema_upgrade_not_enabled")
    dsn = environment.get(prefix + "DATABASE_URL", "")
    require_s2_database(dsn)
    async with (
        asyncio.timeout(95),
        database_runtime_lifespan(dsn) as db,
        db.engine.connect() as conn,
    ):
        version = await conn.exec_driver_sql("SHOW server_version_num")
        if int(version.scalar_one()) // 10000 != 17:
            raise CommandRuntimeError("s3_schema_postgres_version_mismatch")
        if action == "upgrade":
            assert expected_head is not None
            state = await upgrade_schema(conn, dsn, expected_head)
            head = S3_MIGRATION
        else:
            head = await schema_head(conn)
            state = "schema_observed"
    return {
        "account": "RU",
        "schema_head": head,
        "source_revision": source,
        "state": state,
        "provider_calls": 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "upgrade"))
    parser.add_argument("--expected-head", choices=sorted(SUPPORTED_BASES))
    args = parser.parse_args()
    try:
        outcome = asyncio.run(run_schema(args.action, os.environ, expected_head=args.expected_head))
    except CommandRuntimeError as exc:
        outcome = {"state": "failed", "error_code": str(exc), "provider_calls": 0}
    except (SQLAlchemyError, OSError, ValueError, TimeoutError):
        outcome = {"state": "failed", "error_code": "s3_schema_unavailable", "provider_calls": 0}
    print(json.dumps(outcome, sort_keys=True))
    if outcome["state"] == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
