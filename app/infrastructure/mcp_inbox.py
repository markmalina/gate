"""SQL adapter and compatible session-based entry points for MCP inbox reads."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from typing import cast as checked
from uuid import UUID

from sqlalchemy import (
    BindParameter,
    ColumnElement,
    Integer,
    Select,
    String,
    and_,
    bindparam,
    case,
    cast,
    func,
    or_,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased, defer, undefer
from sqlalchemy.sql.selectable import CTE, Subquery

from app.application import mcp_inbox as inbox
from app.application.inbox_projection import DialogPosition, HistoryRow, JsonObject
from app.application.inbox_readers import (
    AnsweredRow,
    CursorKey,
    EventPage,
    PendingRow,
    TaskRow,
    VoiceRow,
)
from app.core.mcp_security import AccessScope
from app.infrastructure import reply_sequence_state
from app.infrastructure.dialog_snapshots import (
    dialog_event_revision,
    dialog_read_issue,
    dialog_snapshot,
    recent_dialog_events,
)
from app.models.canonical import CanonicalMessage
from app.models.domain import (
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

ANSWERED_MESSAGE_SOURCES = ("telegram", "gate-approved-draft")
# At the default page size and below, the extra planner cost can outweigh batching.
_ANSWERED_INLINE_LIMIT = 10


@dataclass(frozen=True, slots=True)
class SqlInboxReader:
    """Every query uses the caller's session, scope and transaction."""

    session: AsyncSession
    scope: AccessScope

    async def pending(self, limit: int) -> Sequence[PendingRow]:
        session, scope = self.session, self.scope
        accounts = scope.account_ids
        projects = scope.project_ids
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
        return [checked(PendingRow, tuple(row)) for row in result.all()]

    async def answered(self, limit: int) -> Sequence[AnsweredRow]:
        accounts, projects = self.scope.account_ids, self.scope.project_ids
        if limit <= _ANSWERED_INLINE_LIMIT:
            answered_result = await self.session.execute(_answered_query(accounts, projects, limit))
        else:
            answered_result = await self.session.execute(
                _batched_answered(),
                {
                    "answered_accounts": tuple(accounts),
                    "answered_projects": tuple(projects),
                    "answered_limit": limit,
                },
            )
        return [checked(AnsweredRow, tuple(row)) for row in answered_result.all()]

    async def ru_task(self, account_id: UUID, chat_id: str) -> UUID | None:
        session, scope = self.session, self.scope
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
        task_id: UUID | None = await session.scalar(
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
        return task_id

    async def task(self, task_id: UUID) -> TaskRow | None:
        session, scope = self.session, self.scope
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
        return None if row is None else checked(TaskRow, tuple(row))

    async def revision(self, conversation: Conversation) -> str:
        return await dialog_event_revision(self.session, conversation=conversation)

    async def snapshot(self, conversation: Conversation) -> str | None:
        return await dialog_snapshot(self.session, scope=self.scope, conversation=conversation)

    async def history(
        self, conversation: Conversation, cursor_key: CursorKey | None, limit: int,
    ) -> Sequence[HistoryRow]:
        session = self.session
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
        return [checked(HistoryRow, tuple(row)) for row in history_result.all()]

    async def verified_ids(self, account_id: UUID, person_id: UUID) -> set[str]:
        session = self.session
        identity_result = await session.execute(
            select(PersonIdentity.platform_user_id).where(
                PersonIdentity.person_id == person_id,
                PersonIdentity.account_id == account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.is_verified.is_(True),
            )
        )
        return {str(value) for value in identity_result.scalars().all()}

    async def voices(
        self, conversation: Conversation, cursor_key: CursorKey | None, limit: int,
    ) -> Sequence[VoiceRow]:
        session = self.session
        voice_statement = (
            select(TelegramVoiceArchive, TelegramReceipt)
            .options(defer(TelegramVoiceArchive.data, raiseload=True))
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
        return [checked(VoiceRow, tuple(row)) for row in voice_result.all()]

    async def events(
        self, conversation: Conversation, owner_id: int | None, position: DialogPosition,
    ) -> EventPage:
        return await recent_dialog_events(
            self.session, scope=self.scope, conversation=conversation, owner_id=owner_id,
            **position,
        )

    async def issue(
        self, conversation: Conversation, events: list[JsonObject], latest_message_id: str | None,
    ) -> str | None:
        return await dialog_read_issue(
            self.session, scope=self.scope, conversation=conversation, events=events,
            latest_message_id=latest_message_id,
        )

    async def sequences(
        self, task_id: UUID, principal_subject: str | None,
    ) -> list[JsonObject]:
        return await reply_sequence_state.scoped_sequence_status(
            self.session, scope=self.scope, task_id=task_id, principal_subject=principal_subject,
        )


async def build_unanswered_list(
    *, session: AsyncSession, scope: AccessScope, limit: int
) -> JsonObject:
    return await inbox.build_unanswered_list(reader=SqlInboxReader(session, scope), limit=limit)


async def find_ru_business_reply_task(
    *, session: AsyncSession, scope: AccessScope, chat_id: str
) -> UUID | None:
    return await inbox.find_ru_business_reply_task(
        reader=SqlInboxReader(session, scope), chat_id=chat_id,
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
    return await inbox.get_reply_context(
        reader=SqlInboxReader(session, scope), task_id=task_id, limit=limit, cursor=cursor,
        dialog_events_cursor=dialog_events_cursor, principal_subject=principal_subject,
    )


def _reply_cursor_filter(
    *,
    effective_at: ColumnElement[datetime] | InstrumentedAttribute[datetime],
    identifier: InstrumentedAttribute[UUID],
    source_rank: int,
    cursor_key: tuple[datetime, int, UUID] | None,
) -> ColumnElement[bool] | None:
    if cursor_key is None:
        return None
    cursor_at, cursor_rank, cursor_id = cursor_key
    clauses = [effective_at < cursor_at]
    if source_rank < cursor_rank:
        clauses.append(effective_at == cursor_at)
    elif source_rank == cursor_rank:
        clauses.append(and_(effective_at == cursor_at, identifier < cursor_id))
    return or_(*clauses)


_ScopeIds = frozenset[UUID] | BindParameter[UUID]
_AnsweredQuery = Select[tuple[Message, TelegramUpdate, Account, UUID, str]]


@cache
def _batched_answered() -> _AnsweredQuery:
    """Reuse only the SQL expression. All scope values are bound per execution."""
    return _answered_query(
        bindparam("answered_accounts", expanding=True),
        bindparam("answered_projects", expanding=True),
        bindparam("answered_limit", type_=Integer),
        batch=True,
    )


def _answered_query(
    accounts: _ScopeIds,
    projects: _ScopeIds,
    limit: int | BindParameter[int],
    *,
    batch: bool = False,
) -> _AnsweredQuery:
    owner_telegram_ids = _owner_telegram_ids_subquery(accounts)
    filters = (
        Message.account_id.in_(accounts),
        Message.project_id.in_(projects),
        Message.direction == MessageDirection.OUTBOUND.value,
        Message.chat_id.not_in(select(owner_telegram_ids.c.owner_id)),
        _answered_message_filter(),
    )
    answered_task_id: ColumnElement[UUID]
    if batch:
        # Account is a required FK. Both optional lookups have unique keys, so
        # joining them after the limit preserves page membership and cardinality.
        page = (
            select(Message)
            .where(*filters)
            .order_by(func.coalesce(Message.sent_at, Message.created_at).desc(), Message.id.desc())
            .limit(limit)
            .cte("answered_page")
        )
        message = aliased(Message, page)
        latest = _latest_answered_tasks(page)
        query = select(message, TelegramUpdate, Account).outerjoin(
            latest,
            and_(
                latest.c.account_id == message.account_id,
                latest.c.project_id == message.project_id,
                latest.c.chat_id == message.chat_id,
            ),
        )
        answered_task_id = latest.c.task_id
    else:
        message = Message
        query = select(Message, TelegramUpdate, Account).where(*filters).limit(limit)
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
    return (
        query.join(Account, message.account_id == Account.id)
        .outerjoin(
            PersonIdentity,
            and_(
                PersonIdentity.account_id == message.account_id,
                PersonIdentity.platform == "telegram",
                PersonIdentity.platform_user_id
                == func.coalesce(message.recipient_id, message.chat_id),
            ),
        )
        .outerjoin(
            TelegramUpdate,
            and_(
                TelegramUpdate.bot_id == message.bot_id,
                TelegramUpdate.update_id == message.telegram_update_id,
            ),
        )
        .add_columns(
            answered_task_id.label("reply_task_id"),
            PersonIdentity.metadata_["telegram_contact_name"]
            .as_string()
            .label("resolved_contact_name"),
        )
        .order_by(func.coalesce(message.sent_at, message.created_at).desc(), message.id.desc())
    )


def _latest_answered_tasks(page: CTE) -> CTE:
    """Rank tasks for distinct page keys, including all connections of a scoped chat."""
    keys = select(page.c.account_id, page.c.project_id, page.c.chat_id).distinct().subquery()
    ranked = (
        select(
            Conversation.account_id,
            Conversation.project_id,
            Conversation.chat_id,
            ReplyTask.id.label("task_id"),
            func.row_number()
            .over(
                partition_by=(
                    Conversation.account_id,
                    Conversation.project_id,
                    Conversation.chat_id,
                ),
                order_by=(ReplyTask.created_at.desc(), ReplyTask.id.desc()),
            )
            .label("task_rank"),
        )
        .select_from(Conversation)
        .join(
            keys,
            and_(
                keys.c.account_id == Conversation.account_id,
                keys.c.project_id == Conversation.project_id,
                keys.c.chat_id == Conversation.chat_id,
            ),
        )
        .join(
            ReplyTask,
            and_(
                ReplyTask.conversation_id == Conversation.id,
                ReplyTask.account_id == Conversation.account_id,
                ReplyTask.project_id == Conversation.project_id,
            ),
        )
        .subquery()
    )
    # Avoid re-running the window for every message under a nested-loop plan.
    return (
        select(ranked)
        .where(ranked.c.task_rank == 1)
        .cte("answered_latest")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )


def _owner_telegram_ids_subquery(accounts: _ScopeIds) -> Subquery:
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


def _answered_message_filter() -> ColumnElement[bool]:
    return and_(
        Message.source.in_(ANSWERED_MESSAGE_SOURCES),
        Message.text.is_not(None),
        func.length(func.trim(Message.text)) > 0,
        _non_service_message_filter(),
    )


def _non_service_message_filter() -> ColumnElement[bool]:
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
