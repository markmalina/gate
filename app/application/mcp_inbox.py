# mypy: ignore-errors
"""Scoped application queries for the Gate MCP inbox and reply context."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import String, and_, case, cast, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.application.inbox_projection import (
    _decode_dialog_events_cursor,
    _decode_reply_context_cursor,
    _serialize_answered_item,
    _serialize_unanswered_item,
    merge_voice,
    project_history,
    project_page,
    project_read_status,
)
from app.application.inbox_projection import (
    counterparty as counterparty,
)
from app.core.mcp_security import AccessScope
from app.infrastructure.dialog_snapshots import (
    dialog_event_revision,
    dialog_read_issue,
    dialog_snapshot,
    recent_dialog_events,
)
from app.models.canonical import CanonicalMessage
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    Conversation,
    GateEvent,
    Message,
    MessageDirection,
    PersonIdentity,
    ReplyTask,
    ReplyTaskStatus,
    TelegramBusinessConnection,
    TelegramReceipt,
    TelegramUpdate,
    TelegramVoiceArchive,
)

JsonObject = dict[str, Any]
ANSWERED_MESSAGE_SOURCES = ("telegram", "gate-approved-draft")


async def build_unanswered_list(
    *, session: AsyncSession, scope: AccessScope, limit: int
) -> JsonObject:
    """Return the bounded inbox and recent answered messages inside one scope."""

    accounts = scope.account_ids
    projects = scope.project_ids
    owner_telegram_ids = _owner_telegram_ids_subquery(accounts)
    ranked_tasks = (
        select(
            ReplyTask.id.label("task_id"),
            func.row_number()
            .over(
                partition_by=ReplyTask.conversation_id,
                order_by=(ReplyTask.created_at.desc(), ReplyTask.id.desc()),
            )
            .label("conversation_rank"),
            func.count(ReplyTask.id)
            .over(partition_by=ReplyTask.conversation_id)
            .label("pending_message_count"),
        )
        .join(Conversation, ReplyTask.conversation_id == Conversation.id)
        .join(Message, ReplyTask.trigger_message_id == Message.id)
        .where(
            ReplyTask.status == ReplyTaskStatus.NEEDS_REPLY.value,
            ReplyTask.account_id.in_(accounts),
            ReplyTask.project_id.in_(projects),
            Conversation.account_id.in_(accounts),
            Conversation.project_id.in_(projects),
            Conversation.requires_reply.is_(True),
            Message.account_id.in_(accounts),
            Message.project_id.in_(projects),
            Message.direction == MessageDirection.INBOUND.value,
            or_(
                Conversation.last_outbound_at.is_(None),
                func.coalesce(Message.received_at, Message.created_at)
                > Conversation.last_outbound_at,
            ),
            _non_service_message_filter(),
        )
        .subquery()
    )
    result = await session.execute(
        select(
            ReplyTask,
            Conversation,
            Message,
            TelegramUpdate,
            Account,
            ranked_tasks.c.pending_message_count,
            PersonIdentity.metadata_["telegram_contact_name"]
            .as_string()
            .label("resolved_contact_name"),
        )
        .options(undefer(ReplyTask.account_id))
        .join(ranked_tasks, ranked_tasks.c.task_id == ReplyTask.id)
        .join(Conversation, ReplyTask.conversation_id == Conversation.id)
        .join(Message, ReplyTask.trigger_message_id == Message.id)
        .join(Account, Message.account_id == Account.id)
        .outerjoin(
            PersonIdentity,
            and_(
                PersonIdentity.account_id == Message.account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.platform_user_id == Message.sender_id,
            ),
        )
        .outerjoin(
            TelegramUpdate,
            and_(
                TelegramUpdate.bot_id == Message.bot_id,
                TelegramUpdate.update_id == Message.telegram_update_id,
            ),
        )
        .where(ranked_tasks.c.conversation_rank == 1)
        .order_by(ReplyTask.priority.asc(), ReplyTask.created_at.desc(), ReplyTask.id.desc())
        .limit(limit)
    )
    items = [
        _serialize_unanswered_item(
            task=task,
            conversation=conversation,
            message=message,
            telegram_update=telegram_update,
            account=account,
            pending_message_count=pending_message_count,
            resolved_contact_name=resolved_contact_name,
        )
        for (
            task,
            conversation,
            message,
            telegram_update,
            account,
            pending_message_count,
            resolved_contact_name,
        ) in result.all()
    ]

    answered_task_id = (
        select(ReplyTask.id)
        .join(Conversation, ReplyTask.conversation_id == Conversation.id)
        .where(
            ReplyTask.account_id == Message.account_id,
            ReplyTask.project_id == Message.project_id,
            Conversation.account_id == Message.account_id,
            Conversation.project_id == Message.project_id,
            Conversation.chat_id == Message.chat_id,
        )
        .order_by(ReplyTask.created_at.desc(), ReplyTask.id.desc())
        .limit(1)
        .correlate(Message)
        .scalar_subquery()
    )
    answered_result = await session.execute(
        select(
            Message,
            TelegramUpdate,
            Account,
            answered_task_id.label("reply_task_id"),
            PersonIdentity.metadata_["telegram_contact_name"]
            .as_string()
            .label("resolved_contact_name"),
        )
        .join(Account, Message.account_id == Account.id)
        .outerjoin(
            PersonIdentity,
            and_(
                PersonIdentity.account_id == Message.account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.platform_user_id
                == func.coalesce(Message.recipient_id, Message.chat_id),
            ),
        )
        .outerjoin(
            TelegramUpdate,
            and_(
                TelegramUpdate.bot_id == Message.bot_id,
                TelegramUpdate.update_id == Message.telegram_update_id,
            ),
        )
        .where(
            Message.account_id.in_(accounts),
            Message.project_id.in_(projects),
            Message.direction == MessageDirection.OUTBOUND.value,
            Message.chat_id.not_in(select(owner_telegram_ids.c.owner_id)),
            _answered_message_filter(),
        )
        .order_by(
            func.coalesce(Message.sent_at, Message.created_at).desc(),
            Message.id.desc(),
        )
        .limit(limit)
    )
    answered_items = [
        _serialize_answered_item(
            message=message,
            telegram_update=telegram_update,
            account=account,
            task_id=task_id,
            resolved_contact_name=resolved_contact_name,
        )
        for (
            message,
            telegram_update,
            account,
            task_id,
            resolved_contact_name,
        ) in answered_result.all()
    ]
    return {
        "items": items,
        "count": len(items),
        "answered_items": answered_items,
        "answered_count": len(answered_items),
        "limit": limit,
        "next_cursor": None,
    }


async def find_ru_business_reply_task(
    *, session: AsyncSession, scope: AccessScope, chat_id: str
) -> UUID | None:
    """Find the newest pending reply task in one unambiguous RU Business dialog."""
    account_id = TELEGRAM_MARK_RU_ACCOUNT_ID
    if not scope.is_explicit or account_id not in scope.account_ids:
        return None

    conversations = (
        select(Conversation.id)
        .join(
            TelegramBusinessConnection,
            and_(
                TelegramBusinessConnection.account_id == Conversation.account_id,
                TelegramBusinessConnection.business_connection_id
                == Conversation.business_connection_id,
            ),
        )
        .where(
            Conversation.account_id == account_id,
            Conversation.project_id.in_(scope.project_ids),
            Conversation.chat_id == chat_id,
            TelegramBusinessConnection.is_enabled.is_(True),
        )
        .limit(2)
        .cte("matching_ru_business_dialogs")
    )
    conversation_count = select(func.count()).select_from(conversations).scalar_subquery()
    return await session.scalar(
        select(ReplyTask.id)
        .join(Conversation, Conversation.id == ReplyTask.conversation_id)
        .join(Message, Message.id == ReplyTask.trigger_message_id)
        .where(
            ReplyTask.conversation_id.in_(select(conversations.c.id)),
            conversation_count == 1,
            ReplyTask.account_id == Conversation.account_id,
            ReplyTask.project_id == Conversation.project_id,
            ReplyTask.status == ReplyTaskStatus.NEEDS_REPLY.value,
            Message.account_id == Conversation.account_id,
            Message.project_id == Conversation.project_id,
            Message.bot_id == Conversation.bot_id,
            Message.business_connection_id == Conversation.business_connection_id,
            Message.chat_id == chat_id,
            Message.sender_id == chat_id,
            Message.direction == MessageDirection.INBOUND.value,
            Message.telegram_message_id.is_not(None),
        )
        .order_by(ReplyTask.created_at.desc(), ReplyTask.id.desc())
        .limit(1)
    )


async def get_reply_context(
    *,
    session: AsyncSession,
    scope: AccessScope,
    task_id: UUID,
    limit: int,
    cursor: str | None = None,
    dialog_events_cursor: str | None = None,
    principal_subject: str | None = None,
) -> JsonObject | None:
    """Return a scoped text+voice chronology with stable keyset pagination."""

    cursor_key = _decode_reply_context_cursor(cursor, task_id=task_id)
    task_result = await session.execute(
        select(
            ReplyTask,
            Conversation,
            Message,
            TelegramUpdate,
            Account,
            PersonIdentity.metadata_["telegram_contact_name"]
            .as_string()
            .label("resolved_contact_name"),
        )
        .options(undefer(ReplyTask.account_id))
        .join(Conversation, ReplyTask.conversation_id == Conversation.id)
        .join(Message, ReplyTask.trigger_message_id == Message.id)
        .join(Account, ReplyTask.account_id == Account.id)
        .outerjoin(
            PersonIdentity,
            and_(
                PersonIdentity.account_id == Message.account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.platform_user_id == Message.sender_id,
            ),
        )
        .outerjoin(
            TelegramUpdate,
            and_(
                TelegramUpdate.bot_id == Message.bot_id,
                TelegramUpdate.update_id == Message.telegram_update_id,
            ),
        )
        .where(
            ReplyTask.id == task_id,
            ReplyTask.account_id.in_(scope.account_ids),
            ReplyTask.project_id.in_(scope.project_ids),
            Conversation.account_id.in_(scope.account_ids),
            Conversation.project_id.in_(scope.project_ids),
            Message.account_id.in_(scope.account_ids),
            Message.project_id.in_(scope.project_ids),
        )
    )
    row = task_result.one_or_none()
    if row is None:
        return None
    (
        task,
        conversation,
        trigger,
        trigger_update,
        account,
        resolved_contact_name,
    ) = row

    initial_revision = await dialog_event_revision(session, conversation=conversation)
    initial_snapshot = await dialog_snapshot(
        session,
        scope=scope,
        conversation=conversation,
    )

    history_counterparty_user_id = case(
        (
            Message.direction == MessageDirection.INBOUND.value,
            Message.sender_id,
        ),
        else_=func.coalesce(Message.recipient_id, Message.chat_id),
    )
    message_effective_at = func.coalesce(
        Message.sent_at,
        Message.received_at,
        Message.created_at,
    )
    history_statement = (
        select(
            Message,
            TelegramUpdate,
            GateEvent,
            TelegramReceipt,
            PersonIdentity.metadata_["telegram_contact_name"]
            .as_string()
            .label("resolved_contact_name"),
        )
        .outerjoin(
            PersonIdentity,
            and_(
                PersonIdentity.account_id == Message.account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.platform_user_id == history_counterparty_user_id,
            ),
        )
        .outerjoin(
            TelegramUpdate,
            and_(
                TelegramUpdate.bot_id == Message.bot_id,
                TelegramUpdate.update_id == Message.telegram_update_id,
            ),
        )
        .outerjoin(GateEvent, GateEvent.id == Message.gate_event_id)
        .outerjoin(
            CanonicalMessage,
            CanonicalMessage.id == Message.canonical_message_id,
        )
        .outerjoin(
            TelegramReceipt,
            and_(
                TelegramReceipt.id == CanonicalMessage.receipt_id,
                TelegramReceipt.bot_key == "telegram_business",
            ),
        )
        .where(
            Message.account_id == conversation.account_id,
            Message.project_id == conversation.project_id,
            Message.chat_id == conversation.chat_id,
            Message.business_connection_id.is_not_distinct_from(
                conversation.business_connection_id
            ),
        )
    )
    message_cursor_filter = _reply_cursor_filter(
        effective_at=message_effective_at,
        identifier=Message.id,
        source_rank=0,
        cursor_key=cursor_key,
    )
    if message_cursor_filter is not None:
        history_statement = history_statement.where(message_cursor_filter)
    history_result = await session.execute(
        history_statement.order_by(
            message_effective_at.desc(),
            Message.id.desc(),
        ).limit(limit + 1)
    )
    history_rows = history_result.all()

    timeline, message_items_by_telegram_id = project_history(
        history_rows, task=task, conversation=conversation,
    )

    conversation_person_id = getattr(conversation, "person_id", None)
    task_person_id = getattr(task, "person_id", None)
    if (
        conversation_person_id is not None
        and task_person_id == conversation_person_id
        and conversation.account_id is not None
        and conversation.project_id is not None
        and conversation.business_connection_id is not None
    ):
        identity_result = await session.execute(
            select(PersonIdentity.platform_user_id).where(
                PersonIdentity.person_id == conversation_person_id,
                PersonIdentity.account_id == conversation.account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.is_verified.is_(True),
            )
        )
        verified_ids = {str(value) for value in identity_result.scalars().all()}
        if verified_ids:
            voice_statement = (
                select(TelegramVoiceArchive, TelegramReceipt)
                .join(
                    TelegramReceipt,
                    TelegramReceipt.id == TelegramVoiceArchive.receipt_id,
                )
                .where(
                    TelegramVoiceArchive.account_id == conversation.account_id,
                    TelegramVoiceArchive.project_id == conversation.project_id,
                    TelegramVoiceArchive.chat_id == conversation.chat_id,
                    TelegramVoiceArchive.business_connection_id
                    == conversation.business_connection_id,
                )
            )
            voice_cursor_filter = _reply_cursor_filter(
                effective_at=TelegramVoiceArchive.received_at,
                identifier=TelegramVoiceArchive.id,
                source_rank=1,
                cursor_key=cursor_key,
            )
            if voice_cursor_filter is not None:
                voice_statement = voice_statement.where(voice_cursor_filter)
            voice_result = await session.execute(
                voice_statement.order_by(
                    TelegramVoiceArchive.received_at.desc(),
                    TelegramVoiceArchive.id.desc(),
                ).limit((limit + 1) * 4)
            )
            merge_voice(
                voice_result.all(), timeline=timeline,
                message_items_by_telegram_id=message_items_by_telegram_id,
                task=task, conversation=conversation, trigger=trigger,
                trigger_update=trigger_update,
                verified_ids=verified_ids, resolved_contact_name=resolved_contact_name,
            )

    content = project_page(
        timeline, task=task, conversation=conversation, trigger=trigger,
        trigger_update=trigger_update, account=account, resolved_contact_name=resolved_contact_name,
        limit=limit, now=datetime.now(UTC),
    )
    raw_args = _decode_dialog_events_cursor(
        dialog_events_cursor,
        snapshot=initial_snapshot,
        task_id=task.id,
    )
    events, events_has_more, dialog_scope_complete = await recent_dialog_events(
        session,
        scope=scope,
        conversation=conversation,
        owner_id=account.telegram_user_id,
        **raw_args,
    )
    issue = await dialog_read_issue(
        session,
        scope=scope,
        conversation=conversation,
        events=events,
        latest_message_id=initial_snapshot,
    )
    final_snapshot = await dialog_snapshot(session, scope=scope, conversation=conversation)
    final_revision = await dialog_event_revision(session, conversation=conversation)
    status = project_read_status(
        task_id=task.id, initial_snapshot=initial_snapshot, final_snapshot=final_snapshot,
        initial_revision=initial_revision, final_revision=final_revision, cursor=cursor,
        dialog_events_cursor=dialog_events_cursor, events=events, events_has_more=events_has_more,
        dialog_scope_complete=dialog_scope_complete, issue=issue,
    )
    from app.infrastructure.reply_sequence_state import scoped_sequence_status

    content["reply_sequences"] = await scoped_sequence_status(
        session, scope=scope, task_id=task.id, principal_subject=principal_subject,
    )
    content.update(status)
    return content


def _reply_cursor_filter(
    *,
    effective_at: Any,
    identifier: Any,
    source_rank: int,
    cursor_key: tuple[datetime, int, UUID] | None,
) -> Any | None:
    if cursor_key is None:
        return None
    cursor_at, cursor_rank, cursor_id = cursor_key
    clauses = [effective_at < cursor_at]
    if source_rank < cursor_rank:
        clauses.append(effective_at == cursor_at)
    elif source_rank == cursor_rank:
        clauses.append(and_(effective_at == cursor_at, identifier < cursor_id))
    return or_(*clauses)


def _owner_telegram_ids_subquery(accounts: frozenset[UUID]) -> Any:
    owner_names = select(Account.owner).where(Account.id.in_(accounts))
    return union_all(
        select(cast(Account.telegram_user_id, String).label("owner_id")).where(
            Account.owner.in_(owner_names),
            Account.telegram_user_id.is_not(None),
        ),
        select(cast(TelegramBusinessConnection.telegram_user_id, String).label("owner_id"))
        .join(Account, TelegramBusinessConnection.account_id == Account.id)
        .where(
            Account.owner.in_(owner_names),
            TelegramBusinessConnection.telegram_user_id.is_not(None),
        ),
        select(cast(TelegramBusinessConnection.user_chat_id, String).label("owner_id"))
        .join(Account, TelegramBusinessConnection.account_id == Account.id)
        .where(
            Account.owner.in_(owner_names),
            TelegramBusinessConnection.user_chat_id.is_not(None),
        ),
    ).subquery()


def _answered_message_filter() -> Any:
    return and_(
        Message.source.in_(ANSWERED_MESSAGE_SOURCES),
        Message.text.is_not(None),
        func.length(func.trim(Message.text)) > 0,
        _non_service_message_filter(),
    )


def _non_service_message_filter() -> Any:
    return or_(
        Message.text.is_(None),
        and_(
            Message.text.notilike("/start bizChat%"),
            Message.text.notilike("/webhook%"),
            Message.text.notilike("/events%"),
            Message.text.notilike("/messages%"),
            Message.text.notilike("/raw%"),
            Message.text.notilike("/status%"),
            Message.text.notilike("/inbox%"),
            Message.text.notilike("/draft%"),
            Message.text.notilike("/drafts%"),
            Message.text.notilike("/done%"),
            Message.text.notilike("/dismiss%"),
            Message.text.notilike("/snooze%"),
            Message.text.notilike("/reopen%"),
            Message.text.notilike("/business%"),
            Message.text.notilike("Commit:%"),
            Message.text.notilike("TEST-%"),
        ),
    )
