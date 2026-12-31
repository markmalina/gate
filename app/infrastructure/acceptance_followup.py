"""One fixed second trial. Never unlock an existing decision or derive a third one."""

import re
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import FOLLOWUP, MAX_SECONDS, TASK, AdmissionDenied, require
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure.acceptance_owner import _reserve_seconds
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    AuditLog,
    Message,
    ReplyDraft,
    SendAttempt,
)

CONTROL_TEXT = f"Gate #1008 · D2 · {FOLLOWUP}"


async def eligible(
    session: AsyncSession, decision: AuditLog, drafts: tuple[UUID, ...], now: int
) -> str:
    """Called under both task locks at preparation and again at activation."""
    require(len(drafts) == len(set(drafts)) == 2, "already_decided")
    binding = await session.get(AuditLog, ledger._id("binding", TASK))
    if (
        binding is None
        or binding.actor != ledger._ACTOR
        or binding.action != ledger._ACTOR + ".binding"
    ):
        raise AdmissionDenied("already_decided")
    review = binding.metadata_.get("review")
    if not isinstance(review, str) or not re.fullmatch("[0-9a-f]{64}", review):
        raise AdmissionDenied("already_decided")
    proposal = await session.get(AuditLog, uuid5(TASK, "proposal/" + review))
    if (
        proposal is None
        or proposal.actor != ledger._ACTOR
        or proposal.action != ledger._ACTOR + ".proposal"
    ):
        raise AdmissionDenied("already_decided")
    meta = proposal.metadata_
    try:
        sent = int(binding.metadata_["sent"])
        until = int(meta["review_until"])
        expires = int(meta["expires"])
        old = tuple(UUID(item) for item in meta["drafts"].split(","))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AdmissionDenied("already_decided") from None
    end = sent + MAX_SECONDS
    require(
        meta.get("plan") == review
        and len(old) == len(set(old)) == 2
        and not set(old).intersection(drafts)
        and 0 < sent < until
        and now > end
        and expires - until == _reserve_seconds(old)
        and bool(re.fullmatch("[0-9a-f]{64}", str(decision.metadata_.get("plan"))))
        and 0 <= decision.created_at.timestamp() - sent < 900,
        "already_decided",
    )
    keys = [ledger._id(k, TASK) for k in ("notice", "notice_result", "revoke")]
    keys.extend(
        ledger._id(k, d)
        for d in old + drafts
        for k in ("attempt", "result", "projection", "projected")
    )
    require(
        await session.scalar(select(AuditLog.id).where(AuditLog.id.in_(keys))) is None,
        "already_decided",
    )
    require(
        await session.scalar(
            select(SendAttempt.id).where(SendAttempt.reply_draft_id.in_(old + drafts))
        )
        is None,
        "already_decided",
    )
    previous = (
        await session.scalars(select(ReplyDraft.trigger_message_id).where(ReplyDraft.id.in_(old)))
    ).all()
    cutoff = datetime.fromtimestamp(end, UTC)
    current = (
        await session.scalars(
            select(Message.id)
            .join(ReplyDraft, ReplyDraft.trigger_message_id == Message.id)
            .where(
                ReplyDraft.id.in_(drafts),
                ReplyDraft.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID,
                ReplyDraft.created_at > cutoff,
                Message.text == CONTROL_TEXT,
                Message.created_at > cutoff,
                Message.created_at <= ReplyDraft.created_at,
                Message.received_at.is_(None) | (Message.received_at > cutoff),
                Message.direction == "inbound",
            )
        )
    ).all()
    require(
        len(previous) == len(current) == 2
        and len(set(current)) == 1
        and len(set(previous)) == 1
        and not set(previous).intersection(current),
        "fresh_input_required",
    )
    return review


async def unused(session: AsyncSession, drafts: tuple[UUID, ...], now: int) -> tuple[UUID, str]:
    prior = await ledger._locked(session, TASK)
    second = await ledger._locked(session, FOLLOWUP)
    keys = [
        ledger._id("revoke", TASK),
        ledger._id("revoke", FOLLOWUP),
        ledger._id("decision", FOLLOWUP),
        ledger._id("binding", FOLLOWUP),
        ledger._id("notice", FOLLOWUP),
        ledger._id("notice_result", FOLLOWUP),
    ]
    if prior is None:
        keys.extend([ledger._id("decision", TASK), ledger._id("binding", TASK)])
    require(
        second is None
        and await session.scalar(select(AuditLog.id).where(AuditLog.id.in_(keys))) is None,
        "already_decided",
    )
    if prior is None:
        return TASK, ""
    return FOLLOWUP, await eligible(session, prior, drafts, now)
