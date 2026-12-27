"""F5. The domain facade preserves a single registry and the original migration chain."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from app import models
from app.models import (
    audio_archive,
    audit,
    contacts,
    delivery_queue,
    dialogs,
    domain,
    events,
    identity,
    replies,
    telegram_receipts,
)
from app.models.base import Base
from app.personal_telegram.command_store import PersonalRuntimeBase
from sqlalchemy import inspect
from sqlalchemy.orm import configure_mappers


def test_identity_models_keep_single_class_and_registration_order():
    configure_mappers()
    assert Base is domain.Base is models.Base
    assert Base.metadata is not PersonalRuntimeBase.metadata
    assert domain.ReplyMode is identity.ReplyMode
    assert list(Base.metadata.tables)[:5] == [
        "bots", "accounts", "projects", "routes", "gate_events"
    ]
    for name in ("Bot", "Account", "Project", "Route"):
        cls = getattr(identity, name)
        assert getattr(domain, name) is getattr(models, name) is cls
        assert cls.__table__ is Base.metadata.tables[cls.__tablename__]
        assert cls.__tablename__ not in PersonalRuntimeBase.metadata.tables
        assert cls.__table__.schema is None


def test_identity_relationships_keep_cross_module_resolution():
    configure_mappers()
    assert inspect(identity.Bot).relationships["conversations"].mapper.class_ is domain.Conversation
    assert inspect(domain.Conversation).relationships["bot"].mapper.class_ is identity.Bot
    assert inspect(identity.Project).relationships["accounts"].mapper.class_ is identity.Account
    assert (
        inspect(identity.Account).relationships["linked_project"].mapper.class_
        is identity.Project
    )
    assert {
        (key.parent.name, key.target_fullname)
        for key in identity.Route.__table__.foreign_keys
    } == {
        ("project_id", "projects.id"), ("account_id", "accounts.id"), ("bot_id", "bots.id"),
    }
    assert {key.target_fullname for key in identity.Account.__table__.foreign_keys} == {
        "projects.id"
    }
    assert identity.Account.__table__.c.reply_mode.default.arg == "manual"


def test_identity_migration_history_remains_single_head():
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    revisions = ScriptDirectory.from_config(config)
    assert len(revisions.get_heads()) == 1
    assert revisions.get_revision("0001_initial_gate_domain").down_revision is None


def test_domain_table_owners_keep_class_identity_and_registration_order():
    configure_mappers()
    moved = (
        (events.GateEvent, "gate_events"),
        (events.TelegramUpdate, "telegram_updates"),
        (contacts.Person, "people"),
        (contacts.PersonIdentity, "person_identities"),
        (contacts.PersonProjectRelation, "person_project_relations"),
        (contacts.TelegramBusinessConnection, "telegram_business_connections"),
        (dialogs.Message, "messages"),
        (dialogs.Conversation, "conversations"),
        (dialogs.ConversationContextBinding, "conversation_context_bindings"),
        (dialogs.MessageContextAssignment, "message_context_assignments"),
        (replies.ReplyTask, "reply_tasks"),
        (replies.ReplyDraft, "reply_drafts"),
        (replies.ReplyDocument, "reply_documents"),
        (replies.SendAttempt, "send_attempts"),
        (replies.PersonalTelegramSendFence, "personal_telegram_send_fences"),
        (telegram_receipts.TelegramReceipt, "telegram_receipts"),
        (audio_archive.TelegramVoiceArchive, "telegram_voice_archives"),
        (audio_archive.DropboxCallInboxState, "dropbox_call_inbox_states"),
        (audio_archive.DropboxCallIntakeRejection, "dropbox_call_intake_rejections"),
        (audio_archive.PhoneCallRecording, "phone_call_recordings"),
        (delivery_queue.TelegramOutboxEvent, "telegram_outbox_events"),
        (delivery_queue.TelegramQueueIncidentRecord, "telegram_queue_incidents"),
        (audit.AuditLog, "audit_logs"),
    )
    assert list(Base.metadata.tables)[4:27] == [name for _, name in moved]
    for cls, table in moved:
        assert getattr(domain, cls.__name__) is cls
        assert cls.__module__ != domain.__name__
        assert inspect(cls).local_table is Base.metadata.tables[table]
        assert cls.__table__.schema is None
        assert table not in PersonalRuntimeBase.metadata.tables
        if cls.__name__ in models.__all__:
            assert getattr(models, cls.__name__) is cls


def test_domain_workflow_exports_defaults_and_relationships():
    configure_mappers()
    for enum in (
        dialogs.MessageDirection,
        dialogs.ConversationStatus,
        replies.ReplyTaskStatus,
        replies.ReplyDraftStatus,
        replies.SendAttemptStatus,
        telegram_receipts.TelegramReceiptStatus,
        delivery_queue.TelegramOutboxStatus,
    ):
        assert getattr(domain, enum.__name__) is enum
    assert domain.DEFAULT_ACCOUNT_ID is identity.TELEGRAM_MARK_RU_ACCOUNT_ID
    assert domain.DEFAULT_PROJECT_ID is identity.UNCLASSIFIED_PROJECT_ID
    for cls in (domain.Message, domain.ReplyTask, domain.ReplyDraft):
        assert cls.__table__.c.account_id.default.arg(None) == domain.DEFAULT_ACCOUNT_ID
        assert cls.__table__.c.project_id.default.arg(None) == domain.DEFAULT_PROJECT_ID
    conversation = inspect(domain.Conversation).relationships
    assert conversation["reply_drafts"].mapper.class_ is replies.ReplyDraft
    assert conversation["reply_tasks"].mapper.class_ is replies.ReplyTask
    for cls in (domain.ReplyTask, domain.ReplyDraft):
        relations = inspect(cls).relationships
        assert relations["conversation"].mapper.class_ is dialogs.Conversation
        assert relations["trigger_message"].mapper.class_ is dialogs.Message
