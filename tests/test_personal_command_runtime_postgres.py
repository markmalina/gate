"""Real PostgreSQL contention tests; separate disposable schema, no provider."""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.application.personal_telegram_transport import ProviderOutcome, ProviderSendReceipt
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.personal_telegram_fence import SqlPersonalTelegramSendFence
from app.models import canonical, relationship_crm  # noqa: F401
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, Account, Base, PersonalTelegramSendFence
from app.personal_telegram.command_scope import (
    CommandDelegation,
    CommandRuntimeError,
    PeerIdentity,
    RuCommandScope,
    personal_client_namespace,
)
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    LeaseToken,
    PersonalRuntimeBase,
    RuntimeAttemptRow,
    RuntimeBindingRow,
    RuntimeOperationRow,
    SqlCommandStore,
)
from app.personal_telegram.grant_registry import SqlGrantRegistry
from app.personal_telegram.saved_messages_dispatch import (
    SavedMessagesApproval,
    SavedMessagesDispatcher,
)
from app.personal_telegram.session_persistence import SessionCipher
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

NOW = datetime(2026, 10, 11, 21, tzinfo=UTC)
TTL = timedelta(seconds=30)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def pg_runtime():
    url = os.environ.get("DATABASE_URL")
    if not url or not url.startswith("postgresql+asyncpg://"):
        pytest.skip("DATABASE_URL PostgreSQL is required for runtime contention tests")
    schema = f"personal_command_test_{uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(PersonalRuntimeBase.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        scope = RuCommandScope("synthetic-workspace", TELEGRAM_MARK_RU_ACCOUNT_ID, uuid4(), "owner")
        cipher = SessionCipher(key=Fernet.generate_key(), key_version="test-v1")
        async with sessions.begin() as session:
            session.add(
                RuntimeBindingRow(
                    id=scope.binding_id,
                    workspace=scope.workspace,
                    account_id=str(scope.account_id),
                    owner_subject=scope.owner_subject,
                    session_generation=1,
                    ciphertext=cipher.seal(scope, session="", generation=1),
                    revision=0,
                    key_version=cipher.key_version,
                    custody_state="prepared",
                )
            )
        principal = Principal(
            "owner",
            "oauth2",
            frozenset(
                {"gate:personal:send_text", "gate:personal:jobs:read", "gate:personal:jobs:cancel"}
            ),
            AccessScope(scope.workspace, frozenset({scope.account_id}), frozenset()),
            "https://auth.gate.example/",
            "work-client",
        )
        delegation = CommandDelegation(
            uuid4(),
            scope,
            personal_client_namespace(principal),
            frozenset({"send_text"}),
            frozenset({"user:42"}),
            NOW + timedelta(hours=1),
        )
        grants = SqlGrantRegistry(
            sessions, scope=scope, policy_key=Fernet.generate_key(), key_version="grant-v1"
        )
        await grants.install_approved_grant(delegation, approval_ref="synthetic-approval", now=NOW)
        store = SqlCommandStore(
            sessions,
            scope=scope,
            payload_cipher=CommandPayloadCipher(Fernet.generate_key()),
            grants=grants,
        )
        yield SimpleNamespace(
            scope=scope,
            cipher=cipher,
            store=store,
            sessions=sessions,
            principal=principal,
            delegation=delegation,
            grants=grants,
        )
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def prepare(runtime, key):
    return await runtime.store.prepare(
        principal=runtime.principal,
        delegation=runtime.delegation,
        capability="send_text",
        peer=PeerIdentity("user", 42),
        request_key=key,
        payload={"text": "synthetic"},
        now=NOW,
    )


@pytest.mark.anyio
async def test_postgres_saved_messages_commits_both_reservations_before_single_send(pg_runtime):
    async with pg_runtime.sessions.begin() as session:
        connection = await session.connection()
        await connection.run_sync(Base.metadata.create_all)
        session.add(
            Account(
                id=pg_runtime.scope.account_id,
                alias="synthetic-ru",
                owner="mark",
                account_type="personal",
                telegram_user_id=42,
            )
        )
    operation = await prepare(pg_runtime, "saved-messages-concurrent")
    await pg_runtime.store.execute(operation.operation_id, principal=pg_runtime.principal, now=NOW)
    token = await pg_runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await pg_runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    dispatcher = SavedMessagesDispatcher(
        SavedMessagesApproval(
            operation.operation_id,
            pg_runtime.delegation.delegation_id,
            hashlib.sha256(b"synthetic").hexdigest(),
            NOW + timedelta(minutes=2),
            "synthetic-approval",
            "a" * 40,
        ),
        SqlPersonalTelegramSendFence(pg_runtime.sessions, enabled=True),
    )
    sent = []

    async def send(message, random_id):
        async with pg_runtime.sessions() as session:
            fence = (await session.scalars(select(PersonalTelegramSendFence))).one()
            attempt = (await session.scalars(select(RuntimeAttemptRow))).one()
            assert fence.status == attempt.state == "unknown"
            assert fence.reply_draft_id is None and fence.physical_peer_key == "user:42"
            assert int(attempt.random_id) == random_id
        sent.append((message, random_id))
        return ProviderSendReceipt(ProviderOutcome.SENT, "telegram_123", True)

    async def verify(message_id, *, owner_id, text):
        assert (message_id, owner_id, text) == (123, 42, "synthetic")
        return NOW

    stop = asyncio.Event()
    results = await asyncio.gather(
        *(
            dispatcher.dispatch_once(
                pg_runtime.store,
                token,
                verified_owner_id=42,
                send=send,
                verify=verify,
                stop=stop,
                clock=lambda: NOW,
            )
            for _ in range(2)
        )
    )
    assert len(sent) == 1 and sent[0][0] == "synthetic"
    receipts = [item for item in results if item is not None]
    assert receipts
    assert all(
        item.state == "succeeded"
        and item.receipt_ref == "telegram_123"
        and item.telegram_sent_at == NOW
        for item in receipts
    )
    accepted = receipts[0]
    async with pg_runtime.sessions() as session:
        fence = (await session.scalars(select(PersonalTelegramSendFence))).one()
        assert fence.status == "sent" and fence.provider_receipt_ref == accepted.receipt_ref
    await pg_runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
async def test_postgres_only_one_concurrent_tcp_owner_can_be_admitted(pg_runtime):
    results = await asyncio.gather(
        *(pg_runtime.store.acquire_owner(now=NOW, ttl=TTL) for _ in range(8)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, LeaseToken) for result in results) == 1
    assert all(
        isinstance(result, LeaseToken)
        or isinstance(result, CommandRuntimeError)
        and str(result) == "session_owner_unavailable"
        for result in results
    )


@pytest.mark.anyio
async def test_postgres_concurrent_prepare_preserves_one_exact_intent(pg_runtime):
    results = await asyncio.gather(*(prepare(pg_runtime, "same-intent") for _ in range(8)))
    assert len({result.operation_id for result in results}) == 1
    assert sum(not result.replay for result in results) == 1


@pytest.mark.anyio
async def test_postgres_stale_session_revision_cannot_overwrite_new_credential(pg_runtime):
    payload = pg_runtime.cipher.seal(pg_runtime.scope, session="", generation=1)
    results = await asyncio.gather(
        *(
            pg_runtime.store.compare_and_swap(
                pg_runtime.scope,
                expected_revision=0,
                ciphertext=payload,
                key_version="test-v1",
                state="transition",
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert results.count(1) == 1
    assert (
        sum(
            isinstance(result, CommandRuntimeError) and str(result) == "session_revision_conflict"
            for result in results
        )
        == 1
    )
    assert (await pg_runtime.store.load(pg_runtime.scope)).revision == 1


@pytest.mark.anyio
async def test_postgres_recovery_replaces_only_a_disconnected_generation(pg_runtime):
    store, scope, cipher = pg_runtime.store, pg_runtime.scope, pg_runtime.cipher
    operation = await prepare(pg_runtime, "preserve-unknown")
    async with pg_runtime.sessions.begin() as session:
        row = await session.get(RuntimeOperationRow, operation.operation_id)
        row.state, row.error_code, row.receipt_ref = "unknown", "synthetic-unknown", "receipt-42"

    async def replace(candidate="replacement"):
        return await store.replace_disconnected_session(
            cipher=cipher, session_value=candidate, expected_generation=1,
        )

    async def activated(candidate="replacement"):
        return await store.recovery_activated(
            cipher=cipher, session_value=candidate, expected_generation=1,
        )

    token = await store.acquire_owner(now=NOW, ttl=TTL)
    await store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    async with pg_runtime.sessions.begin() as session:
        binding = await session.get(RuntimeBindingRow, scope.binding_id)
        binding.lease_expires_at = NOW - TTL
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await replace()
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await activated()
    await store.release_disconnected_owner(token)
    await store.require_recovery_ready(1, cipher=cipher)

    async with pg_runtime.sessions.begin() as session:
        await session.execute(text("""
            CREATE FUNCTION deny_test_rotation() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'synthetic rollback'; END;
            $$ LANGUAGE plpgsql
        """))
        await session.execute(text("""
            CREATE TRIGGER deny_test_rotation BEFORE UPDATE OF session_generation
            ON personal_command_bindings FOR EACH ROW EXECUTE FUNCTION deny_test_rotation()
        """))
    before = await store.load(scope)
    with pytest.raises(DBAPIError, match="synthetic rollback"):
        await replace()
    assert await store.load(scope) == before
    assert not await activated()
    async with pg_runtime.sessions.begin() as session:
        await session.execute(text("DROP TRIGGER deny_test_rotation ON personal_command_bindings"))

    results = await asyncio.gather(replace(), replace(), return_exceptions=True)
    assert results == [2, 2]
    assert await activated()
    with pytest.raises(CommandRuntimeError, match="ru_recovery_generation_conflict"):
        await activated("different-candidate")
    with pytest.raises(CommandRuntimeError, match="ru_recovery_generation_conflict"):
        await replace("different-candidate")
    record = await store.load(scope)
    assert record.generation == 2 and record.revision == before.revision + 1
    assert cipher.unseal(scope, ciphertext=record.ciphertext, generation=2) == "replacement"
    with pytest.raises(CommandRuntimeError, match="session_revision_conflict"):
        await store.compare_and_swap(
            scope, expected_revision=before.revision, ciphertext=before.ciphertext,
            key_version=before.key_version, state="prepared",
        )
    async with pg_runtime.sessions() as session:
        binding = await session.get(RuntimeBindingRow, scope.binding_id)
        assert binding.last_verified_at is None and binding.last_verified_generation is None
        assert binding.lease_generation == token.generation
        assert binding.health_state == "disconnected"
        row = await session.get(RuntimeOperationRow, operation.operation_id)
        assert (row.state, row.error_code, row.receipt_ref) == (
            "unknown", "synthetic-unknown", "receipt-42",
        )


@pytest.mark.anyio
async def test_postgres_concurrent_claim_cannot_double_dispatch_same_peer(pg_runtime):
    for key in ("intent-1", "intent-2"):
        prepared = await prepare(pg_runtime, key)
        await pg_runtime.store.execute(
            prepared.operation_id,
            principal=pg_runtime.principal,
            delegation=pg_runtime.delegation,
            now=NOW,
        )
    token = await pg_runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await pg_runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    claims = await asyncio.gather(*(pg_runtime.store.claim(token, now=NOW) for _ in range(4)))
    assert sum(command is not None for command in claims) == 1
    async with pg_runtime.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(RuntimeAttemptRow)) == 1


@pytest.mark.anyio
async def test_postgres_finish_failure_rolls_back_both_rows(pg_runtime, monkeypatch):
    from app.personal_telegram import command_transitions
    from app.personal_telegram.command_store import RuntimeOperationRow

    runtime = pg_runtime
    receipt = await prepare(runtime, "rollback-finish")
    await runtime.store.execute(
        receipt.operation_id, principal=runtime.principal, delegation=runtime.delegation, now=NOW,
    )
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    command = await runtime.store.claim(token, now=NOW)
    assert command is not None
    original = command_transitions.finish_attempt

    async def interrupt(session, row, **kwargs):
        await original(session, row, **kwargs)
        await session.flush()
        raise RuntimeError("interrupted_after_flush")

    with monkeypatch.context() as patch:
        patch.setattr(command_transitions, "finish_attempt", interrupt)
        with pytest.raises(RuntimeError, match="interrupted_after_flush"):
            await runtime.store.finish(
                command, token, state="succeeded", now=NOW, receipt_ref="verified",
            )
    async with runtime.sessions() as session:
        operation = await session.get(RuntimeOperationRow, receipt.operation_id)
        attempt = await session.get(RuntimeAttemptRow, command.attempt_id)
        assert operation.state == "running" and operation.receipt_ref is None
        assert attempt.state == "unknown"
    assert await runtime.store.claim(token, now=NOW) is None
    # Reconcile the original attempt, without dispatching it again.
    result = await runtime.store.finish(
        command, token, state="succeeded", now=NOW, receipt_ref="verified",
    )
    assert result.receipt_ref == "verified"
    async with runtime.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(RuntimeAttemptRow)) == 1
        assert (await session.get(RuntimeAttemptRow, command.attempt_id)).state == "succeeded"
