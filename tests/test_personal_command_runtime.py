"""Provider-free lifecycle, persistence and idempotency acceptance tests."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.application.personal_telegram_fence import PersonalSendFenceResult
from app.application.personal_telegram_transport import ProviderOutcome, ProviderSendReceipt
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.personal_telegram_fence import PersonalSendFenceError
from app.models.domain import TELEGRAM_MARK_BY_ACCOUNT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.cloud_worker import (
    RuCloudWorker,
    TelegramApplication,
    TelethonRuntimeClient,
)
from app.personal_telegram.command_scope import (
    CommandDelegation,
    CommandRuntimeError,
    PeerIdentity,
    RuCommandScope,
    personal_client_namespace,
)
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    OperationPermit,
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
from app.personal_telegram.session_persistence import (
    EncryptedSessionRecord,
    SessionCipher,
    open_encrypted_session,
)
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

NOW = datetime(2026, 10, 11, 21, tzinfo=UTC)
TTL = timedelta(seconds=30)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_self_alias_uses_user_physical_key_without_merging_other_peer_kinds() -> None:
    assert PeerIdentity("self", 42).key == PeerIdentity("user", 42).key == "user:42"
    assert PeerIdentity("chat", 42).key == "chat:42"
    assert PeerIdentity("channel", 42).key == "channel:42"


@pytest.fixture
async def runtime(tmp_path):
    scope = RuCommandScope("synthetic-workspace", TELEGRAM_MARK_RU_ACCOUNT_ID, uuid4(), "owner")
    cipher = SessionCipher(key=Fernet.generate_key(), key_version="test-v1")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(PersonalRuntimeBase.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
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
        frozenset({"user:42", "channel:42"}),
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
    await engine.dispose()


async def enqueue(runtime, key: str, *, peer: PeerIdentity | None = None, text: str = "synthetic"):
    prepared = await runtime.store.prepare(
        principal=runtime.principal,
        delegation=runtime.delegation,
        capability="send_text",
        peer=peer or PeerIdentity("user", 42),
        request_key=key,
        payload={"text": text},
        now=NOW,
    )
    return await runtime.store.execute(
        prepared.operation_id, principal=runtime.principal, delegation=runtime.delegation, now=NOW
    )


@pytest.mark.anyio
async def test_explicit_ru_boundary_rejects_by_and_workspace_fallback(runtime):
    with pytest.raises(CommandRuntimeError, match="ru_account_required"):
        replace(runtime.scope, account_id=TELEGRAM_MARK_BY_ACCOUNT_ID).validate()
    for principal in [
        replace(runtime.principal, auth_method="bearer"),
        replace(runtime.principal, subject="other"),
        replace(
            runtime.principal,
            access_scope=replace(runtime.principal.access_scope, account_ids=frozenset()),
        ),
        replace(
            runtime.principal,
            access_scope=replace(
                runtime.principal.access_scope, account_ids=frozenset({TELEGRAM_MARK_BY_ACCOUNT_ID})
            ),
        ),
    ]:
        with pytest.raises(CommandRuntimeError, match="ru_scope_denied"):
            runtime.delegation.admit(
                principal=principal, capability="send_text", peer=PeerIdentity("user", 42), now=NOW
            )


@pytest.mark.anyio
async def test_delegation_expiry_scope_and_revocation(runtime):
    for grant in [
        replace(runtime.delegation, revoked=True),
        replace(runtime.delegation, expires_at=NOW),
    ]:
        with pytest.raises(CommandRuntimeError, match="delegation_inactive"):
            grant.admit(
                principal=runtime.principal,
                capability="send_text",
                peer=PeerIdentity("user", 42),
                now=NOW,
            )
    for capability, peer in [
        ("delete", PeerIdentity("user", 42)),
        ("send_text", PeerIdentity("chat", 42)),
    ]:
        with pytest.raises(CommandRuntimeError, match="command_scope_denied"):
            runtime.delegation.admit(
                principal=runtime.principal, capability=capability, peer=peer, now=NOW
            )


@pytest.mark.anyio
async def test_request_replay_and_independent_identical_intents(runtime):
    first = await enqueue(runtime, "intent-1")
    replay = await runtime.store.prepare(
        principal=runtime.principal,
        delegation=runtime.delegation,
        capability="send_text",
        peer=PeerIdentity("user", 42),
        request_key="intent-1",
        payload={"text": "synthetic"},
        now=NOW,
    )
    assert replay.operation_id == first.operation_id and replay.replay
    second = await enqueue(runtime, "intent-2")
    assert second.operation_id != first.operation_id
    with pytest.raises(CommandRuntimeError, match="request_key_payload_conflict"):
        await enqueue(runtime, "intent-1", text="different")


@pytest.mark.anyio
async def test_lease_expiry_never_authorizes_a_second_connection(runtime):
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await runtime.store.acquire_owner(now=NOW + TTL * 2, ttl=TTL)
    with pytest.raises(CommandRuntimeError, match="session_ownership_lost"):
        await runtime.store.renew_owner(token, now=NOW + TTL * 2, ttl=TTL, health="ready")
    await runtime.store.release_disconnected_owner(token)
    replacement = await runtime.store.acquire_owner(now=NOW + TTL * 2, ttl=TTL)
    assert replacement.owner != token.owner and replacement.generation == token.generation + 1
    with pytest.raises(CommandRuntimeError, match="session_ownership_lost"):
        await runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
async def test_durable_attempt_unknown_quarantines_only_exact_typed_peer(runtime):
    first = await enqueue(runtime, "intent-1")
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    command = await runtime.store.claim(token, now=NOW)
    assert command is not None and command.operation_id == first.operation_id
    await enqueue(runtime, "intent-2")
    other = await enqueue(runtime, "intent-3", peer=PeerIdentity("channel", 42))
    async with runtime.sessions() as session:
        attempt = await session.get(RuntimeAttemptRow, command.attempt_id)
        assert attempt is not None and attempt.state == "unknown"
        assert int(attempt.random_id) == command.random_id > 0
    await runtime.store.release_disconnected_owner(token)
    assert (
        await runtime.store.status(first.operation_id, principal=runtime.principal)
    ).state == "unknown"
    replacement = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(replacement, now=NOW, ttl=TTL, health="ready")
    independent = await runtime.store.claim(replacement, now=NOW)
    assert independent is not None and independent.operation_id == other.operation_id
    assert await runtime.store.claim(replacement, now=NOW) is None


@pytest.mark.anyio
async def test_receipt_replay_never_creates_a_second_attempt(runtime):
    operation = await enqueue(runtime, "intent-1")
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    command = await runtime.store.claim(token, now=NOW)
    assert command is not None
    with pytest.raises(CommandRuntimeError, match="command_receipt_required"):
        await runtime.store.finish(command, token, state="succeeded", now=NOW)
    await runtime.store.finish(
        command, token, state="succeeded", now=NOW, receipt_ref="synthetic-receipt"
    )
    replay = await runtime.store.execute(
        operation.operation_id, principal=runtime.principal, delegation=runtime.delegation, now=NOW
    )
    assert replay.state == "succeeded" and replay.receipt_ref == "synthetic-receipt"
    assert await runtime.store.claim(token, now=NOW) is None
    async with runtime.sessions() as session:
        assert len((await session.scalars(select(RuntimeAttemptRow))).all()) == 1


@pytest.mark.anyio
async def test_cancel_after_dispatch_is_unknown_and_late_ack_is_preserved(runtime):
    operation = await enqueue(runtime, "intent-1")
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    command = await runtime.store.claim(token, now=NOW)
    assert command is not None
    assert (
        await runtime.store.cancel(operation.operation_id, principal=runtime.principal, now=NOW)
    ).state == "unknown"
    assert (
        await runtime.store.finish(
            command, token, state="succeeded", now=NOW, receipt_ref="late-receipt"
        )
    ).state == "succeeded"


@pytest.mark.anyio
async def test_cancel_before_dispatch_has_zero_attempts(runtime):
    operation = await enqueue(runtime, "intent-1")
    assert (
        await runtime.store.cancel(operation.operation_id, principal=runtime.principal, now=NOW)
    ).state == "cancelled"
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    assert await runtime.store.claim(token, now=NOW) is None


class MemoryRepository:
    def __init__(self, record):
        self.record = record
        self.fail = False

    async def load(self, scope):
        return self.record

    async def compare_and_swap(self, scope, *, expected_revision, ciphertext, key_version, state):
        if self.fail:
            raise RuntimeError("synthetic-sensitive-provider-detail")
        assert expected_revision == self.record.revision
        self.record = EncryptedSessionRecord(
            ciphertext, expected_revision + 1, key_version, state, self.record.generation,
        )
        return self.record.revision


@pytest.mark.anyio
async def test_actual_telethon_callback_roundtrip_dc_change_close_and_transient_clone(runtime):
    from telethon import TelegramClient
    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    repo = MemoryRepository(await runtime.store.load(runtime.scope))
    session = await open_encrypted_session(
        scope=runtime.scope, cipher=runtime.cipher, repository=repo
    )
    session.set_dc(2, "149.154.167.51", 443)
    client = TelegramClient(session, 123, "a" * 32, receive_updates=False)
    await client._auth_key_callback(AuthKey(bytes(range(256))))
    serialized = runtime.cipher.unseal(
        runtime.scope, ciphertext=repo.record.ciphertext, generation=1
    )
    restored = StringSession(serialized)
    assert restored.dc_id == 2 and restored.auth_key.key == bytes(range(256))
    session.set_dc(4, "149.154.167.91", 443)
    await session.close()
    restored = StringSession(
        runtime.cipher.unseal(runtime.scope, ciphertext=repo.record.ciphertext, generation=1)
    )
    assert restored.dc_id == 4 and repo.record.revision == 2
    clone = session.clone()
    clone.set_dc(3, "149.154.175.100", 443)
    clone.auth_key = AuthKey(b"x" * 256)
    clone.save()
    assert repo.record.revision == 2
    with pytest.raises(CommandRuntimeError, match="explicit_session_revoke_required"):
        await session.delete()


@pytest.mark.anyio
async def test_session_failure_poisoning_redaction_and_scope_tamper(runtime):
    repo = MemoryRepository(await runtime.store.load(runtime.scope))
    session = await open_encrypted_session(
        scope=runtime.scope, cipher=runtime.cipher, repository=repo
    )
    repo.fail = True
    for _ in range(2):
        with pytest.raises(CommandRuntimeError, match="^session_persistence_failed$"):
            await session.save()
    assert repo.record.revision == 0
    for scope, generation in [(replace(runtime.scope, workspace="foreign"), 1), (runtime.scope, 2)]:
        with pytest.raises(CommandRuntimeError, match="session_envelope_unavailable"):
            runtime.cipher.unseal(scope, ciphertext=repo.record.ciphertext, generation=generation)


class FakeClient:
    def __init__(self, stop, *, owner=42, authorized=True, disconnect_fail=False):
        self.stop = stop
        self.owner = owner
        self.authorized = authorized
        self.disconnect_fail = disconnect_fail
        self.connected = False
        self.connect_count = 0

    async def connect(self):
        self.connect_count += 1
        self.connected = True

    async def is_user_authorized(self):
        return self.authorized

    async def owner_id(self):
        self.stop.set()
        return self.owner

    async def disconnect(self):
        if self.disconnect_fail:
            raise RuntimeError("synthetic-sensitive-disconnect-detail")
        self.connected = False

    def is_connected(self):
        return self.connected


def worker(runtime, client, *, enabled=True, saved_messages=None, clock=lambda: NOW,
           on_demand_lock=None):
    return RuCloudWorker(
        store=runtime.store,
        cipher=runtime.cipher,
        expected_provider_user_id=42,
        client_factory=lambda session: client,
        enabled=enabled,
        saved_messages=saved_messages,
        clock=clock,
        on_demand_lock=on_demand_lock,
    )


@pytest.mark.anyio
async def test_worker_default_off_constructs_no_client_and_no_lease(runtime):
    stop = asyncio.Event()
    client = FakeClient(stop)
    assert (await worker(runtime, client, enabled=False).run_until(stop)).state == "disabled"
    assert client.connect_count == 0
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.release_disconnected_owner(token)
    assert "a" * 32 not in repr(TelegramApplication(123, "a" * 32))


@pytest.mark.anyio
async def test_recovery_readback_and_worker_generation_fail_closed(runtime):
    store = runtime.store

    async def activated(candidate, generation=1):
        return await store.recovery_activated(
            cipher=runtime.cipher, session_value=candidate, expected_generation=generation,
        )

    assert not await activated("replacement")
    store.expected_session_generation = 2
    with pytest.raises(CommandRuntimeError, match="ru_recovery_generation_conflict"):
        await store.acquire_owner(now=NOW, ttl=TTL)
    assert await store.replace_disconnected_session(
        cipher=runtime.cipher, session_value="replacement", expected_generation=1,
    ) == 2
    assert await activated("replacement")
    with pytest.raises(CommandRuntimeError, match="ru_recovery_generation_conflict"):
        await activated("different-candidate")
    with pytest.raises(CommandRuntimeError, match="ru_recovery_generation_conflict"):
        await activated("replacement", generation=3)
    token = await store.acquire_owner(now=NOW, ttl=TTL)
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await store.acquire_owner(now=NOW + TTL * 2, ttl=TTL)
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await activated("replacement")
    await store.release_disconnected_owner(token)
    assert await activated("replacement")


@pytest.mark.anyio
async def test_worker_opens_replaced_generation_and_persists_it(runtime):
    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    replacement = StringSession()
    replacement.set_dc(2, "149.154.167.51", 443)
    replacement.auth_key = AuthKey(bytes(range(256)))
    assert await runtime.store.replace_disconnected_session(
        cipher=runtime.cipher, session_value=replacement.save(), expected_generation=1,
    ) == 2
    stop = asyncio.Event()
    client = FakeClient(stop)
    runner = worker(runtime, client)
    opened = []

    def create_client(session):
        opened.append(session)
        return client

    async def disconnect():
        await opened[0].close()
        client.connected = False

    runner.client_factory = create_client
    client.disconnect = disconnect
    assert (await runner.run_until(stop)).state == "disconnected"
    assert len(opened) == 1 and opened[0].auth_key.key == replacement.auth_key.key
    record = await runtime.store.load(runtime.scope)
    assert record.generation == 2 and record.revision == 2
    assert runtime.cipher.unseal(
        runtime.scope, ciphertext=record.ciphertext, generation=2,
    ) == replacement.save()


@pytest.mark.anyio
async def test_worker_verified_connection_and_restart(runtime):
    for _ in range(2):
        stop = asyncio.Event()
        client = FakeClient(stop)
        result = await worker(runtime, client).run_until(stop)
        assert result.state == "disconnected" and client.connect_count == 1
        assert not client.connected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "owner,authorized,code",
    [
        (99, True, "ru_session_owner_mismatch"),
        (42, False, "ru_session_login_required"),
    ],
)
async def test_worker_rejects_wrong_owner_or_revoked_session(runtime, owner, authorized, code):
    stop = asyncio.Event()
    client = FakeClient(stop, owner=owner, authorized=authorized)
    result = await worker(runtime, client).run_until(stop)
    assert result.code == code and not client.connected
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
async def test_worker_disconnect_failure_latches_ownership(runtime):
    stop = asyncio.Event()
    client = FakeClient(stop, disconnect_fail=True)
    result = await worker(runtime, client).run_until(stop)
    assert result.code == "session_disconnect_unconfirmed" and client.connected
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await runtime.store.acquire_owner(now=NOW + timedelta(hours=1), ttl=TTL)


@pytest.mark.anyio
async def test_session_cancelled_commit_is_poisoned_and_preserves_cancellation(runtime):
    repo = MemoryRepository(await runtime.store.load(runtime.scope))
    session = await open_encrypted_session(
        scope=runtime.scope, cipher=runtime.cipher, repository=repo
    )

    async def cancelled_commit(*args, **kwargs):
        raise asyncio.CancelledError

    repo.compare_and_swap = cancelled_commit
    with pytest.raises(asyncio.CancelledError):
        await session.save()
    with pytest.raises(CommandRuntimeError, match="session_persistence_failed"):
        await session.save()


@pytest.mark.anyio
async def test_session_concurrent_saves_serialize_and_invalid_format_is_redacted(runtime):
    repo = MemoryRepository(await runtime.store.load(runtime.scope))
    session = await open_encrypted_session(
        scope=runtime.scope, cipher=runtime.cipher, repository=repo
    )
    await asyncio.gather(*(session.save() for _ in range(5)))
    assert repo.record.revision == 5 and repo.record.state == "transition"
    repo.record = EncryptedSessionRecord(
        runtime.cipher.seal(runtime.scope, session="1AA", generation=1),
        6,
        runtime.cipher.key_version,
        "prepared",
        1,
    )
    with pytest.raises(CommandRuntimeError, match="session_format_invalid"):
        await open_encrypted_session(
            scope=runtime.scope, cipher=runtime.cipher, repository=repo
        )


@pytest.mark.anyio
async def test_worker_lost_database_before_ready_disconnects_without_dispatch(runtime, monkeypatch):
    original = runtime.store.renew_owner

    async def failed_renew(token, *, now, ttl, health):
        if health == "ready":
            raise RuntimeError("synthetic-sensitive-db-detail")
        await original(token, now=now, ttl=ttl, health=health)

    monkeypatch.setattr(runtime.store, "renew_owner", failed_renew)
    stop = asyncio.Event()
    client = FakeClient(stop)
    result = await worker(runtime, client).run_until(stop)
    assert result.code == "telegram_runtime_failed" and not client.connected
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
async def test_second_worker_never_constructs_a_client(runtime):
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    client = FakeClient(asyncio.Event())
    with pytest.raises(CommandRuntimeError, match="session_owner_unavailable"):
        await worker(runtime, client).run_until(client.stop)
    assert client.connect_count == 0
    await runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
async def test_ru_request_waits_for_an_inflight_catalog_lease(runtime):
    reading = asyncio.Event()
    finish_read = asyncio.Event()
    preparing = asyncio.Event()
    lock = asyncio.Lock()
    catalog_client, text_client = (FakeClient(asyncio.Event()) for _ in range(2))
    catalog = worker(runtime, catalog_client, on_demand_lock=lock)
    text = worker(runtime, text_client, on_demand_lock=lock)

    async def read(client):
        assert client.is_connected()
        reading.set()
        await finish_read.wait()
        return "catalog"

    async def check_recipient(client):
        assert client.is_connected()
        assert not catalog_client.is_connected()
        return "prepared"

    async def prepare():
        preparing.set()
        return await text._run_read(check_recipient)

    async with asyncio.TaskGroup() as work:
        catalog_result = work.create_task(catalog._run_read(read))
        await reading.wait()
        text_result = work.create_task(prepare())
        await preparing.wait()
        assert not text_result.done() and text_client.connect_count == 0
        finish_read.set()

    assert catalog_result.result() == "catalog"
    assert text_result.result() == "prepared"
    assert not text_client.is_connected()


@pytest.mark.anyio
async def test_execute_rechecks_revocation_and_expiry_before_queueing(runtime):
    operation = await runtime.store.prepare(
        principal=runtime.principal,
        delegation=runtime.delegation,
        capability="send_text",
        peer=PeerIdentity("user", 42),
        request_key="intent-1",
        payload={"text": "synthetic"},
        now=NOW,
    )
    with pytest.raises(CommandRuntimeError, match="delegation_inactive"):
        await runtime.store.execute(
            operation.operation_id,
            principal=runtime.principal,
            delegation=replace(runtime.delegation, revoked=True),
            now=NOW,
        )
    with pytest.raises(CommandRuntimeError, match="delegation_inactive"):
        await runtime.store.execute(
            operation.operation_id,
            principal=runtime.principal,
            delegation=runtime.delegation,
            now=runtime.delegation.expires_at,
        )
    assert (
        await runtime.store.status(operation.operation_id, principal=runtime.principal)
    ).state == "prepared"


@pytest.mark.anyio
async def test_durable_revocation_denies_queue_and_worker_but_preserves_owner_receipt(runtime):
    operation = await enqueue(runtime, "revocation-intent")
    await runtime.grants.revoke(
        principal=runtime.principal,
        delegation_id=runtime.delegation.delegation_id,
        expected_revision=0,
        now=NOW,
    )
    with pytest.raises(CommandRuntimeError, match="delegation_inactive"):
        await runtime.store.execute(operation.operation_id, principal=runtime.principal, now=NOW)
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready")
    assert await runtime.store.claim(token, now=NOW) is None
    status = await runtime.store.status(operation.operation_id, principal=runtime.principal)
    assert status.state == "rejected" and status.error_code == "delegation_inactive"
    async with runtime.sessions() as session:
        assert not (await session.scalars(select(RuntimeAttemptRow))).all()


@pytest.mark.anyio
async def test_caller_modified_grant_policy_has_no_authority(runtime):
    with pytest.raises(CommandRuntimeError, match="delegation_policy_conflict"):
        await runtime.store.prepare(
            principal=runtime.principal,
            delegation=replace(runtime.delegation, expires_at=NOW + timedelta(days=1)),
            capability="send_text",
            peer=PeerIdentity("user", 42),
            request_key="tampered-grant",
            payload={"text": "synthetic"},
            now=NOW,
        )


@pytest.mark.anyio
async def test_operation_read_and_cancel_are_bound_to_verified_client(runtime):
    operation = await enqueue(runtime, "client-bound-intent")
    foreign = replace(runtime.principal, oauth_client_id="other-work-client")
    for action in [
        lambda: runtime.store.status(operation.operation_id, principal=foreign),
        lambda: runtime.store.cancel(operation.operation_id, principal=foreign, now=NOW),
        lambda: runtime.store.execute(operation.operation_id, principal=foreign, now=NOW),
    ]:
        with pytest.raises(CommandRuntimeError, match="client_scope_denied"):
            await action()
    assert (
        await runtime.store.status(operation.operation_id, principal=runtime.principal)
    ).state == "queued"


@pytest.mark.anyio
async def test_unbound_grant_registry_cannot_prepare(runtime):
    store = SqlCommandStore(
        runtime.sessions,
        scope=runtime.scope,
        payload_cipher=CommandPayloadCipher(Fernet.generate_key()),
    )
    with pytest.raises(CommandRuntimeError, match="delegation_registry_unbound"):
        await store.prepare(
            principal=runtime.principal,
            delegation=runtime.delegation,
            capability="send_text",
            peer=PeerIdentity("user", 42),
            request_key="unbound",
            payload={"text": "synthetic"},
            now=NOW,
        )


class RecordingSavedMessagesFence:
    def __init__(self, *, refused=False, replay=False, after_reserve=None, lose_receipt=False):
        self.refused = refused
        self.replay = replay
        self.after_reserve = after_reserve
        self.lose_receipt = lose_receipt
        self.reservations = []
        self.finishes = []
        self.fence_id = uuid4()

    async def reserve(self, command):
        self.reservations.append(command)
        if self.refused:
            raise PersonalSendFenceError("synthetic_admission_refused")
        if self.after_reserve is not None:
            await self.after_reserve()
        return PersonalSendFenceResult(self.fence_id, "unknown", None, self.replay)

    async def finalize(self, command, *, outcome, receipt_ref, external_effect_performed):
        assert command == self.reservations[-1]
        self.finishes.append((outcome, receipt_ref, external_effect_performed))
        if self.lose_receipt:
            raise OSError("synthetic lost acknowledgement")
        return PersonalSendFenceResult(self.fence_id, outcome, receipt_ref, False)


class RecordingSavedMessagesClient(FakeClient):
    def __init__(self, stop, fence, *, timeout=False, owner=42):
        super().__init__(stop, owner=owner)
        self.fence = fence
        self.timeout = timeout
        self.sends = []

    async def owner_id(self):
        return self.owner

    async def send_saved_message(self, text, random_id):
        assert self.is_connected() and len(self.fence.reservations) == 1
        self.sends.append((text, random_id))
        if self.timeout:
            raise TimeoutError
        return ProviderSendReceipt(ProviderOutcome.SENT, "telegram_123", True)

    async def verify_saved_message(self, message_id, *, owner_id, text):
        assert message_id == 123 and owner_id == self.owner and text == "synthetic"
        return NOW


def saved_dispatch(runtime, operation, fence, *, text="synthetic"):
    approval = SavedMessagesApproval(
        operation.operation_id,
        runtime.delegation.delegation_id,
        hashlib.sha256(text.encode()).hexdigest(),
        NOW + timedelta(minutes=2),
        "synthetic-approval",
        "a" * 40,
    )
    return SavedMessagesDispatcher(approval, fence)


@pytest.mark.anyio
async def test_exact_operation_permit_is_durable_immutable_and_claim_bound(runtime):
    operation = await enqueue(runtime, "durable-permit", peer=PeerIdentity("self", 42))
    permit = OperationPermit(
        approval_ref="synthetic-approval",
        source_revision="a" * 40,
        text_sha256=hashlib.sha256(b"synthetic").hexdigest(),
        expires_at=NOW + timedelta(minutes=2),
    )
    assert (
        await runtime.store.install_permit(operation.operation_id, permit=permit, now=NOW)
        == permit.expires_at
    )
    assert (
        await runtime.store.install_permit(operation.operation_id, permit=permit, now=NOW)
        == permit.expires_at
    )
    with pytest.raises(CommandRuntimeError, match="command_permit_conflict"):
        await runtime.store.install_permit(
            operation.operation_id,
            permit=replace(permit, source_revision="b" * 40),
            now=NOW,
        )
    other = await enqueue(runtime, "same-approval-other-operation", peer=PeerIdentity("self", 42))
    with pytest.raises(CommandRuntimeError, match="command_permit_conflict"):
        await runtime.store.install_permit(other.operation_id, permit=permit, now=NOW)

    async with runtime.sessions() as session:
        row = await session.get(RuntimeOperationRow, operation.operation_id)
        assert row is not None
        assert (
            row.permit_approval_ref,
            row.permit_source_revision,
            row.permit_text_sha256,
            row.permit_expires_at.replace(tzinfo=UTC),
        ) == (
            permit.approval_ref,
            permit.source_revision,
            permit.text_sha256,
            permit.expires_at,
        )

    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    with pytest.raises(CommandRuntimeError, match="command_permit_conflict"):
        await runtime.store.claim(
            token,
            now=NOW,
            operation_id=operation.operation_id,
            permit=replace(permit, text_sha256="b" * 64),
        )
    async with runtime.sessions() as session:
        assert (await session.scalars(select(RuntimeAttemptRow))).all() == []
    command = await runtime.store.claim(
        token, now=NOW, operation_id=operation.operation_id, permit=permit
    )
    assert command is not None and command.permit == permit
    await runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("timeout", "lose_receipt", "outcome"),
    [(False, False, "succeeded"), (True, False, "unknown"), (False, True, "unknown")],
)
async def test_saved_messages_dispatches_one_approved_intent(
    runtime, timeout, lose_receipt, outcome
):
    unrelated = await enqueue(runtime, "earlier-channel", peer=PeerIdentity("channel", 42))
    operation = await enqueue(runtime, "approved-self", peer=PeerIdentity("self", 42))
    fence = RecordingSavedMessagesFence(lose_receipt=lose_receipt)
    stop = asyncio.Event()
    client = RecordingSavedMessagesClient(stop, fence, timeout=timeout)
    dispatcher = saved_dispatch(runtime, operation, fence)
    result = await asyncio.wait_for(
        worker(runtime, client, saved_messages=dispatcher).run_until(stop), timeout=2
    )
    assert result.state == "disconnected"
    assert not client.connected and len(client.sends) == 1
    entry = fence.reservations[0]
    assert entry.physical_peer_key == "user:42" and entry.draft_id is None
    assert entry.idempotency_key == "send_" + operation.operation_id.hex
    status = await runtime.store.status(operation.operation_id, principal=runtime.principal)
    assert status.state == outcome
    assert status.receipt_ref == ("telegram_123" if outcome == "succeeded" else None)
    assert (
        await runtime.store.status(unrelated.operation_id, principal=runtime.principal)
    ).state == "queued"
    async with runtime.sessions() as session:
        attempt = (await session.scalars(select(RuntimeAttemptRow))).one()
        assert client.sends == [("synthetic", int(attempt.random_id))]
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    assert (
        await dispatcher.dispatch_once(
            runtime.store,
            token,
            verified_owner_id=42,
            send=client.send_saved_message,
            verify=client.verify_saved_message,
            clock=lambda: NOW,
            stop=stop,
        )
        is None
    )
    await runtime.store.release_disconnected_owner(token)
    assert len(client.sends) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change", ["revoke", "cancel", "expiry", "refuse", "replay", "text", "peer"]
)
async def test_saved_messages_refuses_changed_or_unadmitted_commands(runtime, change):
    peer = PeerIdentity("channel", 42) if change == "peer" else PeerIdentity("self", 42)
    operation = await enqueue(runtime, "admission-case", peer=peer)
    time = NOW

    async def change_after_reservation():
        nonlocal time
        if change == "revoke":
            await runtime.grants.revoke(
                principal=runtime.principal,
                delegation_id=runtime.delegation.delegation_id,
                expected_revision=0,
                now=NOW,
            )
        if change == "cancel":
            await runtime.store.cancel(operation.operation_id, principal=runtime.principal, now=NOW)
        if change == "expiry":
            time += timedelta(seconds=10)

    fence = RecordingSavedMessagesFence(
        refused=change == "refuse",
        replay=change == "replay",
        after_reserve=change_after_reservation,
    )
    stop = asyncio.Event()
    client = RecordingSavedMessagesClient(stop, fence)
    dispatcher = saved_dispatch(
        runtime, operation, fence, text="other message" if change == "text" else "synthetic"
    )
    if change == "expiry":
        dispatcher = replace(
            dispatcher, approval=replace(dispatcher.approval, expires_at=NOW + timedelta(seconds=5))
        )
    result = await asyncio.wait_for(
        worker(runtime, client, saved_messages=dispatcher, clock=lambda: time).run_until(stop),
        timeout=2,
    )
    assert result.state == ("failed" if change == "text" else "disconnected")
    assert client.sends == []
    status = await runtime.store.status(operation.operation_id, principal=runtime.principal)
    expected_state = (
        "queued" if change == "text" else "unknown" if change == "replay" else "rejected"
    )
    assert status.state == expected_state
    assert status.receipt_ref is None
    if change in {"revoke", "cancel", "expiry"}:
        assert fence.finishes == [("rejected", None, False)]
    if change in {"text", "peer"}:
        assert fence.reservations == []


@pytest.mark.anyio
async def test_saved_messages_is_opt_in_for_verified_worker(runtime):
    operation = await enqueue(runtime, "read-only-worker", peer=PeerIdentity("self", 42))
    stop = asyncio.Event()
    client = FakeClient(stop)
    assert (await worker(runtime, client).run_until(stop)).state == "disconnected"
    assert (
        await runtime.store.status(operation.operation_id, principal=runtime.principal)
    ).state == "queued"


@pytest.mark.anyio
async def test_saved_messages_worker_does_not_connect_after_stop(runtime):
    operation = await enqueue(runtime, "stopped-worker", peer=PeerIdentity("self", 42))
    stop = asyncio.Event()
    stop.set()
    fence = RecordingSavedMessagesFence()
    client = RecordingSavedMessagesClient(stop, fence)
    dispatcher = saved_dispatch(runtime, operation, fence)
    result = await worker(runtime, client, saved_messages=dispatcher).run_until(stop)
    assert result.code == "saved_messages_approval_inactive"
    assert client.connect_count == 0 and fence.reservations == []


@pytest.mark.anyio
async def test_telethon_saved_messages_has_no_address_parameter(monkeypatch):
    from telethon import functions, types
    from telethon.sessions import StringSession

    client = TelethonRuntimeClient(StringSession(), TelegramApplication(123, "a" * 32))
    sent = []

    async def fake_rpc(request):
        sent.append(request)
        return types.UpdateShortSentMessage(123, 10, 1, NOW, out=True)

    monkeypatch.setattr(client, "_client", fake_rpc)
    receipt = await client.send_saved_message("synthetic", 42)
    assert receipt == ProviderSendReceipt(ProviderOutcome.SENT, "telegram_123", True)
    assert len(sent) == 1 and isinstance(sent[0], functions.messages.SendMessageRequest)
    assert isinstance(sent[0].peer, types.InputPeerSelf)
    assert sent[0].random_id == 42 and sent[0].message == "synthetic"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("actual_id", "peer", "outgoing", "actual_text", "saved_peer", "sender", "forwarded", "ok"),
    [
        (123, 42, True, "Hello World", None, None, False, True),
        (123, 42, False, "Hello World", 42, None, False, True),
        (124, 42, True, "Hello World", None, None, False, False),
        (123, 43, True, "Hello World", None, None, False, False),
        (123, 42, False, "Hello World", None, None, False, False),
        (123, 42, False, "Hello World", 43, None, False, False),
        (123, 42, False, "Hello World", 42, 43, False, False),
        (123, 42, False, "Hello World", 42, None, True, False),
        (123, 42, True, "Other", None, None, False, False),
    ],
)
async def test_saved_message_readback_checks_exact_id_self_direction_and_text(
    monkeypatch, actual_id, peer, outgoing, actual_text, saved_peer, sender, forwarded, ok
):
    from telethon import functions, types
    from telethon.sessions import StringSession

    client = TelethonRuntimeClient(StringSession(), TelegramApplication(123, "a" * 32))
    calls = []

    async def fake_rpc(request):
        calls.append(request)
        return types.messages.Messages(
            messages=[
                types.Message(
                    id=actual_id,
                    peer_id=types.PeerUser(peer),
                    date=NOW,
                    message=actual_text,
                    out=outgoing,
                    saved_peer_id=types.PeerUser(saved_peer) if saved_peer is not None else None,
                    from_id=types.PeerUser(sender) if sender is not None else None,
                    fwd_from=types.MessageFwdHeader(date=NOW) if forwarded else None,
                )
            ],
            chats=[],
            topics=[],
            users=[],
        )

    monkeypatch.setattr(client, "_client", fake_rpc)
    if ok:
        assert await client.verify_saved_message(123, owner_id=42, text="Hello World") == NOW
    else:
        with pytest.raises(CommandRuntimeError, match="saved_message_readback_mismatch"):
            await client.verify_saved_message(123, owner_id=42, text="Hello World")
    assert len(calls) == 1
    assert isinstance(calls[0], functions.messages.GetMessagesRequest)
    assert calls[0].id[0].id == 123


@pytest.mark.anyio
@pytest.mark.parametrize("flood", [False, True])
async def test_readback_recovers_on_new_worker_lease_without_resending(runtime, flood):
    operation = await enqueue(runtime, "readback-retry", peer=PeerIdentity("self", 42))
    fence = RecordingSavedMessagesFence()
    stop = asyncio.Event()
    client = RecordingSavedMessagesClient(stop, fence)
    dispatcher = saved_dispatch(runtime, operation, fence)

    async def unavailable(message_id, *, owner_id, text):
        if flood:
            from telethon.errors import FloodWaitError

            raise FloodWaitError(None, capture=1)
        raise TimeoutError

    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    client.connected = True
    pending = await dispatcher.dispatch_once(
        runtime.store,
        token,
        verified_owner_id=42,
        send=client.send_saved_message,
        verify=unavailable,
        clock=lambda: NOW,
        stop=stop,
    )
    assert pending.error_code == "saved_message_readback_pending"
    assert pending.receipt_ref == "telegram_123" and pending.telegram_sent_at is None
    await runtime.store.release_disconnected_owner(token)

    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    if flood:
        paused = await dispatcher.dispatch_once(
            runtime.store, token, verified_owner_id=42, send=client.send_saved_message,
            verify=client.verify_saved_message, clock=lambda: NOW, stop=stop,
        )
        assert paused.state == "unknown"
    result = await dispatcher.dispatch_once(
        runtime.store,
        token,
        verified_owner_id=42,
        send=client.send_saved_message,
        verify=client.verify_saved_message,
        clock=lambda: NOW + timedelta(seconds=1),
        stop=stop,
    )
    assert result.state == "succeeded" and result.telegram_sent_at == NOW
    stored = await runtime.store.status(operation.operation_id, principal=runtime.principal)
    assert stored.receipt_ref == pending.receipt_ref and stored.telegram_sent_at == NOW
    assert len(client.sends) == len(fence.reservations) == 1
    await runtime.store.release_disconnected_owner(token)


def _delay_after(monkeypatch, obj, method, seconds):
    """Advance the store's monotonic clock only after the selected await returns."""
    from app.personal_telegram import command_store

    original = getattr(obj, method)
    elapsed = 0

    async def delayed(*args, **kwargs):
        nonlocal elapsed
        result = await original(*args, **kwargs)
        elapsed = seconds * 1_000_000_000
        return result

    monkeypatch.setattr(command_store, "monotonic_ns", lambda: elapsed)
    monkeypatch.setattr(obj, method, delayed)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stage", ["acquire", "check", "renew", "renew_flush", "claim", "dispatch", "finish", "flush"]
)
async def test_elapsed_lease_wait_rolls_back_without_reopening_work(runtime, monkeypatch, stage):
    from sqlalchemy.ext.asyncio import AsyncSession

    store = runtime.store
    operation = await enqueue(runtime, "lease-wait")
    if stage == "acquire":
        _delay_after(monkeypatch, store, "_binding", 30)
        with pytest.raises(CommandRuntimeError, match="session_ownership_lost"):
            await store.acquire_owner(now=NOW, ttl=TTL)
        async with runtime.sessions() as session:
            row = await session.get(RuntimeBindingRow, runtime.scope.binding_id)
            assert row.lease_owner is None and row.lease_generation == 0
        return
    token = await store.acquire_owner(now=NOW, ttl=TTL)
    await store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    command = None if stage == "claim" else await store.claim(token, now=NOW)
    if stage in {"renew_flush", "flush"}:
        _delay_after(monkeypatch, AsyncSession, "flush", 29)
    elif stage in {"claim", "dispatch"}:
        _delay_after(monkeypatch, runtime.grants, "for_operation", 29)
    else:
        _delay_after(monkeypatch, store, "_operation" if stage == "finish" else "_binding", 29)
    now = NOW + timedelta(seconds=1)
    with pytest.raises(CommandRuntimeError, match="session_ownership_lost"):
        if stage == "check":
            await store.check_owner(token, now=now)
        elif stage in {"renew", "renew_flush"}:
            await store.renew_owner(token, now=now, ttl=TTL, health="paused")
        elif stage == "claim":
            await store.claim(token, now=now)
        elif stage == "dispatch":
            await store.require_dispatch(command, token, now=now)
        else:
            await store.finish(command, token, state="succeeded", now=now, receipt_ref="ack")
    async with runtime.sessions() as session:
        binding = await session.get(RuntimeBindingRow, runtime.scope.binding_id)
        assert binding.lease_expires_at.replace(tzinfo=UTC) == NOW + TTL
        assert binding.health_state == "ready"
        row = await session.get(RuntimeOperationRow, operation.operation_id)
        assert row.state == ("queued" if stage == "claim" else "running")
        assert row.receipt_ref is None
        attempts = (await session.scalars(select(RuntimeAttemptRow))).all()
        assert [a.state for a in attempts] == ([] if stage == "claim" else ["unknown"])
    await store.release_disconnected_owner(token)
    status = await store.status(operation.operation_id, principal=runtime.principal)
    assert status.state == ("queued" if stage == "claim" else "unknown")


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["valid", "claim", "dispatch", "confirm"])
async def test_elapsed_wait_honors_permit_and_readback_deadlines(runtime, monkeypatch, stage):
    from sqlalchemy.ext.asyncio import AsyncSession

    operation = await enqueue(runtime, "short-permit", peer=PeerIdentity("self", 42))
    store = runtime.store
    permit = OperationPermit(
        approval_ref="synthetic-approval", source_revision="a" * 40,
        text_sha256=hashlib.sha256(b"synthetic").hexdigest(),
        expires_at=NOW + timedelta(seconds=2),
    )
    await store.install_permit(operation.operation_id, permit=permit, now=NOW)
    token = await store.acquire_owner(now=NOW, ttl=TTL)
    await store.renew_owner(token, now=NOW, ttl=TTL, health="ready", verified=True)
    if stage == "claim":
        _delay_after(monkeypatch, AsyncSession, "flush", 2)
        with pytest.raises(CommandRuntimeError, match="command_permit_inactive"):
            await store.claim(token, now=NOW, operation_id=operation.operation_id, permit=permit)
        async with runtime.sessions() as session:
            assert (await session.scalars(select(RuntimeAttemptRow))).all() == []
        return
    command = await store.claim(token, now=NOW, operation_id=operation.operation_id, permit=permit)
    if stage == "confirm":
        await store.finish(
            command, token, state="unknown", now=NOW, receipt_ref="telegram_123",
            error_code="saved_message_readback_pending",
        )
        _delay_after(monkeypatch, store, "_operation", 30)
        with pytest.raises(CommandRuntimeError, match="session_ownership_lost"):
            await store.confirm_saved_readback(
                operation.operation_id, token, permit=permit,
                receipt_ref="telegram_123", message_date=NOW, now=NOW,
            )
        status = await store.status(operation.operation_id, principal=runtime.principal)
        assert status.state == "unknown" and status.receipt_ref == "telegram_123"
        return
    _delay_after(monkeypatch, runtime.grants, "for_operation", 1 if stage == "valid" else 2)
    if stage == "valid":
        assert await store.require_dispatch(command, token, now=NOW) == permit.expires_at
    else:
        with pytest.raises(CommandRuntimeError, match="command_permit_inactive"):
            await store.require_dispatch(command, token, now=NOW)


def test_interactive_ru_deadlines_exclude_mutations_and_short_bridges():
    from app.personal_telegram import mtproto_contract as mt
    from app.personal_telegram import product_bridge as bridge

    for name in mt.READS:
        assert bridge._interactive_read(mt.PATH, name)
    for name in mt.WRITES:
        assert not bridge._interactive_read(mt.PATH, name)
    for path in (bridge.DIALOGS_PATH, bridge.GROUP_DIRECTORY_PATH, bridge.HISTORY_PATH):
        assert bridge._interactive_read(path, "messages")
    for path in (bridge.TEXT_PATH, bridge.OWNER_MEDIA_PATH, bridge.GROUP_BRIDGE_PATH, "/"):
        assert not bridge._interactive_read(path, "messages")


def production_reader(runtime, client):
    raw = worker(runtime, client)
    assert raw.interactive_reader() is raw
    raw.startup_timeout = 7
    raw.disconnect_timeout = 3
    return raw


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "expected"), [(None, 7), (24, 24), (90, 27)])
async def test_ru_interactive_read_has_fresh_bounded_budget(runtime, monkeypatch, limit, expected):
    client = FakeClient(asyncio.Event())
    raw = production_reader(runtime, client)
    reader = raw.interactive_reader()
    assert reader._on_demand_lock is raw._on_demand_lock
    assert raw._read_connect_timeout is None and raw.startup_timeout == 7
    assert reader.ttl == raw.ttl and reader._read_connect_timeout == 12
    deadlines = []
    timeout = asyncio.timeout

    def trace(seconds):
        timer = timeout(seconds)
        if seconds == 12:
            deadlines.append(timer)
        return timer

    async def read(current):
        assert current is client and current.is_connected()
        assert len(deadlines) == 1
        left = deadlines[0].when() - asyncio.get_running_loop().time()
        assert expected - 1 < left <= expected
        return "ok"

    monkeypatch.setattr(asyncio, "timeout", trace)
    assert await reader._run_read(read, operation_timeout=limit) == "ok"
    assert client.connect_count == 1 and not client.is_connected()
    raw.shared_mode = True
    assert raw.interactive_reader() is raw


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["connect_verified", "operation"])
async def test_ru_interactive_timeout_is_private_and_never_replayed(runtime, caplog, phase):
    client = FakeClient(asyncio.Event())
    reader = production_reader(runtime, client).interactive_reader()
    calls = []

    async def fail(*args):
        calls.append(phase)
        raise TimeoutError("synthetic-private-input")

    if phase == "connect_verified":
        client.is_user_authorized = fail
    with pytest.raises(CommandRuntimeError, match="saved_messages_read_unavailable"):
        await reader._run_read(fail)
    assert calls == [phase] and client.connect_count == 1
    assert not client.is_connected() and not reader._on_demand_lock.locked()
    assert f"ru_read_phase={phase} reason=timeout" in caplog.text
    assert "synthetic-private-input" not in caplog.text
    token = await runtime.store.acquire_owner(now=NOW, ttl=TTL)
    await runtime.store.release_disconnected_owner(token)


@pytest.mark.anyio
async def test_ru_interactive_read_still_refuses_wrong_owner(runtime, caplog):
    client = FakeClient(asyncio.Event(), owner=43)
    reader = production_reader(runtime, client).interactive_reader()

    async def forbidden(current):
        pytest.fail("operation before identity check")

    with pytest.raises(CommandRuntimeError, match="ru_session_owner_mismatch"):
        await reader._run_read(forbidden)
    assert not client.is_connected()
    assert "ru_read_phase" not in caplog.text
