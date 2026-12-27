"""Gate identity and routing tables, using the existing declarative registry."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

if TYPE_CHECKING:
    from app.models.dialogs import Conversation

TELEGRAM_MARK_RU_ACCOUNT_ID = uuid.UUID("0d8e025f-323d-5e86-a44c-a620f690ae4f")
TELEGRAM_MARK_BY_ACCOUNT_ID = uuid.UUID("0f26e375-e470-5aa2-9a4e-c2f9ad9d24b2")
ALPHA_PERSONAL_PROJECT_ID = uuid.UUID("9d2010e7-9583-5aa5-b7a9-ce73ac5e22eb")
OKO_PROJECT_ID = uuid.UUID("f2659ed6-9a1d-5f72-8bf1-fe45420cfef7")
ALPHA_MAYAKI_PROJECT_ID = uuid.UUID("329d252f-f839-5ddd-963e-50b82469cf39")
UNCLASSIFIED_PROJECT_ID = uuid.UUID("e12d3d85-6c5f-5f8a-a2fa-ac35f7ac80c0")

DEFAULT_ACCOUNT_ID = TELEGRAM_MARK_RU_ACCOUNT_ID
DEFAULT_PROJECT_ID = UNCLASSIFIED_PROJECT_ID


class ReplyMode(StrEnum):
    """Supported Gate reply modes."""

    MANUAL = "manual"
    APPROVAL = "approval"
    AUTO_SAFE = "auto-safe"
    AUTO_FULL = "auto-full"


class Bot(Base):
    """Telegram bot adapter configuration without committed token values."""

    __tablename__ = "bots"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    token_secret_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    routes: Mapped[list["Route"]] = relationship(back_populates="bot")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="bot")


class Account(Base):
    """Telegram account context owned by a person, project, or client."""

    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    alias: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    country_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    phone_masked: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_type: Mapped[str] = mapped_column(String(64), nullable=False)
    linked_project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True
    )
    permissions: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    reply_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ReplyMode.MANUAL.value
    )
    audit_log_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    read_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    send_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    linked_project: Mapped["Project | None"] = relationship(back_populates="accounts")
    routes: Mapped[list["Route"]] = relationship(back_populates="account")


class Project(Base):
    """Internal project or agent receiving routed Gate events."""

    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    alias: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    adapter_type: Mapped[str] = mapped_column(String(128), nullable=False)
    memory_target: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    accounts: Mapped[list[Account]] = relationship(back_populates="linked_project")
    routes: Mapped[list["Route"]] = relationship(back_populates="project")


class Route(Base):
    """Routing rule from Telegram event metadata to a project."""

    __tablename__ = "routes"
    __table_args__ = (UniqueConstraint("bot_id", "account_id", "chat_id", "event_type"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bots.id"), nullable=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    chat_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    reply_mode_override: Mapped[str | None] = mapped_column(String(32), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    bot: Mapped[Bot | None] = relationship(back_populates="routes")
    account: Mapped[Account | None] = relationship(back_populates="routes")
    project: Mapped[Project] = relationship(back_populates="routes")
