"""Scoped failed-send context shared by document and image handlers."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.mcp_results import tool_error_result as _tool_error_result
from app.application.dialog_snapshots import CONTEXT_CHANGED_REPLY_TEXT
from app.core.mcp_security import Principal
from app.infrastructure.mcp_inbox import get_reply_context
from app.models.domain import ReplyDraft

type JsonObject = dict[str, object]


async def _dialog_context_error_result(
    *, request_id: object, code: str, message: str, principal: Principal,
    session: AsyncSession, task_id: UUID | None = None, draft_id: UUID | None = None,
) -> JsonObject:
    await session.rollback()
    current_context = None
    details: JsonObject = {"sent": False, "current_context": None}
    if code == "context_changed":
        message = CONTEXT_CHANGED_REPLY_TEXT
    elif code == "context_unavailable":
        details["reason"] = message
    try:
        if "gate:inbox:read" not in principal.scopes:
            return _tool_error_result(
                request_id=request_id, code=code, message=message,
                details=details,
            )
        if task_id is None and draft_id is not None:
            scope = principal.access_scope
            task_id = await session.scalar(select(ReplyDraft.reply_task_id).where(
                ReplyDraft.id == draft_id,
                ReplyDraft.account_id.in_(scope.account_ids),
                ReplyDraft.project_id.in_(scope.project_ids),
            ))
        if task_id is not None:
            current_context = await get_reply_context(
                session=session, scope=principal.access_scope, task_id=task_id, limit=30,
                principal_subject=principal.subject,
            )
    except Exception:
        # A failed context read cannot turn a refusal into a send or leak DB details.
        await session.rollback()
    details["current_context"] = current_context
    return _tool_error_result(
        request_id=request_id, code=code, message=message,
        details=details,
    )
