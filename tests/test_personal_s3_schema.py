from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from app.personal_telegram import release_source, s3_schema
from app.personal_telegram.command_scope import CommandRuntimeError

SOURCE = "a" * 40
DSN = "postgresql+asyncpg://gate_s2@gate-ru-store.railway.internal/gate_s2_ru"
BASE = s3_schema.S2_MIGRATION
TARGET = s3_schema.S3_MIGRATION


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def railway_env():
    return {
        "GATE_ENV": "staging",
        "RAILWAY_PROJECT_NAME": "gate-mtproto-s2",
        "RAILWAY_ENVIRONMENT_NAME": "staging",
        "RAILWAY_SERVICE_NAME": "gate-ru-s3",
        "RAILWAY_GIT_COMMIT_SHA": SOURCE,
        "GATE_PERSONAL_S3_STAGE_SOURCE_REVISION": SOURCE,
        "GATE_PERSONAL_S3_STAGE_DATABASE_URL": DSN,
        "GATE_PERSONAL_S3_STAGE_MIGRATION_ENABLED": "true",
    }


@pytest.fixture
def release_env(railway_env, monkeypatch, tmp_path):
    built_sha = tmp_path / "build-sha"
    built_sha.write_bytes(SOURCE.encode("ascii"))
    monkeypatch.setattr(release_source, "BUILT_SOURCE_PATH", built_sha)
    return railway_env | {
        "RAILWAY_SERVICE_NAME": "gate-ru-enrollment",
        "RAILWAY_PROJECT_ID": release_source.PROJECT_ID,
        "RAILWAY_SERVICE_ID": release_source.SERVICE_ID,
        "RAILWAY_ENVIRONMENT_ID": release_source.RU_ENVIRONMENT_ID,
        "RAILWAY_GIT_BRANCH": release_source.RU_RELEASE_BRANCH,
        "RAILWAY_GIT_REPO_OWNER": "markmalina",
        "RAILWAY_GIT_REPO_NAME": "gate",
        "GATE_PERSONAL_PRODUCT_DATABASE_URL": DSN,
        "GATE_PERSONAL_PRODUCT_SOURCE_REVISION": "b" * 40,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("RAILWAY_GIT_REPO_OWNER", "another-owner"),
        ("RAILWAY_GIT_REPO_NAME", "another-repo"),
        ("RAILWAY_ENVIRONMENT_ID", "another-environment"),
        ("RAILWAY_GIT_COMMIT_SHA", "b" * 40),
        ("RAILWAY_GIT_COMMIT_SHA", ""),
        ("RAILWAY_GIT_BRANCH", "main"),
    ],
)
async def test_release_inspect_rejects_unverified_source(monkeypatch, release_env, field, value):
    db = Mock(side_effect=AssertionError("database opened"))
    monkeypatch.setattr(s3_schema, "database_runtime_lifespan", db)
    with pytest.raises(CommandRuntimeError, match="s3_source_revision_mismatch"):
        await s3_schema.run_schema("inspect", release_env | {field: value})
    db.assert_not_called()


@pytest.mark.anyio
async def test_release_cannot_upgrade_with_explicit_migration_settings(monkeypatch, release_env):
    db = Mock(side_effect=AssertionError("database opened"))
    monkeypatch.setattr(s3_schema, "database_runtime_lifespan", db)
    environment = release_env | {
        "GATE_PERSONAL_PRODUCT_MIGRATION_ENABLED": "true",
        "GATE_PERSONAL_PRODUCT_SOURCE_REVISION": SOURCE,
    }
    with pytest.raises(CommandRuntimeError, match="s3_schema_upgrade_not_enabled"):
        await s3_schema.run_schema("upgrade", environment, expected_head=BASE)
    db.assert_not_called()


@pytest.mark.parametrize(
    ("expires_at", "error"),
    [
        ("2026-11-29T10:05:00Z", "s3_source_release_has_active_grant"),
        ("2026-11-29T10:00:00", "s3_source_release_grant_expiry_invalid"),
        ("", "s3_source_release_grant_expiry_invalid"),
        ("2026-11-29T09:59:59Z", None),
    ],
)
def test_release_does_not_change_revision_under_an_active_grant(
    monkeypatch, release_env, expires_at, error
):
    monkeypatch.setattr(release_source, "utc_now", lambda: datetime(2026, 11, 29, 10, tzinfo=UTC))
    environment = release_env | {
        "GATE_PERSONAL_PRODUCT_ENABLED": "true",
        "GATE_PERSONAL_PRODUCT_GRANT_EXPIRES_AT": expires_at,
    }
    if error is not None:
        with pytest.raises(CommandRuntimeError, match=error):
            release_source.product_release_revision(environment)
    else:
        assert release_source.product_release_revision(environment) == SOURCE


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("RAILWAY_ENVIRONMENT_NAME", "production", "s3_schema_wrong_railway_service"),
        ("RAILWAY_SERVICE_NAME", "gate-ru-enrollment", "s3_schema_wrong_railway_service"),
        ("RAILWAY_GIT_COMMIT_SHA", "b" * 40, "s3_source_revision_mismatch"),
        ("GATE_PERSONAL_S3_STAGE_MIGRATION_ENABLED", "false", "s3_schema_upgrade_not_enabled"),
        (
            "GATE_PERSONAL_S3_STAGE_DATABASE_URL",
            DSN.replace("gate-ru-store", "other"),
            "s2_runtime_database_scope_mismatch",
        ),
    ],
)
async def test_upgrade_rejects_wrong_destination_without_database(
    monkeypatch, railway_env, field, value, code
):
    db = Mock(side_effect=AssertionError("database opened"))
    monkeypatch.setattr(s3_schema, "database_runtime_lifespan", db)
    with pytest.raises(CommandRuntimeError, match=code):
        await s3_schema.run_schema("upgrade", railway_env | {field: value}, expected_head=BASE)
    db.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("heads", "lock_available", "upgrade_ok", "state", "code", "alembic_calls"),
    [
        ([[BASE], [TARGET]], True, True, "schema_upgraded", None, 1),
        ([[TARGET]], True, True, "already_current", None, 0),
        ([["0126_personal_standalone_fence"]], True, True, None, "s3_schema_unexpected_head", 0),
        ([[BASE, TARGET]], True, True, None, "s3_schema_unexpected_head", 0),
        ([], False, True, None, "s3_schema_busy", 0),
        ([[BASE]], True, False, None, "s3_schema_upgrade_failed", 1),
        ([[BASE], [BASE]], True, True, None, "s3_schema_upgrade_unverified", 1),
    ],
)
async def test_upgrade_verifies_head_and_preserves_shared_schema_lock(
    monkeypatch, railway_env, heads, lock_available, upgrade_ok, state, code, alembic_calls
):
    results = iter(heads)
    statements = []

    async def execute(statement):
        statements.append(statement)
        if statement == "SHOW server_version_num":
            return SimpleNamespace(scalar_one=lambda: 170005)
        if "pg_try_advisory_lock" in statement:
            return SimpleNamespace(scalar_one=lambda: lock_available)
        if "pg_advisory_unlock" in statement:
            return None
        assert statement == "SELECT version_num FROM alembic_version"
        versions = next(results)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: versions))

    @asynccontextmanager
    async def connect():
        yield SimpleNamespace(exec_driver_sql=execute, rollback=AsyncMock())

    @asynccontextmanager
    async def database(dsn):
        assert dsn == DSN
        yield SimpleNamespace(engine=SimpleNamespace(connect=connect))

    upgrade = AsyncMock(return_value=upgrade_ok)
    monkeypatch.setattr(s3_schema, "database_runtime_lifespan", database)
    monkeypatch.setattr(s3_schema, "upgrade_private_schema", upgrade)
    if code:
        with pytest.raises(CommandRuntimeError, match=code):
            await s3_schema.run_schema("upgrade", railway_env, expected_head=BASE)
    else:
        assert await s3_schema.run_schema("upgrade", railway_env, expected_head=BASE) == {
            "account": "RU",
            "schema_head": TARGET,
            "source_revision": SOURCE,
            "state": state,
            "provider_calls": 0,
        }
    assert upgrade.await_count == alembic_calls
    if alembic_calls:
        upgrade.assert_awaited_once_with(DSN, TARGET)
    assert f"SELECT pg_try_advisory_lock({s3_schema.S2_SCHEMA_LOCK})" in statements
    assert (
        f"SELECT pg_advisory_unlock({s3_schema.S2_SCHEMA_LOCK})" in statements
    ) == lock_available


@pytest.mark.anyio
@pytest.mark.parametrize("environment_fixture", ["railway_env", "release_env"])
async def test_inspect_needs_neither_oauth_nor_upgrade_flag(
    monkeypatch, request, environment_fixture
):
    execute = AsyncMock(
        side_effect=[
            SimpleNamespace(scalar_one=lambda: 170005),
            SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [BASE])),
        ]
    )

    @asynccontextmanager
    async def connect():
        yield SimpleNamespace(exec_driver_sql=execute)

    @asynccontextmanager
    async def database(dsn):
        assert dsn == DSN
        yield SimpleNamespace(engine=SimpleNamespace(connect=connect))

    monkeypatch.setattr(s3_schema, "database_runtime_lifespan", database)
    environment = request.getfixturevalue(environment_fixture)
    environment.pop("GATE_PERSONAL_S3_STAGE_MIGRATION_ENABLED")

    outcome = await s3_schema.run_schema("inspect", environment)
    assert outcome["state"] == "schema_observed"
    assert outcome["schema_head"] == BASE
    assert outcome["source_revision"] == SOURCE
    assert outcome["provider_calls"] == 0
    assert [call.args[0] for call in execute.await_args_list] == [
        "SHOW server_version_num",
        "SELECT version_num FROM alembic_version",
    ]
