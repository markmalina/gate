"""Messages, conversations and their project context."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.identity import DEFAULT_ACCOUNT_ID, DEFAULT_PROJECT_ID, Bot

if TYPE_CHECKING:
    from app.models.replies import ReplyDraft, ReplyTask


class MessageDirection(StrEnum):
    """Normalized message direction values."""

    INBOUND = "inbound"
    OUTBOUND = "outbound"


class ConversationStatus(StrEnum):
    """Conversation lifecycle states."""

    OPEN = "open"
    REPLIED = "replied"
    CLOSED = "closed"
    MUTED = "muted"


class Message(Base):
    """Normalized inbound or outbound communication message."""

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "canonical_message_id",
            name="uq_messages_canonical_message_id",
        ),
        Index("ix_messages_bot_chat_created_at", "bot_id", "chat_id", "created_at"),
        Index("ix_messages_direction_created_at", "direction", "created_at"),
        Index(
            "ix_messages_telegram_identity_lookup",
            "account_id",
            text("coalesce(business_connection_id, '')"),
            "chat_id",
            "telegram_message_id",
            postgresql_where=text("telegram_message_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id"), nullable=False, index=True)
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
    gate_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("gate_events.id"), nullable=True, index=True
    )
    canonical_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("canonical_messages.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    sender_id: Mapped[str] = mapped_column(String(255), nullable=False)
    recipient_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    telegram_update_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    business_connection_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Conversation(Base):
    """State for a Telegram conversation grouped by routing context."""

    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_bot_chat_updated_at", "bot_id", "chat_id", "updated_at"),
        Index("ix_conversations_requires_reply", "requires_reply", "updated_at"),
        Index(
            "uq_conversations_context",
            "bot_id",
            "account_id",
            "project_id",
            "chat_id",
            text("coalesce(business_connection_id, '__gate_null_business_connection__')"),
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id"), nullable=False, index=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True, index=True
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True, index=True
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id"), nullable=True, index=True
    )
    context_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversation_context_bindings.id"), nullable=True, index=True
    )
    chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    business_connection_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ConversationStatus.OPEN.value
    )
    requires_reply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_outbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    bot: Mapped[Bot] = relationship(back_populates="conversations")
    reply_tasks: Mapped[list["ReplyTask"]] = relationship(back_populates="conversation")
    reply_drafts: Mapped[list["ReplyDraft"]] = relationship(back_populates="conversation")


class ConversationContextBinding(Base):
    """A time-bounded project context assigned to a conversation segment."""

    __tablename__ = "conversation_context_bindings"
    __table_args__ = (
        Index(
            "ix_conversation_context_bindings_active",
            "conversation_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"), nullable=False, index=True
    )
    effective_from_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id"), nullable=True
    )
    effective_to_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id"), nullable=True
    )
    context_type: Mapped[str] = mapped_column(String(64), nullable=False, default="conversation")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    assigned_by: Mapped[str] = mapped_column(String(255), nullable=False)
    assignment_source: Mapped[str] = mapped_column(String(64), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MessageContextAssignment(Base):
    """Persisted project assignment for one message."""

    __tablename__ = "message_context_assignments"
    __table_args__ = (
        Index(
            "ix_message_context_assignments_message_created",
            "message_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("messages.id"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"), nullable=False, index=True
    )
    context_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversation_context_bindings.id"), nullable=True
    )
    assigned_by: Mapped[str] = mapped_column(String(255), nullable=False)
    assignment_source: Mapped[str] = mapped_column(String(64), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
