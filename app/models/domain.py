"""Compatibility imports for the Gate ORM.

Each import registers a group on the same Base. Keep groups in the
original table declaration order for existing metadata consumers.
"""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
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

from app.models.audio_processing import AudioProcessingMilestones
from app.models.base import Base
from app.models.identity import (
    ALPHA_MAYAKI_PROJECT_ID,
    ALPHA_PERSONAL_PROJECT_ID,
    DEFAULT_ACCOUNT_ID,
    DEFAULT_PROJECT_ID,
    OKO_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    Account,
    Bot,
    Project,
    ReplyMode,
    Route,
)

# isort: split
from app.models.events import (
    GateEvent,
    TelegramUpdate,
)

# isort: split
from app.models.contacts import (
    Person,
    PersonIdentity,
    PersonProjectRelation,
    TelegramBusinessConnection,
)

# isort: split
from app.models.dialogs import (
    Conversation,
    ConversationContextBinding,
    ConversationStatus,
    Message,
    MessageContextAssignment,
    MessageDirection,
)

# isort: split
from app.models.replies import (
    PersonalTelegramSendFence,
    ReplyDocument,
    ReplyDraft,
    ReplyDraftStatus,
    ReplyTask,
    ReplyTaskStatus,
    SendAttempt,
    SendAttemptStatus,
)

# isort: split
from app.models.telegram_receipts import (
    TelegramReceipt,
    TelegramReceiptStatus,
)

# isort: split
from app.models.audio_archive import (
    DropboxCallInboxState,
    DropboxCallIntakeRejection,
    PhoneCallRecording,
    TelegramVoiceArchive,
)

# isort: split
from app.models.delivery_queue import (
    TelegramOutboxEvent,
    TelegramOutboxStatus,
    TelegramQueueIncidentRecord,
)

# isort: split
from app.models.audit import (
    AuditLog,
)

# Preserve all previously importable names, including the SQLAlchemy helpers.
__all__ = [
    "ALPHA_MAYAKI_PROJECT_ID",
    "ALPHA_PERSONAL_PROJECT_ID",
    "Account",
    "Any",
    "AudioProcessingMilestones",
    "AuditLog",
    "Base",
    "BigInteger",
    "Boolean",
    "Bot",
    "CheckConstraint",
    "Conversation",
    "ConversationContextBinding",
    "ConversationStatus",
    "DEFAULT_ACCOUNT_ID",
    "DEFAULT_PROJECT_ID",
    "DateTime",
    "DropboxCallInboxState",
    "DropboxCallIntakeRejection",
    "Float",
    "ForeignKey",
    "GateEvent",
    "Index",
    "Integer",
    "JSONB",
    "LargeBinary",
    "Mapped",
    "Message",
    "MessageContextAssignment",
    "MessageDirection",
    "OKO_PROJECT_ID",
    "Person",
    "PersonIdentity",
    "PersonProjectRelation",
    "PersonalTelegramSendFence",
    "PhoneCallRecording",
    "Project",
    "ReplyDocument",
    "ReplyDraft",
    "ReplyDraftStatus",
    "ReplyMode",
    "ReplyTask",
    "ReplyTaskStatus",
    "Route",
    "SendAttempt",
    "SendAttemptStatus",
    "StrEnum",
    "String",
    "TELEGRAM_MARK_BY_ACCOUNT_ID",
    "TELEGRAM_MARK_RU_ACCOUNT_ID",
    "TelegramBusinessConnection",
    "TelegramOutboxEvent",
    "TelegramOutboxStatus",
    "TelegramQueueIncidentRecord",
    "TelegramReceipt",
    "TelegramReceiptStatus",
    "TelegramUpdate",
    "TelegramVoiceArchive",
    "Text",
    "UNCLASSIFIED_PROJECT_ID",
    "UTC",
    "UUID",
    "UniqueConstraint",
    "datetime",
    "func",
    "mapped_column",
    "relationship",
    "text",
    "uuid",
]
