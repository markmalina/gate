"""Durable RU session/ownership and operation journal, with short transactions.

These additive tables are intentionally isolated from the production Alembic
head until the reviewed custody/migration operation is available. No automatic
create_all, migration, credentials import or Telegram effect occurs here.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, aliased, mapped_column

from app.core.mcp_security import Principal
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import (
    RU_TEXT_CAPABILITY,
    CommandDelegation,
    CommandRuntimeError,
    PeerIdentity,
    RuCommandScope,
    command_fingerprint,
    personal_client_namespace,
    require_request_key,
)
from app.personal_telegram.session_persistence import EncryptedSessionRecord, SessionCipher

if TYPE_CHECKING:
    from app.personal_telegram.grant_registry import SqlGrantRegistry


class PersonalRuntimeBase(DeclarativeBase):
    """Schema for the RU command journal and its installation-scoped permissions."""


class RuntimeBindingRow(PersonalRuntimeBase):
    __tablename__ = "personal_command_bindings"
    __table_args__ = (
        CheckConstraint(
            f"account_id = '{TELEGRAM_MARK_RU_ACCOUNT_ID}'", name="ck_personal_command_ru_only"
        ),
        UniqueConstraint("workspace", "account_id", name="uq_personal_command_workspace_ru"),
        CheckConstraint(
            "custody_state <> 'synthetic' OR (length(ciphertext) = 0 AND lease_owner IS NULL)",
            name="ck_personal_command_synthetic_binding",
        ),
        CheckConstraint(
            "revision >= 0 AND session_generation > 0 AND lease_generation >= 0",
            name="ck_personal_command_generations",
        ),
        CheckConstraint(
            "custody_state IN ('prepared','transition','revoked','synthetic')",
            name="ck_personal_command_custody_state",
        ),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workspace: Mapped[str] = mapped_column(String(128))
    account_id: Mapped[str] = mapped_column(String(36))
    owner_subject: Mapped[str] = mapped_column(String(256))
    session_generation: Mapped[int] = mapped_column(Integer)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    revision: Mapped[int] = mapped_column(Integer)
    key_version: Mapped[str] = mapped_column(String(64))
    custody_state: Mapped[str] = mapped_column(String(32))
    lease_owner: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    lease_generation: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    health_state: Mapped[str] = mapped_column(String(32), default="disconnected")
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verified_generation: Mapped[int | None] = mapped_column(Integer)


class RuntimeOperationRow(PersonalRuntimeBase):
    __tablename__ = "personal_command_operations"
    __table_args__ = (
        Index("ix_personal_command_peer_state", "binding_id", "peer_key", "state"),
        Index("ix_personal_command_queue", "binding_id", "state", "available_at", "created_at"),
        UniqueConstraint(
            "binding_id",
            "owner_subject",
            "client_namespace",
            "request_key",
            name="uq_personal_command_intent",
        ),
        UniqueConstraint(
            "binding_id",
            "permit_approval_ref",
            name="uq_personal_command_s3_permit_approval",
        ),
        CheckConstraint(
            "state IN ('prepared','queued','running','succeeded','rejected',"
            "'cancelled','expired','unknown')",
            name="ck_personal_command_state",
        ),
        CheckConstraint(
            "(permit_approval_ref IS NULL AND permit_source_revision IS NULL "
            "AND permit_text_sha256 IS NULL AND permit_expires_at IS NULL) OR "
            "(permit_approval_ref IS NOT NULL AND permit_source_revision IS NOT NULL "
            "AND permit_text_sha256 IS NOT NULL AND permit_expires_at IS NOT NULL "
            "AND length(permit_approval_ref) BETWEEN 1 AND 128 "
            "AND length(permit_source_revision) = 40 "
            "AND length(permit_text_sha256) = 64)",
            name="ck_personal_command_s3_permit_bundle",
        ),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    binding_id: Mapped[UUID] = mapped_column(ForeignKey(RuntimeBindingRow.id), index=True)
    owner_subject: Mapped[str] = mapped_column(String(256))
    client_namespace: Mapped[str] = mapped_column(String(128))
    request_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    capability: Mapped[str] = mapped_column(String(64))
    peer_key: Mapped[str] = mapped_column(String(64))
    payload_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    delegation_id: Mapped[UUID] = mapped_column(Uuid)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    state: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receipt_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    telegram_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    attempt_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    permit_approval_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    permit_source_revision: Mapped[str | None] = mapped_column(String(40), nullable=True)
    permit_text_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    permit_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RuntimeAttemptRow(PersonalRuntimeBase):
    __tablename__ = "personal_command_attempts"
    __table_args__ = (UniqueConstraint("operation_id", name="uq_personal_command_one_attempt"),)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(ForeignKey(RuntimeOperationRow.id))
    lease_owner: Mapped[UUID] = mapped_column(Uuid)
    lease_generation: Mapped[int] = mapped_column(Integer)
    random_id: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


@dataclass(frozen=True, slots=True)
class LeaseToken:
    owner: UUID
    generation: int


@dataclass(frozen=True, slots=True)
class OperationStatus:
    operation_id: UUID
    state: str
    receipt_ref: str | None
    error_code: str | None
    replay: bool = False
    telegram_sent_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class OperationPermit:
    approval_ref: str
    source_revision: str
    text_sha256: str
    expires_at: datetime

    def __post_init__(self) -> None:
        if (
            not isinstance(self.approval_ref, str)
            or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", self.approval_ref) is None
            or not isinstance(self.source_revision, str)
            or re.fullmatch(r"[a-f0-9]{40}", self.source_revision) is None
            or not isinstance(self.text_sha256, str)
            or re.fullmatch(r"[a-f0-9]{64}", self.text_sha256) is None
            or not isinstance(self.expires_at, datetime)
            or self.expires_at.utcoffset() is None
        ):
            raise CommandRuntimeError("command_permit_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class ClaimedCommand:
    operation_id: UUID
    attempt_id: UUID
    capability: str
    peer_key: str
    random_id: int
    payload: dict[str, Any]
    delegation_id: UUID
    client_namespace: str
    expires_at: datetime
    permit: OperationPermit | None


class PayloadScope(Protocol):
    @property
    def binding_id(self) -> UUID: ...


class CommandPayloadCipher:
    def __init__(self, key: bytes) -> None:
        self._fernet = Fernet(key)

    def seal(self, scope: PayloadScope, operation_id: UUID, payload: dict[str, Any]) -> bytes:
        return self._fernet.encrypt(
            json.dumps(
                {
                    "schema": "gate.personal-command-payload/v1",
                    "binding": str(scope.binding_id),
                    "operation": str(operation_id),
                    "payload": payload,
                },
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            ).encode()
        )

    def unseal(
        self, scope: PayloadScope, operation_id: UUID, ciphertext: bytes
    ) -> dict[str, Any]:
        try:
            data = json.loads(self._fernet.decrypt(ciphertext))
            if (
                data.get("schema") != "gate.personal-command-payload/v1"
                or data.get("binding") != str(scope.binding_id)
                or data.get("operation") != str(operation_id)
                or not isinstance(data.get("payload"), dict)
            ):
                raise ValueError
            return dict(data["payload"])
        except (InvalidToken, ValueError, TypeError, UnicodeError, AttributeError):
            raise CommandRuntimeError("command_payload_unavailable") from None


class SqlCommandStore:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        scope: RuCommandScope,
        payload_cipher: CommandPayloadCipher,
        grants: SqlGrantRegistry | None = None,
    ) -> None:
        scope.validate()
        self.sessions = sessions
        self.scope = scope
        self._cipher = payload_cipher
        self.expected_session_generation: int | None = None
        if grants is not None and (grants.scope != scope or grants.sessions is not sessions):
            raise CommandRuntimeError("delegation_scope_mismatch")
        self.grants = grants

    def _grants(self) -> SqlGrantRegistry:
        if self.grants is None:
            raise CommandRuntimeError("delegation_registry_unbound")
        return self.grants

    def _principal(self, principal: Principal, required_scope: str) -> str:
        if (
            principal.subject != self.scope.owner_subject
            or principal.auth_method != "oauth2"
            or principal.access_scope.workspace_id != self.scope.workspace
            or self.scope.account_id not in principal.access_scope.account_ids
            or required_scope not in principal.scopes
        ):
            raise CommandRuntimeError("ru_scope_denied")
        return personal_client_namespace(principal)

    def _operation_principal(
        self, row: RuntimeOperationRow, principal: Principal, scope: str
    ) -> None:
        if row.client_namespace != self._principal(principal, scope):
            raise CommandRuntimeError("client_scope_denied")

    async def _binding(self, session: AsyncSession) -> RuntimeBindingRow:
        row = await session.scalar(
            select(RuntimeBindingRow)
            .where(
                RuntimeBindingRow.id == self.scope.binding_id,
                RuntimeBindingRow.account_id == str(self.scope.account_id),
                RuntimeBindingRow.workspace == self.scope.workspace,
                RuntimeBindingRow.owner_subject == self.scope.owner_subject,
            )
            .with_for_update()
        )
        if row is None:
            raise CommandRuntimeError("ru_binding_not_found")
        return row

    async def load(self, scope: RuCommandScope) -> EncryptedSessionRecord:
        if scope != self.scope:
            raise CommandRuntimeError("ru_scope_denied")
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            return EncryptedSessionRecord(
                row.ciphertext,
                row.revision,
                row.key_version,
                row.custody_state,
                row.session_generation,
            )

    async def require_recovery_ready(
        self, expected_generation: int, *, cipher: SessionCipher,
    ) -> None:
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            self._require_disconnected_binding(row)
            if row.session_generation != expected_generation:
                raise CommandRuntimeError("ru_recovery_generation_conflict")
            self._open_current_session(row, cipher)

    @staticmethod
    def _require_disconnected_binding(row: RuntimeBindingRow) -> None:
        if row.lease_owner is not None:
            raise CommandRuntimeError("session_owner_unavailable")
        if row.custody_state not in {"prepared", "transition"}:
            raise CommandRuntimeError("ru_recovery_binding_unavailable")

    def _open_current_session(self, row: RuntimeBindingRow, cipher: SessionCipher) -> str:
        if row.key_version != cipher.key_version:
            raise CommandRuntimeError("session_key_version_invalid")
        return cipher.unseal(
            self.scope, ciphertext=row.ciphertext, generation=row.session_generation,
        )

    async def recovery_activated(
        self, *, cipher: SessionCipher, session_value: str, expected_generation: int,
    ) -> bool:
        """Read back the committed replacement without retrying the mutation."""
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            self._require_disconnected_binding(row)
            if row.session_generation == expected_generation:
                return False
            if row.session_generation != expected_generation + 1 or row.custody_state != "prepared":
                raise CommandRuntimeError("ru_recovery_generation_conflict")
            current = self._open_current_session(row, cipher)
            if not secrets.compare_digest(current.encode(), session_value.encode()):
                raise CommandRuntimeError("ru_recovery_generation_conflict")
            return True

    async def replace_disconnected_session(
        self, *, cipher: SessionCipher, session_value: str, expected_generation: int,
    ) -> int:
        """Replace only the credential. The binding and journal keep their identity."""
        if not 1 <= expected_generation < 2**31 - 1 or not session_value:
            raise CommandRuntimeError("ru_recovery_candidate_invalid")
        generation = expected_generation + 1
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            self._require_disconnected_binding(row)
            current = self._open_current_session(row, cipher)
            same_session = secrets.compare_digest(current.encode(), session_value.encode())
            if row.session_generation == generation and row.custody_state == "prepared":
                if same_session:
                    return generation
                raise CommandRuntimeError("ru_recovery_generation_conflict")
            if row.session_generation != expected_generation:
                raise CommandRuntimeError("ru_recovery_generation_conflict")
            if same_session:
                raise CommandRuntimeError("ru_recovery_candidate_unchanged")
            ciphertext = cipher.seal(self.scope, session=session_value, generation=generation)
            updated = await session.scalar(
                update(RuntimeBindingRow)
                .where(
                    RuntimeBindingRow.id == row.id,
                    RuntimeBindingRow.lease_owner.is_(None),
                    RuntimeBindingRow.revision == row.revision,
                    RuntimeBindingRow.session_generation == expected_generation,
                )
                .values(
                    ciphertext=ciphertext,
                    session_generation=generation,
                    revision=RuntimeBindingRow.revision + 1,
                    custody_state="prepared",
                    health_state="disconnected",
                    lease_expires_at=None,
                    last_verified_at=None,
                    last_verified_generation=None,
                )
                .returning(RuntimeBindingRow.session_generation)
            )
            if updated != generation:
                raise CommandRuntimeError("ru_recovery_generation_conflict")
        return generation

    async def compare_and_swap(
        self,
        scope: RuCommandScope,
        *,
        expected_revision: int,
        ciphertext: bytes,
        key_version: str,
        state: str,
    ) -> int:
        if scope != self.scope or state not in {"prepared", "transition"}:
            raise CommandRuntimeError("session_scope_denied")
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            if row.revision != expected_revision or row.custody_state in {"revoked", "synthetic"}:
                raise CommandRuntimeError("session_revision_conflict")
            revision = await session.scalar(
                update(RuntimeBindingRow)
                .where(
                    RuntimeBindingRow.id == row.id,
                    RuntimeBindingRow.revision == expected_revision,
                    RuntimeBindingRow.custody_state.not_in(("revoked", "synthetic")),
                )
                .values(
                    ciphertext=ciphertext,
                    key_version=key_version,
                    custody_state=state,
                    revision=expected_revision + 1,
                )
                .returning(RuntimeBindingRow.revision)
            )
            if not isinstance(revision, int):
                raise CommandRuntimeError("session_revision_conflict")
            return revision

    async def acquire_owner(self, *, now: datetime, ttl: timedelta) -> LeaseToken:
        _require_clock(now, ttl)
        started = monotonic_ns()
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            # Expiry is not proof that the old TCP owner has stopped.
            if row.lease_owner is not None or row.custody_state != "prepared":
                raise CommandRuntimeError("session_owner_unavailable")
            if (
                self.expected_session_generation is not None
                and row.session_generation != self.expected_session_generation
            ):
                raise CommandRuntimeError("ru_recovery_generation_conflict")
            owner = uuid4()
            generation = await session.scalar(
                update(RuntimeBindingRow)
                .where(
                    RuntimeBindingRow.id == row.id,
                    RuntimeBindingRow.lease_owner.is_(None),
                    RuntimeBindingRow.custody_state == "prepared",
                    RuntimeBindingRow.session_generation == row.session_generation,
                )
                .values(
                    lease_owner=owner,
                    lease_generation=RuntimeBindingRow.lease_generation + 1,
                    lease_expires_at=now + ttl,
                    health_state="connecting",
                )
                .returning(RuntimeBindingRow.lease_generation)
            )
            if generation is None:
                raise CommandRuntimeError("session_owner_unavailable")
            if _after_wait(now, started) >= now + ttl:
                raise CommandRuntimeError("session_ownership_lost")
            return LeaseToken(owner, generation)

    @staticmethod
    def _require_owner(row: RuntimeBindingRow, token: LeaseToken, now: datetime) -> None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise CommandRuntimeError("lease_clock_invalid")
        if (
            row.lease_owner != token.owner
            or row.lease_generation != token.generation
            or row.lease_expires_at is None
            or _utc(row.lease_expires_at) <= now
            or row.custody_state == "revoked"
        ):
            raise CommandRuntimeError("session_ownership_lost")

    @asynccontextmanager
    async def _owned(
        self, token: LeaseToken, now: datetime
    ) -> AsyncIterator[tuple[AsyncSession, RuntimeBindingRow, Callable[[], datetime]]]:
        """Do not let lock waits or a renewal carry a transaction past its original lease."""
        started = monotonic_ns()
        async with self.sessions.begin() as session:
            binding = await self._binding(session)
            prior = binding.lease_expires_at

            def checked_at() -> datetime:
                current = _after_wait(now, started)
                self._require_owner(binding, token, current)
                if prior is None or _utc(prior) <= current:
                    raise CommandRuntimeError("session_ownership_lost")
                return current

            checked_at()
            yield session, binding, checked_at
            # A blocked write must still be reversible when the lease is checked.
            if session.new or session.dirty:
                await session.flush()
            checked_at()

    async def renew_owner(
        self,
        token: LeaseToken,
        *,
        now: datetime,
        ttl: timedelta,
        health: str,
        verified: bool = False,
    ) -> None:
        _require_clock(now, ttl)
        if health not in {"connecting", "ready", "paused", "draining"} or (
            verified and health != "ready"
        ):
            raise CommandRuntimeError("health_state_invalid")
        async with self._owned(token, now) as (_, row, _):
            if health == "ready" and row.custody_state != "prepared":
                raise CommandRuntimeError("session_transition_not_ready")
            row.lease_expires_at = now + ttl
            row.health_state = health
            if verified:
                row.last_verified_at = now
                row.last_verified_generation = token.generation

    async def check_owner(self, token: LeaseToken, *, now: datetime) -> None:
        async with self._owned(token, now):
            pass

    async def release_disconnected_owner(self, token: LeaseToken) -> None:
        """Trusted worker calls ONLY after disconnect completed successfully."""
        async with self.sessions.begin() as session:
            row = await self._binding(session)
            if row.lease_owner != token.owner or row.lease_generation != token.generation:
                raise CommandRuntimeError("session_ownership_lost")
            row.lease_owner = None
            row.lease_expires_at = None
            row.health_state = "disconnected"
            # A dead owner cannot prove what dispatched requests did.
            active = (
                await session.scalars(
                    select(RuntimeOperationRow).where(
                        RuntimeOperationRow.binding_id == self.scope.binding_id,
                        RuntimeOperationRow.state == "running",
                        # The text journal owns its dispatch checkpoint and recovery.
                        RuntimeOperationRow.capability != RU_TEXT_CAPABILITY,
                    )
                )
            ).all()
            for operation in active:
                operation.state = "unknown"
                operation.error_code = "owner_stopped_after_dispatch"

    async def prepare(
        self,
        *,
        principal: Principal,
        delegation: CommandDelegation,
        capability: str,
        peer: PeerIdentity,
        request_key: str,
        payload: dict[str, Any],
        now: datetime,
    ) -> OperationStatus:
        if delegation.scope != self.scope or not delegation.client_namespace:
            raise CommandRuntimeError("delegation_scope_mismatch")
        delegation.admit(principal=principal, capability=capability, peer=peer, now=now)
        require_request_key(request_key)
        fingerprint = command_fingerprint(
            scope=self.scope,
            namespace=delegation.client_namespace,
            capability=capability,
            peer=peer,
            payload=payload,
            delegation_id=delegation.delegation_id,
        )
        try:
            async with self.sessions.begin() as session:
                await self._binding(session)
                approved = await self._grants().require(
                    session,
                    principal=principal,
                    delegation_id=delegation.delegation_id,
                    capability=capability,
                    peer=peer,
                    now=now,
                )
                if approved != delegation:
                    raise CommandRuntimeError("delegation_policy_conflict")
                row = await session.scalar(
                    select(RuntimeOperationRow).where(
                        RuntimeOperationRow.binding_id == self.scope.binding_id,
                        RuntimeOperationRow.owner_subject == principal.subject,
                        RuntimeOperationRow.client_namespace == delegation.client_namespace,
                        RuntimeOperationRow.request_key == request_key,
                    )
                )
                if row is not None:
                    return _replay(row, fingerprint)
                operation_id = uuid4()
                row = RuntimeOperationRow(
                    id=operation_id,
                    binding_id=self.scope.binding_id,
                    owner_subject=principal.subject,
                    client_namespace=delegation.client_namespace,
                    request_key=request_key,
                    fingerprint=fingerprint,
                    capability=capability,
                    peer_key=peer.key,
                    payload_ciphertext=self._cipher.seal(
                        self.scope,
                        operation_id,
                        payload,
                    ),
                    delegation_id=delegation.delegation_id,
                    expires_at=delegation.expires_at,
                    created_at=now,
                    available_at=now,
                    state="prepared",
                )
                session.add(row)
                await session.flush()
                return _status(row)
        except IntegrityError:
            async with self.sessions.begin() as session:
                await self._binding(session)
                approved = await self._grants().require(
                    session,
                    principal=principal,
                    delegation_id=delegation.delegation_id,
                    capability=capability,
                    peer=peer,
                    now=now,
                )
                if approved != delegation:
                    raise CommandRuntimeError("delegation_policy_conflict") from None
                row = await session.scalar(
                    select(RuntimeOperationRow).where(
                        RuntimeOperationRow.binding_id == self.scope.binding_id,
                        RuntimeOperationRow.owner_subject == principal.subject,
                        RuntimeOperationRow.client_namespace == delegation.client_namespace,
                        RuntimeOperationRow.request_key == request_key,
                    )
                )
                if row is None:
                    raise CommandRuntimeError("command_store_conflict") from None
                return _replay(row, fingerprint)

    async def _operation(self, session: AsyncSession, operation_id: UUID) -> RuntimeOperationRow:
        await self._binding(session)
        row = await session.scalar(
            select(RuntimeOperationRow)
            .where(
                RuntimeOperationRow.id == operation_id,
                RuntimeOperationRow.binding_id == self.scope.binding_id,
                RuntimeOperationRow.owner_subject == self.scope.owner_subject,
            )
            .with_for_update()
        )
        if row is None:
            raise CommandRuntimeError("command_not_found")
        return row

    async def execute(
        self,
        operation_id: UUID,
        *,
        principal: Principal,
        delegation: CommandDelegation | None = None,
        now: datetime,
    ) -> OperationStatus:
        async with self.sessions.begin() as session:
            row = await self._operation(session, operation_id)
            peer_type, provider_id = row.peer_key.split(":")
            self._operation_principal(row, principal, f"gate:personal:{row.capability}")
            peer = PeerIdentity(peer_type, int(provider_id))
            approved = await self._grants().require(
                session,
                principal=principal,
                delegation_id=row.delegation_id,
                capability=row.capability,
                peer=peer,
                now=now,
            )
            if delegation is None:
                delegation = approved
            if delegation.scope != self.scope or delegation.delegation_id != row.delegation_id:
                raise CommandRuntimeError("delegation_scope_mismatch")
            delegation.admit(
                principal=principal,
                capability=row.capability,
                peer=PeerIdentity(peer_type, int(provider_id)),
                now=now,
            )
            if delegation != approved:
                raise CommandRuntimeError("delegation_policy_conflict")
            if _utc(row.expires_at) <= now:
                raise CommandRuntimeError("command_expired")
            if row.state == "prepared":
                row.state = "queued"
            return _status(row)

    async def status(
        self,
        operation_id: UUID,
        *,
        principal: Principal,
        required_scope: str = "gate:personal:jobs:read",
    ) -> OperationStatus:
        async with self.sessions.begin() as session:
            row = await self._operation(session, operation_id)
            self._operation_principal(row, principal, required_scope)
            return _status(row)

    async def cancel(
        self, operation_id: UUID, *, principal: Principal, now: datetime
    ) -> OperationStatus:
        if now.tzinfo is None:
            raise CommandRuntimeError("timezone_required")
        async with self.sessions.begin() as session:
            row = await self._operation(session, operation_id)
            self._operation_principal(row, principal, "gate:personal:jobs:cancel")
            if row.state in {"prepared", "queued"}:
                row.state = "cancelled"
            elif row.state == "running":
                # Cancellation cannot retract an already dispatched RPC.
                row.state = "unknown"
                row.error_code = "cancelled_after_dispatch"
            return _status(row)

    async def install_permit(
        self,
        operation_id: UUID,
        *,
        permit: OperationPermit,
        now: datetime,
    ) -> datetime:
        """Persist one immutable operator permit before the session/provider path."""
        if now.tzinfo is None:
            raise CommandRuntimeError("timezone_required")
        try:
            async with self.sessions.begin() as session:
                row = await self._operation(session, operation_id)
                existing = _operation_permit(row)
                if existing is not None:
                    if existing != permit:
                        raise CommandRuntimeError("command_permit_conflict")
                    return existing.expires_at
                if row.state != "queued" or _utc(row.expires_at) <= now:
                    raise CommandRuntimeError("command_permit_operation_inactive")
                payload = self._cipher.unseal(self.scope, row.id, row.payload_ciphertext)
                message = payload.get("text")
                if (
                    row.capability != "send_text"
                    or set(payload) != {"text"}
                    or not isinstance(message, str)
                    or hashlib.sha256(message.encode()).hexdigest() != permit.text_sha256
                ):
                    raise CommandRuntimeError("command_permit_text_mismatch")
                peer_type, provider_id = row.peer_key.split(":")
                grant = await self._grants().for_operation(
                    session,
                    owner_subject=row.owner_subject,
                    client_namespace=row.client_namespace,
                    delegation_id=row.delegation_id,
                    capability=row.capability,
                    peer=PeerIdentity(peer_type, int(provider_id)),
                    now=now,
                    approval_ref=permit.approval_ref,
                )
                if not now < permit.expires_at <= min(_utc(row.expires_at), grant.expires_at):
                    raise CommandRuntimeError("command_permit_window_invalid")
                if any(
                    value is not None
                    for value in (
                        row.permit_approval_ref,
                        row.permit_source_revision,
                        row.permit_text_sha256,
                        row.permit_expires_at,
                    )
                ):
                    raise CommandRuntimeError("command_permit_conflict")
                row.permit_approval_ref = permit.approval_ref
                row.permit_source_revision = permit.source_revision
                row.permit_text_sha256 = permit.text_sha256
                row.permit_expires_at = permit.expires_at
                await session.flush()
                return permit.expires_at
        except IntegrityError:
            raise CommandRuntimeError("command_permit_conflict") from None

    async def claim(
        self,
        token: LeaseToken,
        *,
        now: datetime,
        operation_id: UUID | None = None,
        permit: OperationPermit | None = None,
    ) -> ClaimedCommand | None:
        """Reserve durably, NOT authorize dispatch. V2 fresh grant/guard is mandatory."""
        if permit is not None and operation_id is None:
            raise CommandRuntimeError("command_permit_operation_required")
        async with self._owned(token, now) as (session, binding, checked_at):
            if binding.health_state != "ready":
                raise CommandRuntimeError("runtime_not_ready")
            quarantine = aliased(RuntimeOperationRow)
            blocked_peer = (
                select(quarantine.id)
                .where(
                    quarantine.binding_id == RuntimeOperationRow.binding_id,
                    quarantine.peer_key == RuntimeOperationRow.peer_key,
                    quarantine.state.in_(("running", "unknown")),
                )
                .exists()
            )
            queued = (
                select(RuntimeOperationRow)
                .where(
                    RuntimeOperationRow.binding_id == self.scope.binding_id,
                    RuntimeOperationRow.state == "queued",
                    RuntimeOperationRow.available_at <= now,
                    ~blocked_peer,
                )
                .order_by(RuntimeOperationRow.created_at, RuntimeOperationRow.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if operation_id is not None:
                queued = queued.where(RuntimeOperationRow.id == operation_id)
            if permit is None:
                queued = queued.where(RuntimeOperationRow.permit_approval_ref.is_(None))
            row = await session.scalar(queued)
            if row is None:
                return None
            current = checked_at()
            if _utc(row.expires_at) <= current:
                row.state = "expired"
                return None
            stored_permit = _operation_permit(row)
            if stored_permit != permit:
                raise CommandRuntimeError("command_permit_conflict")
            if stored_permit is not None and stored_permit.expires_at <= current:
                raise CommandRuntimeError("command_permit_inactive")
            peer_type, provider_id = row.peer_key.split(":")
            try:
                grant = await self._grants().for_operation(
                    session,
                    owner_subject=row.owner_subject,
                    client_namespace=row.client_namespace,
                    delegation_id=row.delegation_id,
                    capability=row.capability,
                    peer=PeerIdentity(peer_type, int(provider_id)),
                    now=current,
                    approval_ref=stored_permit.approval_ref if stored_permit else None,
                )
            except CommandRuntimeError as exc:
                row.state = "rejected"
                row.error_code = str(exc)
                return None
            # UNKNOWN quarantines only this typed peer, not unrelated chats.
            payload = self._cipher.unseal(self.scope, row.id, row.payload_ciphertext)
            attempt_id = uuid4()
            random_id = int.from_bytes(hashlib.sha256(row.id.bytes).digest()[:8], "big")
            random_id = (random_id & ((1 << 63) - 1)) or 1
            session.add(
                RuntimeAttemptRow(
                    id=attempt_id,
                    operation_id=row.id,
                    lease_owner=token.owner,
                    lease_generation=token.generation,
                    random_id=str(random_id),
                    state="unknown",
                    started_at=now,
                )
            )
            row.state = "running"
            row.attempt_id = attempt_id
            await session.flush()
            _require_active(checked_at(), row, grant, stored_permit)
            # Transaction exits before caller can perform provider I/O.
            return ClaimedCommand(
                row.id,
                attempt_id,
                row.capability,
                row.peer_key,
                random_id,
                payload,
                row.delegation_id,
                row.client_namespace,
                _utc(row.expires_at),
                stored_permit,
            )

    async def require_dispatch(
        self,
        command: ClaimedCommand,
        token: LeaseToken,
        *,
        now: datetime,
    ) -> datetime:
        """Recheck the reservation and return the earliest durable I/O deadline."""
        async with self._owned(token, now) as (session, binding, checked_at):
            if (
                binding.health_state != "ready"
                or binding.last_verified_generation != token.generation
                or binding.lease_expires_at is None
            ):
                raise CommandRuntimeError("runtime_not_ready")
            row = await self._operation(session, command.operation_id)
            attempt = await session.get(RuntimeAttemptRow, command.attempt_id)
            if (
                row.state != "running"
                or row.attempt_id != command.attempt_id
                or attempt is None
                or attempt.operation_id != row.id
                or attempt.state != "unknown"
                or attempt.lease_owner != token.owner
                or attempt.lease_generation != token.generation
                or attempt.random_id != str(command.random_id)
                or row.delegation_id != command.delegation_id
                or row.client_namespace != command.client_namespace
                or row.capability != command.capability
                or row.peer_key != command.peer_key
                or self._cipher.unseal(self.scope, row.id, row.payload_ciphertext)
                != command.payload
                or _operation_permit(row) != command.permit
            ):
                raise CommandRuntimeError("command_dispatch_conflict")
            current = checked_at()
            if _utc(row.expires_at) <= current:
                raise CommandRuntimeError("command_expired")
            peer_kind, provider_id = row.peer_key.split(":")
            grant = await self._grants().for_operation(
                session,
                owner_subject=row.owner_subject,
                client_namespace=row.client_namespace,
                delegation_id=row.delegation_id,
                capability=row.capability,
                peer=PeerIdentity(peer_kind, int(provider_id)),
                now=current,
                approval_ref=command.permit.approval_ref if command.permit else None,
            )
            _require_active(checked_at(), row, grant, command.permit)
            deadlines = [_utc(binding.lease_expires_at), _utc(row.expires_at), grant.expires_at]
            if command.permit is not None:
                deadlines.append(command.permit.expires_at)
            return min(deadlines)

    async def pending_saved_readback(
        self, operation_id: UUID, token: LeaseToken, *, permit: OperationPermit, now: datetime
    ) -> tuple[OperationStatus, str | None] | None:
        async with self._owned(token, now) as (session, _, _):
            row = await self._operation(session, operation_id)
            if row.error_code == "saved_message_readback_pending":
                if row.state != "unknown" or _operation_permit(row) != permit:
                    raise CommandRuntimeError("saved_message_readback_scope_denied")
                payload = self._cipher.unseal(self.scope, row.id, row.payload_ciphertext)
                text = payload.get("text")
                if (
                    not isinstance(text, str)
                    or hashlib.sha256(text.encode()).hexdigest() != permit.text_sha256
                ):
                    raise CommandRuntimeError("saved_message_readback_scope_denied")
                return _status(row), text if _utc(row.available_at) <= now else None
            return None

    async def pause_saved_readback(
        self, operation_id: UUID, token: LeaseToken, *, permit: OperationPermit,
        now: datetime, seconds: int,
    ) -> None:
        async with self._owned(token, now) as (session, _, _):
            row = await self._operation(session, operation_id)
            if (
                row.state == "unknown" and row.error_code == "saved_message_readback_pending"
                and _operation_permit(row) == permit
            ):
                row.available_at = max(_utc(row.available_at), now + timedelta(seconds=seconds))

    async def confirm_saved_readback(
        self,
        operation_id: UUID,
        token: LeaseToken,
        *,
        permit: OperationPermit,
        receipt_ref: str,
        message_date: datetime,
        now: datetime,
    ) -> OperationStatus:
        if message_date.utcoffset() is None:
            raise CommandRuntimeError("timezone_required")
        async with self._owned(token, now) as (session, _, _):
            row = await self._operation(session, operation_id)
            if (
                row.state == "succeeded"
                and row.receipt_ref == receipt_ref
                and row.telegram_sent_at is not None
                and _utc(row.telegram_sent_at) == message_date
                and _operation_permit(row) == permit
            ):
                return _status(row, replay=True)
            if (
                row.state != "unknown"
                or row.error_code != "saved_message_readback_pending"
                or row.receipt_ref != receipt_ref
                or _operation_permit(row) != permit
                or row.attempt_id is None
            ):
                raise CommandRuntimeError("saved_message_readback_scope_denied")
            attempt = await session.get(RuntimeAttemptRow, row.attempt_id)
            if attempt is None or attempt.operation_id != row.id:
                raise CommandRuntimeError("command_attempt_conflict")
            row.state = "succeeded"
            row.error_code = None
            row.telegram_sent_at = message_date
            attempt.state = "succeeded"
            return _status(row)

    async def finish(
        self,
        command: ClaimedCommand,
        token: LeaseToken,
        *,
        state: str,
        now: datetime,
        receipt_ref: str | None = None,
        error_code: str | None = None,
    ) -> OperationStatus:
        if state not in {"succeeded", "rejected", "unknown"}:
            raise CommandRuntimeError("command_outcome_invalid")
        if state == "succeeded" and not receipt_ref:
            raise CommandRuntimeError("command_receipt_required")
        if (
            error_code is not None
            and not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error_code)
            or receipt_ref is not None
            and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", receipt_ref)
        ):
            raise CommandRuntimeError("command_outcome_invalid")
        async with self._owned(token, now) as (session, _, _):
            row = await self._operation(session, command.operation_id)
            attempt = await session.get(RuntimeAttemptRow, command.attempt_id)
            if (
                row.attempt_id != command.attempt_id
                or attempt is None
                or attempt.lease_owner != token.owner
                or attempt.lease_generation != token.generation
                or row.state not in {"running", "unknown"}
            ):
                raise CommandRuntimeError("command_attempt_conflict")
            row.state = state
            row.receipt_ref = receipt_ref
            row.error_code = error_code
            attempt.state = state
            return _status(row)


def _after_wait(now: datetime, started: int) -> datetime:
    # Preserve the caller's clock and persisted timestamps. Round elapsed time up.
    return now + timedelta(microseconds=(monotonic_ns() - started + 999) // 1000)


def _require_active(
    current: datetime,
    row: RuntimeOperationRow,
    grant: CommandDelegation,
    permit: OperationPermit | None,
) -> None:
    if _utc(row.expires_at) <= current:
        raise CommandRuntimeError("command_expired")
    if grant.expires_at <= current:
        raise CommandRuntimeError("delegation_inactive")
    if permit is not None and permit.expires_at <= current:
        raise CommandRuntimeError("command_permit_inactive")


def _require_clock(now: datetime, ttl: timedelta) -> None:
    if now.tzinfo is None or not timedelta(seconds=5) <= ttl <= timedelta(minutes=5):
        raise CommandRuntimeError("lease_clock_invalid")


def _utc(value: datetime) -> datetime:
    # SQLite drops timezone metadata; production PostgreSQL does not.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _status(row: RuntimeOperationRow, *, replay: bool = False) -> OperationStatus:
    return OperationStatus(
        row.id,
        row.state,
        row.receipt_ref,
        row.error_code,
        replay,
        _utc(row.telegram_sent_at) if row.telegram_sent_at is not None else None,
    )


def _operation_permit(row: RuntimeOperationRow) -> OperationPermit | None:
    values = (
        row.permit_approval_ref,
        row.permit_source_revision,
        row.permit_text_sha256,
        row.permit_expires_at,
    )
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise CommandRuntimeError("command_permit_conflict")
    return OperationPermit(
        approval_ref=row.permit_approval_ref,  # type: ignore[arg-type]
        source_revision=row.permit_source_revision,  # type: ignore[arg-type]
        text_sha256=row.permit_text_sha256,  # type: ignore[arg-type]
        expires_at=_utc(row.permit_expires_at),  # type: ignore[arg-type]
    )


def _replay(row: RuntimeOperationRow, fingerprint: str) -> OperationStatus:
    if row.fingerprint != fingerprint:
        raise CommandRuntimeError("request_key_payload_conflict")
    return _status(row, replay=True)
