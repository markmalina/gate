"""One volatile capability per process, one approved budget across all replicas."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextvars import Context
from uuid import UUID

from sqlalchemy import String, and_, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.acceptance_plan import (
    D2_PAIR,
    FOLLOWUP,
    MAX_SECONDS,
    REVIEW_SECONDS,
    TASK,
    AdmissionDenied,
    digest,
    require,
)
from app.application.acceptance_trial import MAX_TEXTS, render_trial, synthetic_text
from app.application.reply_sends import ReplySendError
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_dispatch import STOP_CODES, dispatch
from app.infrastructure.acceptance_followup import pair_history, unused
from app.infrastructure.acceptance_identity import TrialLifetime
from app.infrastructure.acceptance_owner import _reserve_seconds
from app.infrastructure.acceptance_queue import check_queue
from app.infrastructure.acceptance_text import _guards, _Owner, _pair, _read, check_window
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.infrastructure.sequence_notice import C6_SLOT
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    AuditLog,
    Conversation,
    Message,
    ReplyDraft,
    ReplyTask,
    SendAttempt,
)
from app.services.telegram import TelegramClient

_wait = asyncio.sleep

Authenticate = Callable[[], Awaitable[Principal]]


def _safe_reason(error: AdmissionDenied | ReplySendError) -> str:
    code = error.code if isinstance(error, ReplySendError) else str(error)
    return code if code in STOP_CODES else "unavailable"


def _event(row: AuditLog | None, kind: str) -> bool:
    return (
        row is not None
        and row.actor == ledger._ACTOR
        and row.action == f"{ledger._ACTOR}.{kind}"
    )


async def _progress(session: AsyncSession, decision: AuditLog, binding: AuditLog) -> str:
    """First unfinished step of this approval. A read never authorizes a retry."""
    fallback = "approved_check_receipts"
    plan = decision.metadata_.get("plan")
    review = binding.metadata_.get("review")
    if not all(
        isinstance(key, str) and re.fullmatch("[0-9a-f]{64}", key) for key in (plan, review)
    ):
        return fallback
    proposal = await session.get(AuditLog, run._proposal_id(str(review)))
    if proposal is None or not _event(proposal, "proposal"):
        return fallback
    if proposal.metadata_.get("plan") != review:
        return fallback
    raw = proposal.metadata_.get("drafts")
    if not isinstance(raw, str) or len(raw) >= 37 * MAX_TEXTS:
        return fallback
    try:
        drafts = tuple(UUID(item) for item in raw.split(","))
        expires = int(str(proposal.metadata_.get("expires")))
        review_until = int(str(proposal.metadata_.get("review_until")))
        sent = int(str(binding.metadata_.get("sent")))
    except ValueError:
        return fallback
    if len(set(drafts)) != len(drafts) or not 1 <= len(drafts) <= MAX_TEXTS:
        return fallback

    if not 0 < sent < review_until or expires - review_until != _reserve_seconds(drafts):
        return fallback
    kinds = ("attempt", "result", "projection", "projected")
    ids = [ledger._id(kind, draft) for draft in drafts for kind in kinds]
    events = {row.id: row for row in await session.scalars(
        select(AuditLog).where(AuditLog.id.in_(ids))
    )}
    rows = await session.execute(
        select(
            SendAttempt.reply_draft_id, SendAttempt.id, SendAttempt.status,
            SendAttempt.finished_at.is_not(None), SendAttempt.provider_message_id,
            and_(
                SendAttempt.account_id == ReplyDraft.account_id,
                SendAttempt.project_id == ReplyDraft.project_id,
                SendAttempt.reply_task_id == ReplyTask.id,
                SendAttempt.conversation_id == Conversation.id,
                SendAttempt.target_chat_id == Conversation.chat_id,
                SendAttempt.business_connection_id == Conversation.business_connection_id,
                SendAttempt.account_id == Conversation.account_id,
                SendAttempt.project_id == Conversation.project_id,
            ),
        )
        .select_from(SendAttempt)
        .outerjoin(ReplyDraft, ReplyDraft.id == SendAttempt.reply_draft_id)
        .outerjoin(ReplyTask, ReplyTask.id == ReplyDraft.reply_task_id)
        .outerjoin(Conversation, Conversation.id == ReplyTask.conversation_id)
        .where(SendAttempt.reply_draft_id.in_(drafts))
    )
    attempts = {row[0]: row for row in rows}
    incomplete = ""
    for index, draft in enumerate(drafts, 1):
        prior, result, pending, projected = (events.get(ledger._id(k, draft)) for k in kinds)
        attempt = attempts.get(draft)
        if not any((prior, result, pending, projected, attempt)):
            incomplete = incomplete or f"approved_{index}_unreserved"
            continue
        if incomplete or prior is None or not _event(prior, "reserved") or attempt is None:
            return fallback
        _, key, state, finished, provider_id, matches = attempt
        if not matches:
            return fallback
        received = provider_id is not None
        if received and (
            not re.fullmatch("[1-9][0-9]{0,9}", provider_id) or int(provider_id) >= 2**31
        ):
            return fallback
        marker = {"attempt": str(key)}
        if prior.metadata_ != {"plan": plan, **marker}:
            return fallback
        if result is None:
            if finished or received or state != "unknown" or pending or projected:
                return fallback
            incomplete = f"approved_{index}_reserved"
        elif not finished or result.metadata_ != prior.metadata_ or not _event(result, state):
            return fallback
        elif state in ("unknown", "rejected") and not (received or pending or projected):
            incomplete = f"approved_{index}_{state}"
        elif state != "sent" or not received or pending is None:
            return fallback
        elif not _event(pending, "projection_pending") or pending.metadata_ != marker:
            return fallback
        elif projected is None:
            incomplete = f"approved_{index}_projection_pending"
        elif not _event(projected, "projected") or projected.metadata_ != marker:
            return fallback
    return incomplete or "approved_texts_confirmed"


async def _pair_projections(
    session: AsyncSession, drafts: str, pair: dict[UUID, _Owner],
) -> bool:
    """Check both persisted messages in the reviewed order, without returning their text."""
    ru = TELEGRAM_MARK_RU_ACCOUNT_ID
    sender, recipient = pair[ru], str(pair[TELEGRAM_MARK_BY_ACCOUNT_ID].identity)
    keys = [UUID(key) for key in drafts.split(",")]
    rows = (await session.execute(
        select(
            SendAttempt.reply_draft_id, SendAttempt.reply_task_id, SendAttempt.conversation_id,
            Message.telegram_message_id,
        )
        .select_from(SendAttempt)
        .join(Message, and_(
            Message.account_id == SendAttempt.account_id,
            Message.project_id == SendAttempt.project_id,
            Message.chat_id == SendAttempt.target_chat_id,
            Message.business_connection_id == SendAttempt.business_connection_id,
            Message.payload["_gate_send_attempt_id"].as_string() == cast(SendAttempt.id, String),
        ))
        .where(
            SendAttempt.reply_draft_id.in_(keys),
            SendAttempt.account_id == ru,
            SendAttempt.project_id == DEFAULT_PROJECT_ID,
            SendAttempt.target_chat_id == recipient,
            SendAttempt.business_connection_id == sender.connection,
            Message.source == "gate-approved-draft",
            Message.direction == "outbound",
            Message.sender_id == str(sender.identity),
            Message.telegram_message_id > 0,
            cast(Message.telegram_message_id, String) == SendAttempt.provider_message_id,
            or_(*(and_(
                SendAttempt.reply_draft_id == key,
                Message.text == synthetic_text(D2_PAIR, position),
            ) for position, key in enumerate(keys, 1))),
        ).limit(3)
    )).all()
    return (
        len(rows) == 2 and {r[0] for r in rows} == set(keys)
        and len({(r[1], r[2]) for r in rows}) == 1
        and len({r[3] for r in rows}) == 2
    )


async def _pair_receipt(
    session: AsyncSession, offer: AuditLog, pair: dict[UUID, _Owner],
) -> str:
    """Verify the isolated run without reconstructing its capability or contacting Telegram."""
    incomplete = "reconcile"
    review = offer.metadata_.get("plan")
    if not (_event(offer, "offer") and isinstance(review, str)
            and re.fullmatch("[0-9a-f]{64}", review)):
        return incomplete
    kinds = ("decision", "binding", "notice", "notice_result", "halt", "revoke")
    keys = [ledger._id(kind, D2_PAIR) for kind in kinds]
    keys.append(run._proposal_id(review))
    rows = {r.id: r for r in await session.scalars(select(AuditLog).where(AuditLog.id.in_(keys)))}
    decision, binding, notice, result, halt, revoke, proposal = (rows.get(k) for k in keys)
    if halt or revoke or not (
        decision and _event(decision, "approved")
        and binding and _event(binding, "binding") and binding.metadata_.get("review") == review
        and proposal and _event(proposal, "proposal")
        and proposal.metadata_.get("assignment") == str(D2_PAIR)
        and notice and _event(notice, "notice")
        and notice.metadata_.get("plan") == decision.metadata_.get("plan")
        and notice.metadata_.get("owner") == digest(pair[TELEGRAM_MARK_RU_ACCOUNT_ID].identity)
        and result and _event(result, "notice_sent")
    ):
        return incomplete
    drafts = proposal.metadata_.get("drafts")
    attempt = notice.metadata_.get("attempt")
    message = result.metadata_.get("provider_message_id")
    if not (
        isinstance(drafts, str) and drafts.count(",") == 1
        and isinstance(attempt, str) and result.metadata_.get("attempt") == attempt
        and isinstance(message, str) and re.fullmatch("[1-9][0-9]{0,9}", message)
        and int(message) < 2**31
    ):
        return incomplete
    try:
        if str(UUID(attempt)) != attempt:
            return incomplete
    except ValueError:
        return incomplete
    if await _progress(session, decision, binding) != "approved_texts_confirmed":
        return incomplete
    if not await _pair_projections(session, drafts, pair):
        return incomplete
    return "texts_and_notice_confirmed"


class TrialSupervisor:
    """Never recreate a capability from a preview, fingerprint or journal entry."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        telegram: TelegramClient,
    ) -> None:
        self._factory = factory
        self._settings = settings
        self._telegram = telegram
        self._guard = asyncio.Lock()
        self._closing = False
        self._task: asyncio.Task[str] | None = None
        self._pending: run.Execution | None = None

    async def preview(
        self, drafts: tuple[UUID, ...], authenticate: Authenticate, lifetime: TrialLifetime
    ) -> str:
        principal = await authenticate()
        require("gate:drafts:write" in principal.scopes, "scope_denied")
        async with self._guard:
            require(not self._closing, "closing")
            async with self._factory.begin() as session:
                # The same advisory lock orders all replicas, activation and revocation.
                now = await run._now(session)
                task, previous = await unused(session, drafts, now)
                require(lifetime.expires > now, "expired")
                if self._task is not None and not self._task.done():
                    pending = self._pending
                    require(pending is not None, "busy")
                    assert pending is not None
                    pending.check(principal)
                    require(drafts == tuple(a.draft for a in pending.plan.actions), "busy")
                    # Re-read the exact same preview. Never replace the original
                    # proof, authentication callback, snapshot or deadline.
                    current = await run.rebuild(session, pending.plan.fingerprint())
                    return render_trial(current)
                spent = {previous}
                if task == D2_PAIR:
                    # Both predecessor decisions were validated under the ordered locks.
                    binding = await session.get(AuditLog, ledger._id("binding", TASK))
                    if binding is None:
                        raise AdmissionDenied("binding_mismatch")
                    spent.add(binding.metadata_["review"])
                proposals = await session.scalars(
                    select(AuditLog.metadata_).where(
                        AuditLog.actor == ledger._ACTOR,
                        AuditLog.action == ledger._ACTOR + ".proposal",
                    )
                )
                for proposal in proposals:
                    end = int(proposal.get("review_until", "0")) or int(proposal["expires"])
                    if end > now and proposal.get("plan") not in spent:
                        retired = await session.get(AuditLog, run.retirement_id(proposal["plan"]))
                        require(
                            retired is not None and retired.actor == ledger._ACTOR
                            and retired.action == ledger._ACTOR + ".retired",
                            "busy",
                        )
                execution, preview = await run.prepare(
                    session, principal, drafts, review_expiry=lifetime.expires
                )
                # No live proposal survives a failed local check. The worker repeats
                # all checks after owner ingress and under the final reservation lock.
                pair = await _pair(session)
                sender = SqlTelegramReplySender(
                    session=session, telegram=self._telegram, settings=self._settings,
                )
                for action in execution.plan.actions:
                    snapshot = await _read(session, action.draft, pair)
                    require(snapshot.action == action, "step_mismatch")
                    await _guards(sender, snapshot, pair[action.sender])
            # No request object, checked-out connection, token on disk or global retry.
            require(not self._closing, "closing")
            self._pending = execution
            self._task = asyncio.create_task(
                self._watch(execution, authenticate), name="owner-trial", context=Context()
            )
            return preview

    async def _watch(self, execution: run.Execution, authenticate: Authenticate) -> str:
        task = execution.plan.task
        approved = False
        reasons: list[str] = []
        try:
            async with asyncio.timeout(REVIEW_SECONDS + MAX_SECONDS):
                while True:
                    async with self._factory.begin() as session:
                        decision = await ledger._locked(session, task)
                        if await session.get(AuditLog, ledger._id("revoke", task)) is not None:
                            return "revoked"
                        now = await run._now(session)
                        if decision is not None:
                            approved = True
                            active = await run.approved_execution(session, execution, decision)
                            remaining = active.plan.expires - now
                            if remaining <= 0:
                                reasons.append("expired")
                                return "expired"
                            break
                        remaining = execution.plan.review_until - now
                        if remaining <= 0:
                            return "expired"
                    await _wait(min(15, remaining))
                async with asyncio.timeout(min(remaining, MAX_SECONDS)):
                    return await dispatch(
                        self._factory, active, self._settings, self._telegram,
                        authenticate=authenticate, on_stop=reasons.append,
                    )
        except TimeoutError:
            reasons.append("worker_timeout")
            return "unknown"
        except Exception:
            reasons.append("approval_error" if approved else "worker_error")
            # Lost acknowledgement or a failed check never schedules a second attempt.
            return "unknown"
        finally:
            self._pending = None
            if approved and reasons:
                await self._record_stop(execution, reasons[0])

    async def _record_stop(self, execution: run.Execution, code: str) -> None:
        """A separate bounded transaction. Never store payloads or exception strings."""
        if code not in STOP_CODES:
            return
        task = execution.plan.task
        try:
            async with asyncio.timeout(5), self._factory.begin() as session:
                decision = await ledger._locked(session, task)
                key = ledger._id("halt", task)
                if decision is None or await session.get(AuditLog, key) is not None:
                    return
                binding = await session.get(AuditLog, ledger._id("binding", task))
                if not binding or binding.metadata_.get("review") != execution.plan.fingerprint():
                    return
                session.add(ledger._event(key, "halt", code=code, plan=decision.metadata_["plan"]))
        except Exception:
            # Lost telemetry cannot turn into a second dispatch.
            return

    async def diagnostics(self) -> str:
        """A current owner-only DB check, isolated from the historical outcome."""
        try:
            async with asyncio.timeout(4), self._factory.begin() as session:
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                pair = await _pair(session)
                ru, by = TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID
                queue = await check_queue(session, ru, pair[by].identity, pair[ru].label)
                state = f"ru_by={queue}"
                await check_queue(session, by, pair[ru].identity, pair[by].label)
                task = FOLLOWUP
                offer = await session.get(AuditLog, ledger._id("offer", D2_PAIR))
                if offer is not None:
                    task = D2_PAIR
                    outcome = await _pair_receipt(session, offer, pair)
                    slot = "unused" if await session.get(AuditLog, C6_SLOT) is None else "used"
                    state += f" d2_pair={outcome} c6_slot={slot}"
                halt = await session.get(AuditLog, ledger._id("halt", task))
                if not halt or not _event(halt, "halt"):
                    return state
                try:
                    result = await self._inspect_halted(session, halt, pair, task)
                except (AdmissionDenied, ReplySendError) as error:
                    result = _safe_reason(error)
                if task == FOLLOWUP:
                    try:
                        await pair_history(session, await run._now(session))
                    except AdmissionDenied:
                        pass
                    else:
                        state += " pair_history=checked"
                return f"{state} drafts={result}"
        except (AdmissionDenied, ReplySendError) as error:
            return _safe_reason(error)
        except Exception:
            return "unknown"

    async def _inspect_halted(
        self, session: AsyncSession, halt: AuditLog, pair: dict[UUID, _Owner],
        task: UUID,
    ) -> str:
        """Current checks only. No proof, decision mutation, provider probe or retry."""
        decision = await session.get(AuditLog, ledger._id("decision", task))
        binding = await session.get(AuditLog, ledger._id("binding", task))
        if (
            not decision or not _event(decision, "approved")
            or not binding or not _event(binding, "binding")
            or halt.metadata_.get("plan") != decision.metadata_.get("plan")
            or await session.get(AuditLog, ledger._id("revoke", task)) is not None
            or await _progress(session, decision, binding) != "approved_1_unreserved"
        ):
            return "unavailable"
        proposal = await session.get(AuditLog, run._proposal_id(binding.metadata_["review"]))
        if not proposal or proposal.metadata_.get("assignment") != str(task):
            return "unavailable"
        drafts = proposal.metadata_["drafts"].split(",")
        require(len(drafts) == 2)
        sender = SqlTelegramReplySender(
            session=session, telegram=self._telegram, settings=self._settings,
        )
        now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
        for key in drafts:
            snapshot = await _read(session, UUID(key), pair)
            require(snapshot.action.sender == TELEGRAM_MARK_RU_ACCOUNT_ID)
            await _guards(sender, snapshot, pair[snapshot.action.sender])
            check_window(snapshot, now)
        return "checked_2"

    async def status(self) -> str:
        """Bounded indexed reads, no locks, proposal scan, content or recovery of proof."""
        keys = ("revoke", "decision", "notice", "notice_result", "binding", "halt")
        async with self._factory() as session:
            task = TASK
            for candidate in (D2_PAIR, FOLLOWUP):
                if (self._pending is not None and self._pending.plan.task == candidate) or (
                    await session.scalar(select(AuditLog.id).where(AuditLog.id.in_(
                        [ledger._id(k, candidate) for k in (*keys, "offer")]
                    ))) is not None
                ):
                    task = candidate
                    break
            events = {row.id: row for row in await session.scalars(
                select(AuditLog).where(AuditLog.id.in_([ledger._id(key, task) for key in keys]))
            )}
            if _event(events.get(ledger._id("revoke", task)), "revoked"):
                return "revoked"
            if _event(events.get(ledger._id("notice_result", task)), "notice_sent"):
                return "notice_confirmed"
            if _event(events.get(ledger._id("notice", task)), "notice"):
                return "notice_unconfirmed"
            decision = events.get(ledger._id("decision", task))
            if decision is not None and _event(decision, "approved"):
                binding = events.get(ledger._id("binding", task))
                if binding is not None and _event(binding, "binding"):
                    state = await _progress(session, decision, binding)
                    halt = events.get(ledger._id("halt", task))
                    if halt and _event(halt, "halt") and state.endswith("_unreserved"):
                        code = halt.metadata_.get("code")
                        if (isinstance(code, str) and code in STOP_CODES
                                and halt.metadata_.get("plan") == decision.metadata_.get("plan")):
                            return f"{state}_{code}"
                    return state
                return "approved_check_receipts"
            if events:
                return "unknown"
            execution = self._pending
            if execution is None:
                # The worker may live on a different replica or have been lost.
                if task == D2_PAIR:
                    return "offer_consumed"
                return "no_decision"
            if execution.plan.review_until <= await run._now(session):
                return "expired"
            return "pending_here"

    async def stop(self) -> None:
        self._closing = True
        async with self._guard:
            pending, self._pending = self._pending, None
            job = self._task
            if job is not None and not job.done():
                job.cancel()
                drain = asyncio.gather(job, return_exceptions=True)
                interrupted = False
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError:
                        interrupted = True
                if pending is not None:
                    async with self._factory.begin() as session:
                        await run.retire(session, pending.plan)
                if interrupted:
                    raise asyncio.CancelledError
