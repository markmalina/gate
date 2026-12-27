"""Reply workflow, delivery attempts and personal send fences."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.dialogs import Conversation, Message
from app.models.identity import DEFAULT_ACCOUNT_ID, DEFAULT_PROJECT_ID


class ReplyTaskStatus(StrEnum):
    """Reply task workflow states."""

    NEEDS_REPLY = "needs_reply"
    REPLIED = "replied"
    DISMISSED = "dismissed"
    SNOOZED = "snoozed"


class ReplyDraftStatus(StrEnum):
    """Reply draft lifecycle states."""

    GENERATED = "generated"
    EDITED = "edited"
    REJECTED = "rejected"
    APPROVED = "approved"


class SendAttemptStatus(StrEnum):
    """Externally visible delivery attempt states."""

    RESERVED = "reserved"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


class ReplyTask(Base):
    """Task representing an inbound message awaiting Mark's reply."""

    __tablename__ = "reply_tasks"
    __table_args__ = (
        UniqueConstraint("trigger_message_id", name="uq_reply_tasks_trigger_message_id"),
        Index("ix_reply_tasks_status_created_at", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id"),
        nullable=False,
        default=lambda: DEFAULT_ACCOUNT_ID,
        server_default=text(f"'{DEFAULT_ACCOUNT_ID}'::uuid"),
        index=True,
        deferred=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"),
        nullable=False,
        default=lambda: DEFAULT_PROJECT_ID,
        server_default=text(f"'{DEFAULT_PROJECT_ID}'::uuid"),
        index=True,
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id"), nullable=True, index=True
    )
    context_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversation_context_bindings.id"), nullable=True, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id"), nullable=False, index=True
    )
    trigger_message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("messages.id"), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ReplyTaskStatus.NEEDS_REPLY.value
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    conversation: Mapped[Conversation] = relationship(back_populates="reply_tasks")
    trigger_message: Mapped[Message] = relationship()
    reply_drafts: Mapped[list["ReplyDraft"]] = relationship(back_populates="reply_task")


class ReplyDraft(Base):
    """AI-suggested draft text for a reply task, never sent directly."""

    __tablename__ = "reply_drafts"
    __table_args__ = (
        Index("ix_reply_drafts_status_created_at", "status", "created_at"),
        Index("ix_reply_drafts_task_created_at", "reply_task_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id"),
        nullable=False,
        default=lambda: DEFAULT_ACCOUNT_ID,
        server_default=text(f"'{DEFAULT_ACCOUNT_ID}'::uuid"),
        index=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"),
        nullable=False,
        default=lambda: DEFAULT_PROJECT_ID,
        server_default=text(f"'{DEFAULT_PROJECT_ID}'::uuid"),
        index=True,
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id"), nullable=True, index=True
    )
    context_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversation_context_bindings.id"), nullable=True, index=True
    )
    reply_task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reply_tasks.id"), nullable=False, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id"), nullable=False, index=True
    )
    trigger_message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("messages.id"), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ReplyDraftStatus.GENERATED.value
    )
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    draft_text: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_context: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    reply_task: Mapped[ReplyTask] = relationship(back_populates="reply_drafts")
    conversation: Mapped[Conversation] = relationship(back_populates="reply_drafts")
    trigger_message: Mapped[Message] = relationship()


class ReplyDocument(Base):
    """One scoped, immutable Business document bound to a reply draft."""

    __tablename__ = "reply_documents"
    __table_args__ = (
        UniqueConstraint("reply_draft_id", name="uq_reply_documents_draft"),
        Index("ix_reply_documents_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reply_draft_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reply_drafts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    principal_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    caption: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SendAttempt(Base):
    """Idempotent reservation and outcome for one explicitly approved draft send."""

    __tablename__ = "send_attempts"
    __table_args__ = (
        UniqueConstraint("reply_draft_id", name="uq_send_attempts_reply_draft_id"),
        Index("ix_send_attempts_status_created_at", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reply_draft_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reply_drafts.id"), nullable=False, index=True
    )
    reply_task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reply_tasks.id"), nullable=False, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id"), nullable=False, index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"), nullable=False, index=True
    )
    principal_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=SendAttemptStatus.RESERVED.value
    )
    account_label: Mapped[str] = mapped_column(String(32), nullable=False)
    target_chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    business_connection_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    reserved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PersonalTelegramSendFence(Base):
    """Shared Business/personal destination fence; no session or message plaintext."""

    __tablename__ = "personal_telegram_send_fences"
    __table_args__ = (
        UniqueConstraint("reply_draft_id", name="uq_personal_send_fences_draft"),
        UniqueConstraint("idempotency_key", name="uq_personal_send_fences_key"),
        Index("ix_personal_send_fences_conversation_status", "conversation_id", "status"),
        Index(
            "ix_personal_send_fences_physical_peer_status",
            "account_id",
            "physical_peer_key",
            "status",
        ),
        CheckConstraint(
            "(reply_draft_id IS NULL) = (conversation_id IS NULL)",
            name="ck_personal_send_fence_optional_draft",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reply_draft_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("reply_drafts.id"), nullable=True
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id"), nullable=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    physical_peer_key: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    session_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    peer_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    text_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    approval_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown", server_default=text("'unknown'")
    )
    provider_receipt_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reserved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
