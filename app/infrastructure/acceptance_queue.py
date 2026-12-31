"""Owner trial queue check. Never reschedule, rewrite or claim earlier drafts."""

from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import require
from app.models.domain import DEFAULT_PROJECT_ID, Conversation, ReplyDraft, ReplyTask, SendAttempt


async def check_queue(session: AsyncSession, account: UUID, peer: int, label: str) -> str:
    """One snapshot. A completed delivery may still have the original scheduled metadata."""
    seq = ReplyDraft.prompt_context["reply_sequence"]
    number = SendAttempt.provider_message_id
    delivered = (
        select(SendAttempt.id)
        .select_from(SendAttempt)
        .join(ReplyTask, ReplyTask.id == SendAttempt.reply_task_id)
        .join(Conversation, Conversation.id == ReplyTask.conversation_id)
        .where(
            SendAttempt.reply_draft_id == ReplyDraft.id,
            SendAttempt.reply_task_id == ReplyDraft.reply_task_id,
            SendAttempt.conversation_id == ReplyDraft.conversation_id,
            SendAttempt.conversation_id == Conversation.id,
            SendAttempt.account_id == account,
            ReplyTask.account_id == account,
            Conversation.account_id == account,
            ReplyDraft.project_id == DEFAULT_PROJECT_ID,
            SendAttempt.project_id == ReplyDraft.project_id,
            ReplyTask.project_id == ReplyDraft.project_id,
            Conversation.project_id == ReplyDraft.project_id,
            Conversation.chat_id == str(peer),
            SendAttempt.target_chat_id == str(peer),
            SendAttempt.business_connection_id == Conversation.business_connection_id,
            func.length(func.trim(SendAttempt.business_connection_id)) > 0,
            SendAttempt.account_label == label,
            seq["expected_account"].as_string() == label,
            seq["workspace_id"].as_string() == "mark-personal",
            seq["principal_subject"].as_string() == SendAttempt.principal_subject,
            func.length(func.trim(SendAttempt.principal_subject)) > 0,
            SendAttempt.status == "sent",
            SendAttempt.finished_at.is_not(None),
            number.regexp_match("^[1-9][0-9]{0,9}$"),
            or_(func.length(number) < 10, number.collate("C") <= "2147483647"),
        )
        .correlate(ReplyDraft)
        .exists()
    )
    # One attempt per draft is enforced by uq_send_attempts_reply_draft_id.
    # NULL means no scheduled rows. An unproven row anywhere blocks the entire tail.
    complete = await session.scalar(
        select(func.bool_and(delivered)).select_from(ReplyDraft).where(
            ReplyDraft.account_id == account,
            seq["state"].as_string() == "scheduled",
            seq["expected_recipient_chat_id"].as_string() == str(peer),
        )
    )
    require(complete is not False, "sequence_busy")
    prior = await session.scalar(
        select(SendAttempt.id)
        .where(
            SendAttempt.account_id == account,
            SendAttempt.target_chat_id == str(peer),
            SendAttempt.status.in_(("reserved", "sending", "unknown")),
        )
        .limit(1)
    )
    require(prior is None, "peer_busy")
    return "settled" if complete else "empty"
