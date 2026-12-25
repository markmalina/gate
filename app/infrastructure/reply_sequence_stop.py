"""An owner stop changes one consent journal and never calls Telegram."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.mcp_security import Principal
from app.infrastructure.dialog_snapshots import lock_dialog_ingress
from app.infrastructure.reply_sequence_state import KEY
from app.models.domain import AuditLog, Conversation, ReplyDraft, ReplyTask, SendAttempt


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    request_id: UUID
    reply_task_id: UUID
    sequence_id: UUID
    expected_account: Literal["RU", "BY"]
    expected_recipient_chat_id: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    intent: Literal["stop"]


class Unavailable(Exception):
    """Same answer across missing, replaced outside scope and unauthorized."""


async def stop(
    session: AsyncSession, principal: Principal, request: StopRequest,
) -> dict[str, Any]:
    scope = principal.access_scope
    if not scope.is_explicit or "gate:messages:send" not in principal.scopes:
        raise Unavailable
    await lock_dialog_ingress(session)
    identifier = str(request.sequence_id)
    rows = (await session.execute(
        select(ReplyDraft, SendAttempt)
        .join(ReplyTask, ReplyTask.id == ReplyDraft.reply_task_id)
        .join(Conversation, Conversation.id == ReplyDraft.conversation_id)
        .outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id)
        .where(
            ReplyDraft.reply_task_id == request.reply_task_id,
            ReplyDraft.account_id.in_(scope.account_ids),
            ReplyDraft.project_id.in_(scope.project_ids),
            Conversation.chat_id == request.expected_recipient_chat_id,
            ReplyTask.conversation_id == ReplyDraft.conversation_id,
            ReplyTask.project_id == ReplyDraft.project_id,
            ReplyTask.account_id == ReplyDraft.account_id,
            Conversation.account_id == ReplyDraft.account_id,
            ReplyDraft.prompt_context[KEY]["id"].as_string() == identifier,
        )
        .order_by(ReplyDraft.id).with_for_update(of=ReplyDraft)
        .execution_options(populate_existing=True)
    )).all()
    if not 1 <= len(rows) <= 50:
        raise Unavailable
    first = rows[0][0]
    positions: set[int] = set()
    links: set[str] = set()
    binding = {
        "workspace_id": scope.workspace_id, "principal_subject": principal.subject,
        "expected_account": request.expected_account,
        "expected_recipient_chat_id": request.expected_recipient_chat_id,
    }
    for draft, attempt in rows:
        meta = draft.prompt_context[KEY]
        if (
            draft.project_id != first.project_id or draft.account_id != first.account_id
            or draft.conversation_id != first.conversation_id
            or meta.get("size") != len(rows) or type(meta.get("position")) is not int
            or any(meta.get(k) != v for k, v in binding.items())
            or (attempt is not None and (
                attempt.principal_subject != principal.subject
                or attempt.target_chat_id != request.expected_recipient_chat_id
                or attempt.reply_task_id != request.reply_task_id
                or attempt.account_id != draft.account_id or attempt.project_id != draft.project_id
                or attempt.conversation_id != draft.conversation_id
            ))
        ):
            raise Unavailable
        positions.add(meta["position"])
        if meta.get("continued_by"):
            links.add(meta["continued_by"])
    if positions != set(range(len(rows))) or len(links) > 1:
        raise Unavailable
    child = next(iter(links), None)
    if child:
        visible = await session.scalar(select(ReplyDraft.id).where(
            ReplyDraft.reply_task_id == first.reply_task_id,
            ReplyDraft.project_id == first.project_id, ReplyDraft.account_id == first.account_id,
            ReplyDraft.conversation_id == first.conversation_id,
            ReplyDraft.prompt_context[KEY]["id"].as_string() == child,
            ReplyDraft.prompt_context[KEY]["continues_sequence_id"].as_string() == identifier,
            *(ReplyDraft.prompt_context[KEY][k].as_string() == v for k, v in binding.items()),
        ))
        if not visible:
            raise Unavailable

    marker = sha256(json.dumps([
        principal.subject, scope.workspace_id, str(request.request_id)
    ]).encode()).hexdigest()
    prior = await session.scalar(select(AuditLog.metadata_).where(
        AuditLog.action == "reply_sequence_owner_stop",
        AuditLog.metadata_["marker"].as_string() == marker,
    ))
    if prior and prior.get("sequence_id") != identifier:
        raise Unavailable
    counts = dict.fromkeys(("sent", "stopped", "failed", "in_flight", "unknown"), 0)
    changed = 0
    now = datetime.now(UTC).isoformat()
    for draft, attempt in rows:
        context = draft.prompt_context
        meta = context[KEY]
        if attempt and attempt.status == "sent":
            proven = attempt.finished_at and attempt.provider_message_id
            counts["sent" if proven else "unknown"] += 1
            continue
        if not child and not prior and meta.get("state") == "scheduled" and not meta.get(
            "stop_reason"
        ):
            draft.prompt_context = {**context, KEY: {
                **meta, "state": "cancelled", "stop_reason": "owner_cancelled",
                "error_code": "owner_cancelled", "auto_resume": False, "stopped_at": now,
            }}
            changed += 1
        if not attempt:
            counts["stopped"] += 1
        elif attempt.status in ("sending", "reserved"):
            counts["in_flight"] += 1
        elif attempt.status == "failed":
            counts["failed"] += 1
        else:
            counts["unknown"] += 1
    if not prior:
        session.add(AuditLog(
            actor="gate", action="reply_sequence_owner_stop", account_id=first.account_id,
            project_id=first.project_id,
            metadata_={"sequence_id": identifier, "marker": marker, "changed": changed},
        ))
    await session.flush()
    return {
        "sequence_id": identifier, "continued_by": child,
        "state": "replaced" if child else "sent" if counts["sent"] == len(rows) else "stopped",
        "auto_resume": False, "idempotent_replay": bool(prior),
        **{k + "_count": v for k, v in counts.items()},
    }
