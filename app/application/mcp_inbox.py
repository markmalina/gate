"""Scoped application queries for the Gate MCP inbox and reply context."""

from datetime import UTC, datetime
from uuid import UUID

from app.application.inbox_projection import (
    JsonObject,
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
from app.application.inbox_readers import DialogReader, InboxReader
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID


async def build_unanswered_list(
    *, reader: DialogReader, limit: int
) -> JsonObject:
    """Return the bounded inbox and recent answered messages inside one scope."""

    pending_rows = await reader.pending(limit)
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
        ) in pending_rows
    ]

    answered_rows = await reader.answered(limit)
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
        ) in answered_rows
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
    *, reader: DialogReader, chat_id: str
) -> UUID | None:
    """Find the newest pending reply task in one unambiguous RU Business dialog."""
    account_id = TELEGRAM_MARK_RU_ACCOUNT_ID
    if not reader.scope.is_explicit or account_id not in reader.scope.account_ids:
        return None

    return await reader.ru_task(account_id, chat_id)


async def get_reply_context(
    *,
    reader: InboxReader,
    task_id: UUID,
    limit: int,
    cursor: str | None = None,
    dialog_events_cursor: str | None = None,
    principal_subject: str | None = None,
) -> JsonObject | None:
    """Return a scoped text+voice chronology with stable keyset pagination."""

    cursor_key = _decode_reply_context_cursor(cursor, task_id=task_id)
    row = await reader.task(task_id)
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

    initial_revision = await reader.revision(conversation)
    initial_snapshot = await reader.snapshot(conversation)
    history_rows = await reader.history(conversation, cursor_key, limit)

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
        verified_ids = await reader.verified_ids(conversation.account_id, conversation_person_id)
        if verified_ids:
            voice_rows = await reader.voices(conversation, cursor_key, limit)
            merge_voice(
                voice_rows, timeline=timeline,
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
    events, events_has_more, dialog_scope_complete = await reader.events(
        conversation, account.telegram_user_id, raw_args,
    )
    issue = await reader.issue(conversation, events, initial_snapshot)
    final_snapshot = await reader.snapshot(conversation)
    final_revision = await reader.revision(conversation)
    status = project_read_status(
        task_id=task.id, initial_snapshot=initial_snapshot, final_snapshot=final_snapshot,
        initial_revision=initial_revision, final_revision=final_revision, cursor=cursor,
        dialog_events_cursor=dialog_events_cursor, events=events, events_has_more=events_has_more,
        dialog_scope_complete=dialog_scope_complete, issue=issue,
    )
    content["reply_sequences"] = await reader.sequences(task.id, principal_subject)
    content.update(status)
    return content
