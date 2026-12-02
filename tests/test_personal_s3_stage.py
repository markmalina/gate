"""Staging composition with signed Work OAuth and a provider-free RU worker."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import tomllib
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from app.api import personal_product_mcp, personal_stage
from app.api.personal_command_mcp import PERSONAL_COMMAND_SCOPES
from app.api.personal_stage_file import FIXTURE_PATH
from app.application.personal_telegram_transport import ProviderOutcome, ProviderSendReceipt
from app.core.config import get_settings
from app.infrastructure.database import DatabaseRuntime
from app.personal_telegram import product_bridge, s3_stage
from app.personal_telegram.cloud_session import StoredCloudSession
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.command_store import (
    PersonalRuntimeBase,
    RuntimeBindingRow,
    RuntimeOperationRow,
)
from app.personal_telegram.runtime_cli import RuntimeSettings
from app.personal_telegram.s2_session_vault import SESSION_REF
from app.personal_telegram.s3_stage import S3_MIGRATION, S3StageJournal, S3StageSettings
from app.personal_telegram.saved_messages_dispatch import SavedMessagesApproval
from app.personal_telegram.saved_messages_history import (
    GET_TOOL,
    LIST_TOOL,
    MEDIA_BLOCK,
    MEDIA_TOOL,
    SAVED_CONTENT_SCOPE,
    SAVED_MEDIA_SCOPE,
    read_saved_history,
)
from app.personal_telegram.saved_messages_read import (
    READ_TOOL,
    SAVED_READ_SCOPE,
    SEARCH_TOOL,
    SavedSearch,
    read_saved_messages,
)
from cryptography.fernet import Fernet
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl import functions, types

import test_mcp_oauth
from test_personal_command_mcp import ISSUER, RESOURCE, _token, harness
from test_personal_command_runtime import RecordingSavedMessagesFence
from test_personal_work_stage import call, rpc
from test_saved_messages_history import SyntheticHistory, document, entry

stage_signing_key = test_mcp_oauth.signing_key
gate_m_harness = harness


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config():
    return S3StageSettings(
        GATE_ENV="staging",
        enabled=True,
        database_url="postgresql+asyncpg://gate_s2@gate-ru-store.railway.internal/gate_s2_ru",
        master_key=Fernet.generate_key().decode(),
        resource=RESOURCE,
        issuer=ISSUER,
        jwks_url=ISSUER + "jwks",
        client_id="work-client",
        workspace="mark-personal",
        owner="mark",
        binding_id=uuid4(),
        grant_id=uuid4(),
        grant_expires_at=datetime.now(UTC) + timedelta(minutes=10),
        approval_ref="s3-synthetic-approval",
        expected_provider_owner=42,
        source_revision="a" * 40,
    )


@pytest.fixture
def unarmed_config(config):
    values = config.model_dump()
    values["GATE_ENV"] = values.pop("environment")
    for name in ("grant_id", "grant_expires_at", "approval_ref"):
        values.pop(name)
    return S3StageSettings.model_validate(values)


def stage_env(config, **values):
    return {"RAILWAY_GIT_COMMIT_SHA": config.source_revision, **values}


@pytest.fixture
async def staging_db(config, monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 's3.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeSettings(
        enabled=True,
        database_url=config.database_url,
        workspace=config.workspace,
        owner=config.owner,
        binding_id=config.binding_id,
        session_key=Fernet.generate_key().decode(),
        command_key=Fernet.generate_key().decode(),
        expected_provider_owner=42,
        GATE_PERSONAL_TELEGRAM_API_ID=123,
        GATE_PERSONAL_TELEGRAM_API_HASH="a" * 32,
    )
    async with engine.begin() as conn:
        await conn.run_sync(PersonalRuntimeBase.metadata.create_all)
        await conn.execute(text("CREATE TABLE alembic_version (version_num TEXT)"))
        await conn.execute(
            text("INSERT INTO alembic_version VALUES (:head)"), {"head": S3_MIGRATION}
        )
        await conn.execute(
            text(
                "CREATE TABLE accounts (id TEXT, owner TEXT, telegram_user_id INTEGER, "
                "is_active BOOLEAN, send_enabled BOOLEAN)"
            )
        )
        await conn.execute(
            text("INSERT INTO accounts VALUES (:id, 'mark', 42, true, true)"),
            {"id": config.scope().account_id.hex},
        )
    async with sessions.begin() as session:
        scope = config.scope()
        session.add(
            RuntimeBindingRow(
                id=scope.binding_id,
                workspace=scope.workspace,
                account_id=str(scope.account_id),
                owner_subject=scope.owner_subject,
                session_generation=1,
                ciphertext=runtime.cipher().seal(scope, session="", generation=1),
                revision=0,
                key_version=runtime.key_version,
                custody_state="prepared",
            )
        )

    @asynccontextmanager
    async def local_database(dsn):
        assert dsn == config.database_url.get_secret_value()
        yield DatabaseRuntime(engine, sessions)

    monkeypatch.setattr(s3_stage, "database_runtime_lifespan", local_database)
    monkeypatch.setattr(personal_stage, "database_runtime_lifespan", local_database)
    monkeypatch.setattr(s3_stage, "RuntimeSettings", lambda **_: runtime)
    try:
        yield sessions
    finally:
        await engine.dispose()


def test_default_off_and_explicit_stage_manifest(monkeypatch):
    monkeypatch.delenv("GATE_PERSONAL_S3_STAGE_ENABLED", raising=False)
    with pytest.raises(CommandRuntimeError, match="s3_stage_disabled"):
        personal_stage.create_s3_app()
    manifest = tomllib.loads(Path("railway.personal-s3.toml").read_text())
    start = manifest["deploy"]["startCommand"]
    assert "GATE_PERSONAL_S3_STAGE_ENABLED" in start
    assert "app.api.personal_stage:create_s3_app --factory" in start
    assert "run-one" not in start and "alembic" not in start
    # run-one lives in the volume-bearing S2 image and imports the Work journal.
    assert "httpx" in Path("Dockerfile.personal-s2").read_text()


def test_unarmed_stage_loads_from_environment_without_approval(config, monkeypatch):
    values = {
        "GATE_ENV": "staging",
        "GATE_PERSONAL_S3_STAGE_ENABLED": "true",
        "GATE_PERSONAL_S3_STAGE_DATABASE_URL": config.database_url.get_secret_value(),
        "GATE_PERSONAL_S3_STAGE_MASTER_KEY": config.master_key.get_secret_value(),
        "GATE_PERSONAL_S3_STAGE_RESOURCE": config.resource,
        "GATE_PERSONAL_S3_STAGE_ISSUER": config.issuer,
        "GATE_PERSONAL_S3_STAGE_JWKS_URL": config.jwks_url,
        "GATE_PERSONAL_S3_STAGE_CLIENT_ID": config.client_id,
        "GATE_PERSONAL_S3_STAGE_WORKSPACE": config.workspace,
        "GATE_PERSONAL_S3_STAGE_OWNER": config.owner,
        "GATE_PERSONAL_S3_STAGE_BINDING_ID": str(config.binding_id),
        "GATE_PERSONAL_S3_STAGE_EXPECTED_PROVIDER_OWNER": str(config.expected_provider_owner),
        "GATE_PERSONAL_S3_STAGE_SOURCE_REVISION": config.source_revision,
        "RAILWAY_GIT_COMMIT_SHA": config.source_revision,
    }
    for name in (
        "GATE_PERSONAL_S3_STAGE_GRANT_ID",
        "GATE_PERSONAL_S3_STAGE_GRANT_EXPIRES_AT",
        "GATE_PERSONAL_S3_STAGE_APPROVAL_REF",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    loaded = s3_stage.load_s3_stage()
    assert loaded.approval_ready is False
    assert loaded.source_revision == config.source_revision


@pytest.mark.parametrize(
    "override",
    [
        {"GATE_ENV": "production"},
        {"database_url": "postgresql+asyncpg://gate_s2@localhost/gate_s2_ru"},
        {"resource": "https://gate-mtproto-s1-staging.up.railway.app/mcp"},
        {"file_host": "fixture.oaiusercontent.com"},
        {"source_revision": "not-a-sha"},
    ],
)
def test_wrong_environment_database_or_existing_route_is_rejected(config, override):
    values = config.model_dump()
    values["GATE_ENV"] = values.pop("environment")
    with pytest.raises(ValidationError):
        S3StageSettings.model_validate({**values, **override})


@pytest.mark.anyio
async def test_validation_and_missing_worker_approval_do_not_open_database(config, monkeypatch):
    def forbidden(_dsn):
        pytest.fail("Database was opened")

    monkeypatch.setattr(s3_stage, "database_runtime_lifespan", forbidden)
    environment = stage_env(config)
    assert await s3_stage.run_stage("validate", config, environment) == {
        "account": "RU",
        "state": "configuration_valid",
        "source_revision": config.source_revision,
        "approval_ready": True,
        "provider_calls": 0,
    }
    with pytest.raises(CommandRuntimeError, match="s3_exact_operation_required"):
        await s3_stage.run_stage("run-one", config, environment)
    approval = SavedMessagesApproval(
        uuid4(),
        config.grant_id,
        "b" * 64,
        config.grant_expires_at,
        config.approval_ref,
        config.source_revision,
    )
    with pytest.raises(CommandRuntimeError, match="s3_worker_disabled"):
        await s3_stage.run_stage("run-one", config, environment, approval=approval)


@pytest.mark.anyio
async def test_source_revision_mismatch_fails_before_database_or_session(config, monkeypatch):
    def forbidden(_dsn):
        pytest.fail("Database was opened")

    monkeypatch.setattr(s3_stage, "database_runtime_lifespan", forbidden)
    approval = SavedMessagesApproval(
        uuid4(),
        config.grant_id,
        "b" * 64,
        config.grant_expires_at,
        config.approval_ref,
        config.source_revision,
    )
    with pytest.raises(CommandRuntimeError, match="s3_source_revision_mismatch"):
        await s3_stage.run_stage(
            "run-one",
            config,
            {"GATE_PERSONAL_RUNTIME_ENABLED": "true", "RAILWAY_GIT_COMMIT_SHA": "b" * 40},
            approval=approval,
        )


@pytest.mark.anyio
async def test_prepared_account_and_exact_migration_are_required(config, staging_db):
    journal = S3StageJournal(staging_db, config)
    await journal.check_binding()
    assert await s3_stage.run_stage("preflight", config, stage_env(config)) == {
        "account": "RU",
        "state": "journal_ready",
        "source_revision": config.source_revision,
        "approval_ready": True,
        "provider_calls": 0,
    }
    async with staging_db.begin() as session:
        binding = await session.get(RuntimeBindingRow, config.binding_id)
        binding.session_generation = 2
    await journal.check_binding()
    async with staging_db.begin() as session:
        await session.execute(text("UPDATE alembic_version SET version_num='0125'"))
    with pytest.raises(CommandRuntimeError, match="s3_stage_schema_mismatch"):
        await journal.check_binding()
    async with staging_db.begin() as session:
        await session.execute(
            text("UPDATE alembic_version SET version_num=:head"), {"head": S3_MIGRATION}
        )
        await session.execute(text("UPDATE accounts SET telegram_user_id=77"))
    with pytest.raises(CommandRuntimeError, match="s3_account_pin_mismatch"):
        await journal.check_binding()


@pytest.mark.parametrize(
    "missing",
    ["grant_id", "grant_expires_at", "approval_ref"],
)
def test_approval_bundle_is_all_present_or_all_absent(config, missing):
    values = config.model_dump()
    values["GATE_ENV"] = values.pop("environment")
    values.pop(missing)
    with pytest.raises(ValidationError, match="all present or all absent"):
        S3StageSettings.model_validate(values)


@pytest.mark.anyio
async def test_unarmed_oauth_bootstrap_is_read_only_and_never_opens_worker(
    unarmed_config, staging_db, stage_signing_key, monkeypatch
):
    token = _token(stage_signing_key)
    vault_reads = []

    def forbidden_vault(_environment):
        vault_reads.append(True)
        pytest.fail("Unarmed bootstrap opened the session vault")

    monkeypatch.setattr(s3_stage, "open_runtime_s2_session", forbidden_vault)
    environment = stage_env(unarmed_config, GATE_PERSONAL_RUNTIME_ENABLED="true")
    assert await s3_stage.run_stage("validate", unarmed_config, environment) == {
        "account": "RU",
        "state": "configuration_valid",
        "source_revision": unarmed_config.source_revision,
        "approval_ready": False,
        "provider_calls": 0,
    }
    assert await s3_stage.run_stage("preflight", unarmed_config, environment) == {
        "account": "RU",
        "state": "journal_ready",
        "source_revision": unarmed_config.source_revision,
        "approval_ready": False,
        "provider_calls": 0,
    }
    app = personal_stage.create_app(unarmed_config)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://gate.example"
        ) as client,
    ):
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.headers["cache-control"] == "no-store"
        assert health.json() == {
            "schema": "gate.personal-s3-health/v1",
            "service": "gate-personal-s3",
            "source_revision": unarmed_config.source_revision,
            "schema_head": S3_MIGRATION,
            "journal_online": True,
            "runtime_connected": False,
            "error_code": None,
            "provider_calls": 0,
            "external_effects": 0,
        }
        protected = {
            unarmed_config.workspace,
            unarmed_config.owner,
            str(unarmed_config.binding_id),
            str(unarmed_config.expected_provider_owner),
            unarmed_config.database_url.get_secret_value(),
            unarmed_config.master_key.get_secret_value(),
            unarmed_config.issuer,
            unarmed_config.client_id,
        }
        assert not any(value in health.text for value in protected)
        readiness = (await call(client, "readiness", {}, token))["structuredContent"]
        assert readiness["approval_ready"] is False
        assert readiness["journal_ready"] is True
        assert readiness["blockers"] == [
            "s3_separate_operator_worker_required",
            "s3_exact_approval_required",
        ]
        assert "test_target" not in readiness
        async with staging_db() as session:
            before = await session.scalar(select(func.count()).select_from(RuntimeOperationRow))
        attempts = (
            await call(
                client,
                "prepare",
                {
                    "grant_ref": "grant_" + "1" * 32,
                    "peer_ref": "peer_unarmed_bootstrap",
                    "request_key": "unarmed",
                    "text": "must not persist",
                },
                token,
            ),
            await call(
                client,
                "execute",
                {"operation_ref": "operation_" + "2" * 32},
                token,
            ),
            await call(
                client,
                "cancel",
                {"operation_ref": "operation_" + "2" * 32},
                token,
            ),
        )
        assert all(
            item["isError"] and item["structuredContent"]["error"] == "s3_exact_approval_required"
            for item in attempts
        )
        async with staging_db() as session:
            after = await session.scalar(select(func.count()).select_from(RuntimeOperationRow))
        assert before == after == 0

    for action in ("provision", "run-one"):
        with pytest.raises(CommandRuntimeError, match="s3_exact_approval_required"):
            await s3_stage.run_stage(action, unarmed_config, environment)
    assert vault_reads == []


@pytest.mark.anyio
async def test_s3_health_failure_is_redacted_and_fails_closed(
    unarmed_config, staging_db, stage_signing_key
):
    async with staging_db.begin() as session:
        await session.execute(text("UPDATE alembic_version SET version_num='unexpected'"))
    app = personal_stage.create_app(unarmed_config)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://gate.example"
        ) as client,
    ):
        health = await client.get("/health")
        token = _token(stage_signing_key)
        readiness = await call(client, "readiness", {}, token)
        mutation = await call(
            client,
            "prepare",
            {
                "grant_ref": "grant_" + "1" * 32,
                "peer_ref": "peer_invalid_binding",
                "request_key": "invalid-binding",
                "text": "must not persist",
            },
            token,
        )

    assert health.status_code == 503
    assert health.headers["cache-control"] == "no-store"
    assert health.json() == {
        "schema": "gate.personal-s3-health/v1",
        "service": "gate-personal-s3",
        "source_revision": unarmed_config.source_revision,
        "schema_head": None,
        "journal_online": False,
        "runtime_connected": False,
        "error_code": "s3_journal_unavailable",
        "provider_calls": 0,
        "external_effects": 0,
    }
    assert "unexpected" not in health.text
    assert unarmed_config.database_url.get_secret_value() not in health.text
    assert unarmed_config.master_key.get_secret_value() not in health.text
    assert readiness["isError"]
    assert readiness["structuredContent"]["error"] == "s3_stage_schema_mismatch"
    assert mutation["isError"]
    assert mutation["structuredContent"]["error"] == "s3_stage_schema_mismatch"
    async with staging_db() as session:
        assert await session.scalar(select(func.count()).select_from(RuntimeOperationRow)) == 0


@pytest.mark.anyio
async def test_one_queued_work_operation_reaches_the_shared_worker_and_receipt(
    config, staging_db, stage_signing_key, monkeypatch
):
    token = _token(stage_signing_key)
    fake_fence = RecordingSavedMessagesFence()
    vault_reads = []
    sent = []

    def vault(_environment):
        vault_reads.append(True)
        return StoredCloudSession(123, 42, SESSION_REF, "synthetic")

    class Client:
        connected = False

        def __init__(self, _session, _application):
            pass

        async def connect(self):
            self.connected = True

        async def is_user_authorized(self):
            return True

        async def owner_id(self):
            return 42

        def is_connected(self):
            return self.connected

        async def disconnect(self):
            self.connected = False

        async def send_saved_message(self, message, random_id):
            sent.append((message, random_id))
            return ProviderSendReceipt(ProviderOutcome.SENT, "telegram_321", True)

        async def verify_saved_message(self, message_id, *, owner_id, text):
            assert (message_id, owner_id, text) == (321, 42, "synthetic S3")
            return datetime.now(UTC)

    monkeypatch.setattr(s3_stage, "open_runtime_s2_session", vault)
    monkeypatch.setattr(s3_stage, "TelethonRuntimeClient", Client)
    monkeypatch.setattr(s3_stage, "SqlPersonalTelegramSendFence", lambda *a, **kw: fake_fence)
    app = personal_stage.create_app(config)
    environment = stage_env(config, GATE_PERSONAL_RUNTIME_ENABLED="true")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://gate.example"
        ) as client,
    ):
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["source_revision"] == config.source_revision
        assert health.json()["schema_head"] == S3_MIGRATION
        assert (await client.get(FIXTURE_PATH)).status_code == 404
        assert (await rpc(client, "initialize"))["result"]["serverInfo"][
            "name"
        ] == "gate-personal-s3"
        tools = (await rpc(client, "tools/list"))["result"]["tools"]
        assert [tool["name"] for tool in tools] == list(PERSONAL_COMMAND_SCOPES)
        no_scope = _token(stage_signing_key, omit=("gate_workspace_id", "gate_account_ids"))
        assert (await call(client, "readiness", {}, no_scope))["isError"]

        before = (await call(client, "readiness", {}, token))["structuredContent"]
        assert "test_target" not in before and not before["runtime_connected"]
        assert (await s3_stage.run_stage("provision", config, stage_env(config)))[
            "provider_calls"
        ] == 0
        after = (await call(client, "readiness", {}, token))["structuredContent"]
        message = "synthetic S3"
        prepared = (
            await call(
                client,
                "prepare",
                {**after["test_target"], "request_key": "s3-one", "text": message},
                token,
            )
        )["structuredContent"]
        operation = {"operation_ref": prepared["operation_ref"]}
        queued = (await call(client, "execute", operation, token))["structuredContent"]
        assert queued["state"] == "queued" and queued["sent"] is False
        assert sent == [] and vault_reads == []

        approval = SavedMessagesApproval(
            UUID(hex=operation["operation_ref"].removeprefix("operation_")),
            config.grant_id,
            hashlib.sha256(message.encode()).hexdigest(),
            datetime.now(UTC) + timedelta(minutes=1),
            config.approval_ref,
            config.source_revision,
        )
        for changed in (
            replace(approval, approval_ref="other-owner-approval"),
            replace(approval, source_revision="b" * 40),
        ):
            with pytest.raises(CommandRuntimeError, match="s3_permit_scope_mismatch"):
                await s3_stage.run_stage("run-one", config, environment, approval=changed)
        with pytest.raises(CommandRuntimeError, match="s3_approved_operation_not_queued"):
            await s3_stage.run_stage(
                "run-one", config, environment, approval=approval, readback_only=True
            )
        assert vault_reads == []
        with pytest.raises(CommandRuntimeError, match="s3_approved_text_mismatch"):
            await s3_stage.run_stage(
                "run-one", config, environment, approval=replace(approval, text_sha256="b" * 64)
            )
        assert vault_reads == []

        worker = await s3_stage.run_stage("run-one", config, environment, approval=approval)
        assert worker == {
            "account": "RU",
            "state": "disconnected",
            "error_code": None,
            "source_revision": config.source_revision,
        }
        assert len(sent) == 1 and sent[0][0] == message
        assert fake_fence.reservations[0].physical_peer_key == "user:42"
        expected_permit_digest = hashlib.sha256(
            (
                f"{approval.operation_id.hex}:{approval.delegation_id.hex}:"
                f"{approval.expires_at.astimezone(UTC).isoformat()}:"
                f"{approval.approval_ref}:{approval.source_revision}"
            ).encode()
        ).hexdigest()
        assert fake_fence.reservations[0].approval_digest == expected_permit_digest
        result = (await call(client, "result", operation, token))["structuredContent"]
        assert result["state"] == "succeeded" and result["sent"] is True
        assert result["receipt_ref"] == "telegram_321"
        with pytest.raises(CommandRuntimeError, match="s3_approved_operation_not_queued"):
            await s3_stage.run_stage("run-one", config, environment, approval=approval)
        assert len(sent) == len(vault_reads) == 1


def test_product_rx_work_file_hosts_accept_only_exact_origins(config, monkeypatch):
    values = config.model_dump()
    values["GATE_ENV"] = values.pop("environment")
    values.update(resource=personal_product_mcp.MCP_RESOURCE, bridge_token="b" * 43)
    first = "region-one.oaiusercontent.com"
    second = "region-two.oaiusercontent.com"
    monkeypatch.setenv("GATE_PERSONAL_PRODUCT_RX_FILE_HOST", f"{first}, {second}")
    assert product_bridge.ProductSettings.model_validate(values).rx_file_hosts == (first, second)
    monkeypatch.setenv("GATE_PERSONAL_PRODUCT_RX_FILE_HOST", f"{first},*.oaiusercontent.com")
    with pytest.raises(ValidationError, match="RX file hosts must be exact"):
        product_bridge.ProductSettings.model_validate(values)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("oauth_owner_subject", "restart_for_readback"),
    [(None, False), ("google-oauth2|work-owner", False), ("google-oauth2|work-owner", True)],
)
async def test_gate_m_same_connector_queues_one_hello_and_reads_back_from_new_work(
    config, staging_db, gate_m_harness, monkeypatch, oauth_owner_subject, restart_for_readback
):
    gate, signing_key, _, original = gate_m_harness
    product = personal_product_mcp
    values = config.model_dump()
    values["GATE_ENV"] = values.pop("environment")
    values.update(resource=product.MCP_RESOURCE, bridge_token="b" * 43)
    if oauth_owner_subject is not None:
        monkeypatch.setenv("GATE_PERSONAL_PRODUCT_OAUTH_OWNER_SUBJECT", oauth_owner_subject)
    worker_settings = product_bridge.ProductSettings.model_validate(values)
    settings = original.model_copy(
        update={
            "gate_env": "production",
            "mcp_public_resource_url": product.MCP_RESOURCE,
            "gate_personal_command_tools_enabled": False,
            "gate_personal_product_bridge_token": worker_settings.bridge_token,
        }
    )
    gate.dependency_overrides[get_settings] = lambda: settings
    owner_claims = {"aud": product.MCP_RESOURCE, "sub": oauth_owner_subject or config.owner}
    token = _token(signing_key, **owner_claims)
    bad_client = _token(signing_key, azp="different-client", **owner_claims)
    read_only = _token(signing_key, scope="gate:personal:jobs:read", **owner_claims)
    saved_reader = _token(signing_key, scope=SAVED_READ_SCOPE, **owner_claims)
    history_reader = _token(signing_key, scope=SAVED_CONTENT_SCOPE, **owner_claims)
    media_reader = _token(signing_key, scope=SAVED_MEDIA_SCOPE, **owner_claims)
    owner_access = _token(signing_key, scope=product.PRODUCT_OWNER_SCOPE, **owner_claims)
    wrong_client_reader = _token(
        signing_key, scope=SAVED_READ_SCOPE, azp="different-client", **owner_claims
    )
    denied_subject = config.owner if oauth_owner_subject else "other-subject"
    bad_owner = _token(signing_key, aud=product.MCP_RESOURCE, sub=denied_subject)
    provider_calls = []
    timestamp = datetime.now(UTC)
    fence = RecordingSavedMessagesFence()
    original_media = b"synthetic original video"
    media_history = SyntheticHistory([
        entry(321, "forwarded caption", copied=True, media=document(data=original_media)),
        entry(320, "older text"),
    ], original_media)

    def own_message(message_id, text):
        return types.Message(
            id=message_id, peer_id=types.PeerUser(42), saved_peer_id=types.PeerUser(42),
            date=timestamp, message=text, out=False,
        )

    class Client:
        connected = False

        def __init__(self, _session, _application):
            pass

        async def connect(self):
            self.connected = True

        async def is_user_authorized(self):
            return True

        async def owner_id(self):
            return 42

        def is_connected(self):
            return self.connected

        async def disconnect(self):
            self.connected = False

        async def send_saved_message(self, message, random_id):
            provider_calls.append(("send", message))
            return ProviderSendReceipt(ProviderOutcome.SENT, "telegram_321", True)

        async def verify_saved_message(self, message_id, *, owner_id, text):
            assert (message_id, owner_id, text) == (321, 42, "Hello World")
            if restart_for_readback and worker_settings.source_revision == config.source_revision:
                raise CommandRuntimeError("saved_message_readback_mismatch")
            provider_calls.append(("read", message_id))
            return timestamp

        async def read_saved(self, query, *, owner_id):
            async def invoke(request):
                assert isinstance(request.peer, types.InputPeerSelf)
                if isinstance(request, functions.messages.SearchRequest):
                    provider_calls.append(("search", request.q))
                    messages = {
                        "Hello World": [own_message(321, "Hello World")],
                        "Hello": [own_message(322, "Hello again"), own_message(321, "Hello World")],
                    }.get(request.q, [])
                else:
                    assert isinstance(request, functions.messages.GetHistoryRequest)
                    assert (request.offset_id, request.add_offset, request.limit) == (321, -2, 3)
                    provider_calls.append(("history", request.offset_id))
                    messages = [own_message(322, "Hello again"), own_message(321, "Hello World")]
                return SimpleNamespace(messages=messages)

            return await read_saved_messages(invoke, owner_id=owner_id, query=query)

        async def read_history(self, query, *, owner_id, key):
            return await read_saved_history(
                media_history.invoke, media_history.download, owner_id=owner_id, key=key,
                query=query,
            )

    monkeypatch.setattr(product_bridge, "require_s2_mount", lambda _: None)
    monkeypatch.setattr(
        product_bridge, "ProductSettings",
        lambda *, enabled: worker_settings.model_copy(update={"enabled": enabled}),
    )
    monkeypatch.setattr(
        product_bridge, "database_runtime_lifespan", s3_stage.database_runtime_lifespan
    )
    monkeypatch.setattr(
        s3_stage,
        "open_runtime_s2_session",
        lambda _: StoredCloudSession(123, 42, SESSION_REF, "synthetic"),
    )
    monkeypatch.setattr(s3_stage, "TelethonRuntimeClient", Client)
    monkeypatch.setattr(product_bridge, "TelethonRuntimeClient", Client)
    monkeypatch.setattr(s3_stage, "SqlPersonalTelegramSendFence", lambda *a, **kw: fence)
    environment = stage_env(
        config,
        GATE_PERSONAL_PRODUCT_ENABLED="true",
        GATE_PERSONAL_RUNTIME_ENABLED="true",
    )

    @asynccontextmanager
    async def lifespan(app):
        async with product_bridge.product_lifespan(app, environment):
            yield

    worker_app = FastAPI(lifespan=lifespan)
    worker_app.include_router(product_bridge.router)
    client_class = httpx.AsyncClient
    worker_transport = httpx.ASGITransport(app=worker_app)
    gateway_transport = httpx.ASGITransport(app=gate)

    def relay_client(**params):
        assert not params["follow_redirects"] and not params["trust_env"]
        return client_class(transport=worker_transport, **params)

    monkeypatch.setattr(product.httpx, "AsyncClient", relay_client)

    async def work_tool(name, auth=token, arguments=None, *, full=False):
        async with client_class(
            transport=gateway_transport, base_url=product.MCP_RESOURCE.removesuffix("/mcp")
        ) as client:
            response = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer " + auth},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments or {}},
                },
            )
            result = response.json()["result"]
            return result if full else result["structuredContent"]

    async def wait_for_receipt(field, expected):
        async with asyncio.timeout(5):
            while True:
                receipt = await work_tool(product.RESULT_TOOL, read_only)
                if receipt.get(field) == expected:
                    return receipt
                await asyncio.sleep(0.02)

    async with AsyncExitStack() as worker_lifespan:
        await worker_lifespan.enter_async_context(worker_app.router.lifespan_context(worker_app))
        async with client_class(
            transport=gateway_transport, base_url=product.MCP_RESOURCE.removesuffix("/mcp")
        ) as client:
            listing = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            tools = {tool["name"]: tool for tool in listing.json()["result"]["tools"]}
            assert {
                product.SEND_TOOL,
                product.RESULT_TOOL,
                SEARCH_TOOL,
                READ_TOOL,
                "gate_send_approved_reply",
            } <= tools.keys()
            assert "gate_personal_command_execute" not in tools
            assert tools[SEARCH_TOOL]["annotations"]["readOnlyHint"] is True
            assert tools[MEDIA_TOOL]["_meta"]["ui"]["resourceUri"] == product.SAVED_MEDIA_UI_URI
            assert tools[product.SAVED_MEDIA_CHUNK_TOOL]["_meta"]["ui"]["visibility"] == ["app"]
            viewer = await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "resources/read",
                "params": {"uri": product.SAVED_MEDIA_UI_URI},
            })
            resource = viewer.json()["result"]["contents"][0]
            assert resource["mimeType"] == "text/html;profile=mcp-app"
            assert product.SAVED_MEDIA_CHUNK_TOOL in resource["text"]
            for name in product.PRODUCT_SCOPES:
                assert tools[name]["securitySchemes"] == [
                    {"type": "oauth2", "scopes": [product.PRODUCT_OWNER_SCOPE]}
                ]
            metadata = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
            assert metadata["scopes_supported"].count(product.PRODUCT_OWNER_SCOPE) == 1
            assert not set(product.PRODUCT_SCOPES.values()).intersection(
                metadata["scopes_supported"]
            )
            assert {SEARCH_TOOL, READ_TOOL} <= set(metadata["mcp"]["read_only_tools"])
        async with client_class(transport=worker_transport) as client:
            direct = await client.post(product.BRIDGE_URL, json={"tool": product.SEND_TOOL})
            assert direct.status_code == 403

        assert (await work_tool(product.SEND_TOOL, bad_client))["error"] == "client_scope_denied"
        assert (await work_tool(product.SEND_TOOL, read_only))["error"] == "insufficient_scope"
        assert (await work_tool(product.RESULT_TOOL, bad_owner))["error"] == "ru_scope_denied"
        assert (await work_tool(product.SEND_TOOL, bad_owner))["error"] == "ru_scope_denied"
        assert (await work_tool(product.RESULT_TOOL, read_only))["error"] == "command_not_found"
        query = {"query": "Hello World"}
        assert (await work_tool(SEARCH_TOOL, read_only, query))["error"] == "insufficient_scope"
        assert (await work_tool(SEARCH_TOOL, wrong_client_reader, query))["error"] == (
            "client_scope_denied"
        )
        assert (await work_tool(SEARCH_TOOL, saved_reader, {**query, "peer": "BY"}))["error"] == (
            "invalid_arguments"
        )
        assert (await work_tool(product.SEND_TOOL, saved_reader))["error"] == "insufficient_scope"
        assert provider_calls == []
        queued = await work_tool(product.SEND_TOOL, owner_access)
        assert queued["state"] == "queued" and queued["sent"] is False

        if restart_for_readback:
            pending = await wait_for_receipt("error_code", "saved_message_readback_pending")
            assert pending["telegram_message_id"] == 321 and not pending["sent"]
            assert provider_calls == [("send", "Hello World")]
            await worker_lifespan.aclose()
            worker_settings = worker_settings.model_copy(update={"source_revision": "b" * 40})
            environment["RAILWAY_GIT_COMMIT_SHA"] = worker_settings.source_revision
            await worker_lifespan.enter_async_context(
                worker_app.router.lifespan_context(worker_app)
            )

        receipt = await wait_for_receipt("sent", True)
        Draft202012Validator(tools[product.RESULT_TOOL]["outputSchema"]).validate(receipt)
        assert receipt["operation_ref"] == queued["operation_ref"]
        assert receipt["telegram_message_id"] == 321
        assert receipt["telegram_sent_at"] == timestamp.isoformat()
        replay = await work_tool(product.SEND_TOOL)
        assert replay["telegram_message_id"] == 321 and replay["replay"]
        assert provider_calls == [("send", "Hello World"), ("read", 321)]
        assert len(fence.reservations) == 1
        async with asyncio.timeout(5):
            while (await work_tool(product.RESULT_TOOL, read_only))["runtime_connected"]:
                await asyncio.sleep(0.02)
        store = worker_app.state.personal_product.journal.store
        lease = await store.acquire_owner(now=datetime.now(UTC), ttl=timedelta(seconds=30))
        try:
            denied = await work_tool(SEARCH_TOOL, saved_reader, query)
            assert denied["error"] == "session_owner_unavailable"
            assert provider_calls == [("send", "Hello World"), ("read", 321)]
        finally:
            await store.release_disconnected_owner(lease)
        first = await work_tool(SEARCH_TOOL, saved_reader, query)
        Draft202012Validator(tools[SEARCH_TOOL]["outputSchema"]).validate(first)
        assert first["account"] == "RU" and first["dialog"] == "saved_messages"
        assert first["anchor_id"] is None
        assert [message["telegram_message_id"] for message in first["messages"]] == [321]
        assert datetime.fromisoformat(first["messages"][0]["telegram_sent_at"]) == timestamp
        assert first["messages"][0]["text"] == "Hello World"

        multiple = await work_tool(SEARCH_TOOL, saved_reader, {"query": "Hello"})
        assert [message["telegram_message_id"] for message in multiple["messages"]] == [322, 321]
        empty = await work_tool(SEARCH_TOOL, saved_reader, {"query": "absent"})
        assert empty["messages"] == []
        read = await work_tool(READ_TOOL, saved_reader, {"message_id": 321, "radius": 1})
        Draft202012Validator(tools[READ_TOOL]["outputSchema"]).validate(read)
        assert read["anchor_id"] == 321
        assert [message["telegram_message_id"] for message in read["messages"]] == [322, 321]
        assert provider_calls == [
            ("send", "Hello World"), ("read", 321), ("search", "Hello World"),
            ("search", "Hello"), ("search", "absent"), ("history", 321),
        ]

        assert {LIST_TOOL, GET_TOOL, MEDIA_TOOL} <= tools.keys()
        assert (await work_tool(LIST_TOOL, saved_reader))["error"] == "insufficient_scope"
        wrong_owner = _token(
            signing_key, aud=product.MCP_RESOURCE, sub=denied_subject, scope=SAVED_CONTENT_SCOPE
        )
        assert (await work_tool(LIST_TOOL, wrong_owner))["error"] == "ru_scope_denied"
        wrong_client = _token(
            signing_key, azp="different-client", scope=SAVED_CONTENT_SCOPE, **owner_claims
        )
        assert (await work_tool(LIST_TOOL, wrong_client))["error"] == "client_scope_denied"
        for overrides, reason in (
            ({"sub": denied_subject}, "ru_scope_denied"),
            ({"azp": "different-client"}, "client_scope_denied"),
            ({"gate_workspace_id": "other-workspace"}, "ru_scope_denied"),
            ({"gate_account_ids": [str(uuid4())]}, "ru_scope_denied"),
        ):
            wrong_claims = {**owner_claims, **overrides}
            wrong_token = _token(signing_key, scope=product.PRODUCT_OWNER_SCOPE, **wrong_claims)
            assert (await work_tool(LIST_TOOL, wrong_token))["error"] == reason
        unrelated = await work_tool("gate_get_status", owner_access, full=True)
        assert unrelated["isError"] is True
        assert 'scope="gate:status:read"' in unrelated["_meta"]["mcp/www_authenticate"][0]
        assert media_history.history_requests == []
        page = await work_tool(LIST_TOOL, history_reader, {"limit": 1})
        Draft202012Validator(tools[LIST_TOOL]["outputSchema"]).validate(page)
        assert [item["text"] for item in page["messages"]] == ["forwarded caption"]
        older = await work_tool(LIST_TOOL, owner_access, {"cursor": page["next_cursor"]})
        assert [item["text"] for item in older["messages"]] == ["older text"]
        assert older["next_cursor"] is None
        selected = await work_tool(GET_TOOL, owner_access, {"message_id": 321})
        Draft202012Validator(tools[GET_TOOL]["outputSchema"]).validate(selected)
        assert media_history.downloads == []
        media_args = {
            "message_id": 321,
            "attachment_ref": selected["messages"][0]["attachment"]["attachment_ref"],
        }
        denied = await work_tool(MEDIA_TOOL, history_reader, media_args)
        assert denied["error"] == "insufficient_scope"
        opened = await work_tool(MEDIA_TOOL, media_reader, media_args, full=True)
        Draft202012Validator(tools[MEDIA_TOOL]["outputSchema"]).validate(
            opened["structuredContent"]
        )
        resource = opened["content"][-1]["resource"]
        assert base64.b64decode(resource["blob"]) == original_media
        assert resource["mimeType"] == "video/mp4"
        async with client_class(transport=gateway_transport) as client:
            unauthenticated = await client.get(resource["uri"])
            assert unauthenticated.status_code == 401
            headers = {"Authorization": "Bearer " + media_reader}
            invalid = await client.get(resource["uri"], headers={**headers, "Range": "bytes=99-"})
            assert invalid.status_code == 416
            download = await client.get(resource["uri"], headers={**headers, "Range": "bytes=1-5"})
            assert download.status_code == 206
            assert download.headers["cache-control"] == "private, no-store"
            assert download.content == original_media[1:6]

            large = bytes(range(256)) * (MEDIA_BLOCK // 256) + b"tail"
            media_history.messages[321].media = document(data=large)
            media_history.data = large
            selected = await work_tool(GET_TOOL, history_reader, {"message_id": 321})
            media_args["attachment_ref"] = selected["messages"][0]["attachment"]["attachment_ref"]
            opened = await work_tool(MEDIA_TOOL, media_reader, media_args, full=True)
            link = opened["content"][-1]
            assert link["type"] == "resource_link" and link["size"] == len(large)
            assert opened["_meta"]["media"]["size"] == len(large)
            assert opened["_meta"]["media"]["attachment_ref"] == media_args["attachment_ref"]
            chunk_args = {**media_args, "offset": MEDIA_BLOCK, "length": 4}
            denied = await work_tool(product.SAVED_MEDIA_CHUNK_TOOL, history_reader, chunk_args)
            assert denied["error"] == "insufficient_scope"
            chunk = await work_tool(
                product.SAVED_MEDIA_CHUNK_TOOL, owner_access, chunk_args, full=True
            )
            assert chunk["structuredContent"] == {"offset": MEDIA_BLOCK, "size": len(large)}
            assert base64.b64decode(chunk["_meta"]["base64"]) == b"tail"
            assert "base64" not in str(chunk["content"])
            download = await client.get(
                link["uri"], headers={"Authorization": "Bearer " + owner_access}
            )
            assert download.status_code == 200
            assert download.content == large
            assert media_history.downloads[-2:] == [(0, MEDIA_BLOCK), (MEDIA_BLOCK, 4)]

            audio = b"synthetic voice note"
            media_history.messages[321].message = ""
            media_history.messages[321].media = document(data=audio, voice=True, mime="audio/ogg")
            media_history.data = audio
            voice = await work_tool(GET_TOOL, history_reader, {"message_id": 321})
            voice_item = voice["messages"][0]
            assert voice_item["text"] is None and voice_item["attachment"]["kind"] == "voice"
            media_args["attachment_ref"] = voice_item["attachment"]["attachment_ref"]
            opened = await work_tool(MEDIA_TOOL, owner_access, media_args, full=True)
            audio_block = opened["content"][-1]
            assert audio_block["type"] == "audio" and audio_block["mimeType"] == "audio/ogg"
            assert base64.b64decode(audio_block["data"]) == audio
    async with staging_db() as session:
        operation = (await session.scalars(select(RuntimeOperationRow))).one()
        assert operation.permit_source_revision == config.source_revision


@pytest.mark.anyio
async def test_saved_search_withholds_forwarded_payload_and_rejects_foreign_dialog():
    timestamp = datetime.now(UTC)
    query = SavedSearch(query="Hello")
    peer = types.PeerUser(42)
    copy = types.Message(
        id=1, peer_id=peer, saved_peer_id=types.PeerUser(17),
        date=timestamp, message="other author's text",
    )

    async def forwarded(_):
        return SimpleNamespace(messages=[copy])

    result = await read_saved_messages(forwarded, owner_id=42, query=query)
    assert result.messages[0].kind == "saved_copy"
    assert result.messages[0].text is None

    async def wrong_dialog(_):
        copy.peer_id = types.PeerUser(17)
        return SimpleNamespace(messages=[copy])

    with pytest.raises(CommandRuntimeError, match="saved_messages_response_invalid"):
        await read_saved_messages(wrong_dialog, owner_id=42, query=query)



def test_product_managed_release_uses_exact_railway_commit_without_fixed_pin(monkeypatch):
    revision = "d" * 40
    environment = {
        "GATE_PERSONAL_PRODUCT_MANAGED_RELEASE": "true",
        "RAILWAY_GIT_COMMIT_SHA": revision,
    }
    monkeypatch.setattr(product_bridge, "ProductSettings", lambda **values: values)
    monkeypatch.setenv("GATE_PERSONAL_PRODUCT_ENABLED", "false")
    assert product_bridge.load_product_settings(environment) == {
        "source_revision": revision, "enabled": False,
    }
    active = {**environment, "GATE_PERSONAL_PRODUCT_ENABLED": "true"}
    assert product_bridge.load_product_settings(active) == {
        "source_revision": revision, "enabled": True,
    }
    with pytest.raises(CommandRuntimeError, match="release_mode_conflict"):
        product_bridge.load_product_settings(
            {**environment, "GATE_PERSONAL_PRODUCT_SOURCE_REVISION": "c" * 40}
        )
    with pytest.raises(CommandRuntimeError, match="source_revision_mismatch"):
        product_bridge.load_product_settings({**environment, "RAILWAY_GIT_COMMIT_SHA": "main"})
