"""Fixed owner trials only. An earlier budget is never restored or reused."""

import re
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import (
    D2_PAIR,
    FOLLOWUP,
    MAX_SECONDS,
    TASK,
    AdmissionDenied,
    require,
)
from app.application.dialog_snapshots import REVISION_KEY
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
PAIR_INPUT = f"Gate #1008 · D2 · {D2_PAIR}"


async def _history(
    session: AsyncSession, task: UUID, decision: AuditLog, now: int
) -> tuple[str, int, tuple[UUID, ...], UUID]:
    """Read-only. Activation uses the same checks under the ordered task locks."""
    require(
        decision.actor == ledger._ACTOR and decision.action == ledger._ACTOR + ".approved",
        "already_decided",
    )
    binding = await session.get(AuditLog, ledger._id("binding", task))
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
        and meta.get("assignment", str(TASK)) == str(task)
        and 0 < sent < until
        and now > end
        and expires - until == _reserve_seconds(old)
        and bool(re.fullmatch("[0-9a-f]{64}", str(decision.metadata_.get("plan"))))
        and 0 <= decision.created_at.timestamp() - sent < 900,
        "already_decided",
    )
    keys = [ledger._id(k, task) for k in ("notice", "notice_result", "revoke")]
    keys.extend(
        ledger._id(k, d)
        for d in old
        for k in ("attempt", "result", "projection", "projected")
    )
    require(
        await session.scalar(select(AuditLog.id).where(AuditLog.id.in_(keys))) is None,
        "already_decided",
    )
    require(
        await session.scalar(
            select(SendAttempt.id).where(SendAttempt.reply_draft_id.in_(old))
        )
        is None,
        "already_decided",
    )
    previous = (
        await session.scalars(select(ReplyDraft.trigger_message_id).where(ReplyDraft.id.in_(old)))
    ).all()
    require(len(previous) == 2 and len(set(previous)) == 1, "already_decided")
    if not isinstance(previous[0], UUID):
        raise AdmissionDenied("already_decided")
    return review, end, old, previous[0]


async def pair_history(
    session: AsyncSession, now: int
) -> tuple[str, int, tuple[UUID, ...], set[UUID]]:
    first = await session.get(AuditLog, ledger._id("decision", TASK))
    second = await session.get(AuditLog, ledger._id("decision", FOLLOWUP))
    halt = await session.get(AuditLog, ledger._id("halt", FOLLOWUP))
    if first is None or second is None or halt is None:
        raise AdmissionDenied("already_decided")
    _, end, old, trigger = await _history(session, TASK, first, now)
    review, cutoff, prior, source = await _history(session, FOLLOWUP, second, now)
    require(
        halt.actor == ledger._ACTOR and halt.action == ledger._ACTOR + ".halt"
        and halt.metadata_ == {"code": "sequence_busy", "plan": second.metadata_.get("plan")}
        and first.metadata_ != second.metadata_
        and len(set(old + prior)) == 4 and source != trigger and end < cutoff,
        "already_decided",
    )
    return review, cutoff, old + prior, {trigger, source}


async def _fresh(
    session: AsyncSession, drafts: tuple[UUID, ...], end: int, control: str,
    old: tuple[UUID, ...], previous: set[UUID],
) -> None:
    require(
        len(drafts) == len(set(drafts)) == 2 and not set(old).intersection(drafts),
        "already_decided",
    )
    keys = [
        ledger._id(k, d) for d in drafts
        for k in ("attempt", "result", "projection", "projected")
    ]
    require(
        await session.scalar(select(AuditLog.id).where(AuditLog.id.in_(keys))) is None
        and await session.scalar(
            select(SendAttempt.id).where(SendAttempt.reply_draft_id.in_(drafts))
        ) is None,
        "already_decided",
    )
    cutoff = datetime.fromtimestamp(end, UTC)
    current = (
        await session.scalars(
            select(Message.id)
            .join(ReplyDraft, ReplyDraft.trigger_message_id == Message.id)
            .where(
                ReplyDraft.id.in_(drafts),
                ReplyDraft.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID,
                ReplyDraft.created_at > cutoff,
                Message.text == control,
                Message.created_at > cutoff,
                Message.created_at <= ReplyDraft.created_at,
                Message.received_at.is_(None) | (Message.received_at > cutoff),
                Message.direction == "inbound",
            )
        )
    ).all()
    require(
        len(current) == 2 and len(set(current)) == 1 and not previous.intersection(current),
        "fresh_input_required",
    )
    if control == PAIR_INPUT:
        rows = (await session.execute(
            select(ReplyDraft.reply_task_id, ReplyDraft.prompt_context[REVISION_KEY].as_string())
            .where(ReplyDraft.id.in_(drafts))
        )).all()
        require(len(rows) == 2 and rows[0] == rows[1] and bool(rows[0][1]), "fresh_input_required")


async def unused(session: AsyncSession, drafts: tuple[UUID, ...], now: int) -> tuple[UUID, str]:
    prior = await ledger._locked(session, TASK)
    second = await ledger._locked(session, FOLLOWUP)
    third = await ledger._locked(session, D2_PAIR)
    keys = [
        ledger._id(k, D2_PAIR)
        for k in ("revoke", "decision", "binding", "notice", "notice_result", "halt")
    ]
    if second is None:
        keys.append(ledger._id("offer", D2_PAIR))
        keys.extend(
            ledger._id(k, FOLLOWUP)
            for k in ("revoke", "decision", "binding", "notice", "notice_result", "halt")
        )
    if prior is None:
        keys.extend([ledger._id(k, TASK) for k in ("decision", "binding", "revoke")])
    require(
        third is None
        and await session.scalar(select(AuditLog.id).where(AuditLog.id.in_(keys))) is None,
        "already_decided",
    )
    if second is not None:
        review, end, old, sources = await pair_history(session, now)
        await _fresh(session, drafts, end, PAIR_INPUT, old, sources)
        return D2_PAIR, review
    if prior is None:
        return TASK, ""
    review, end, old, source = await _history(session, TASK, prior, now)
    await _fresh(session, drafts, end, CONTROL_TEXT, old, {source})
    return FOLLOWUP, review
