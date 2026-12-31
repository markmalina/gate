"""Mappings shared by the personal command journal and its transaction steps."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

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
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID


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
