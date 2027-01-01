"""One private Gate #1008 run. No MCP registration and no provider credentials.

The Work capability lives only in the trusted executor. Restart loses it; a
different process cannot mint a replacement from the journal or trial UUID.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import (
    D2_PAIR,
    FOLLOWUP,
    MAX_SECONDS,
    NOTICE,
    TASK,
    AcceptancePlan,
    AdmissionDenied,
    digest,
    executor,
    require,
)
from app.application.acceptance_trial import render_trial, validate_trial
from app.application.telegram_ack import clean_success, text_receipt_matches
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure.acceptance_followup import unused
from app.infrastructure.acceptance_owner import (
    apply_owner_receipt,
    prepare_trial,
    rebuild_trial,
    stop_trial,
)
from app.infrastructure.acceptance_text import _check_live, _pair
from app.infrastructure.dialog_snapshots import lock_dialog_ingress
from app.models.domain import DEFAULT_PROJECT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID, AuditLog, Project


@dataclass(frozen=True, repr=False)
class Execution:
    plan: AcceptancePlan
    proof: bytes

    def check(self, principal: Principal) -> None:
        _check_plan(self.plan)
        require(
            self.plan.worker == executor(principal, self.proof)
            and DEFAULT_PROJECT_ID in principal.access_scope.project_ids,
            "execution_changed",
        )


def _check_plan(plan: AcceptancePlan) -> None:
    validate_trial(plan)
    require(
        plan.task in (TASK, FOLLOWUP, D2_PAIR) and bool(plan.notice_owner_sha256),
        "wrong_assignment",
    )


def _proposal_id(fingerprint: str) -> UUID:
    return uuid5(TASK, "proposal/" + fingerprint)


async def _now(session: AsyncSession) -> int:
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    return int(now.timestamp())


async def prepare(
    session: AsyncSession,
    principal: Principal,
    drafts: tuple[UUID, ...],
    *,
    review_expiry: int | None = None,
) -> tuple[Execution, str]:
    """Server-only. Return only the rendered second element to the owner."""
    task, _ = await unused(session, drafts, await _now(session))
    require(task == TASK or review_expiry is not None, "review_required")
    proof = secrets.token_bytes(32)
    plan = await prepare_trial(
        session,
        principal=principal,
        proof=proof,
        task=task,
        drafts=drafts,
        expires=await _now(session) + MAX_SECONDS if review_expiry is None else review_expiry,
        review=review_expiry is not None,
    )
    execution = Execution(plan, proof)
    execution.check(principal)
    fingerprint = plan.fingerprint()
    if task == D2_PAIR:
        key = ledger._id("offer", task)
        require(await session.get(AuditLog, key) is None, "already_offered")
        session.add(ledger._event(key, "offer", plan=fingerprint))
    # Draft references are internal. No text, recipient, connection or raw proof.
    session.add(
        ledger._event(
            _proposal_id(fingerprint),
            "proposal",
            plan=fingerprint,
            assignment=str(task),
            worker=plan.worker,
            expires=str(plan.expires),
            review_until=str(plan.review_until),
            drafts=",".join(str(item.draft) for item in plan.actions),
        )
    )
    await session.flush()
    return execution, render_trial(plan)


def retirement_id(fingerprint: str) -> UUID:
    return ledger._id("retired", _proposal_id(fingerprint))


async def retire(session: AsyncSession, plan: AcceptancePlan) -> None:
    """Close only an undecided review on clean shutdown. Never reset a budget."""
    if await ledger._locked(session, plan.task) is not None:
        return
    key = retirement_id(plan.fingerprint())
    if await session.get(AuditLog, key) is None:
        session.add(ledger._event(key, "retired"))
        await session.flush()


async def rebuild(session: AsyncSession, fingerprint: str) -> AcceptancePlan:
    """Only reconstruct an unspent proposal. This never supplies a worker proof."""
    require(await session.get(AuditLog, retirement_id(fingerprint)) is None, "review_retired")
    row = await session.get(AuditLog, _proposal_id(fingerprint))
    require(
        row is not None
        and row.actor == ledger._ACTOR
        and row.action == ledger._ACTOR + ".proposal"
        and row.metadata_.get("plan") == fingerprint,
        "proposal_missing",
    )
    assert row is not None
    data = row.metadata_
    drafts = tuple(UUID(item) for item in data["drafts"].split(","))
    task, _ = await unused(session, drafts, await _now(session))
    require(data.get("assignment", str(TASK)) == str(task), "assignment_mismatch")
    if task == D2_PAIR:
        offer = await session.get(AuditLog, ledger._id("offer", task))
        require(
            offer is not None and offer.actor == ledger._ACTOR
            and offer.action == ledger._ACTOR + ".offer"
            and offer.metadata_ == {"plan": fingerprint}
            and int(data.get("review_until", "0")) > 0,
            "assignment_mismatch",
        )
    plan = await rebuild_trial(
        session,
        worker=data["worker"],
        task=task,
        expires=int(data["expires"]),
        review=bool(int(data.get("review_until", "0"))),
        drafts=drafts,
    )
    _check_plan(plan)
    require(
        plan.fingerprint() == fingerprint
        and plan.review_until == int(data.get("review_until", "0")),
        "proposal_changed",
    )
    return plan


async def approved_execution(
    session: AsyncSession, execution: Execution, decision: AuditLog
) -> Execution:
    """Recheck the journal binding using only the original in-memory execution."""
    plan = execution.plan
    if plan.review_until:
        row = await session.get(AuditLog, ledger._id("binding", plan.task))
        require(
            row is not None and row.actor == ledger._ACTOR
            and row.action == ledger._ACTOR + ".binding"
            and row.metadata_.get("review") == plan.fingerprint(),
            "binding_mismatch",
        )
        assert row is not None
        plan = plan.bind(int(row.metadata_["sent"]))
    require(decision.metadata_ == {"plan": plan.fingerprint()}, "decision_mismatch")
    return Execution(plan, execution.proof)


async def approve(session: AsyncSession, receipt_id: UUID, fingerprint: str) -> None:
    """Trusted ingress. The hash selects a preview; it cannot grant consent."""
    plan = await rebuild(session, fingerprint)
    await apply_owner_receipt(session, receipt_id=receipt_id, plan=plan)


async def stop(session: AsyncSession, receipt_id: UUID) -> None:
    await stop_trial(session, receipt_id=receipt_id, task=TASK)
    await ledger.revoke(session, FOLLOWUP)
    await ledger.revoke(session, D2_PAIR)


@dataclass(frozen=True, repr=False)
class Notice:
    attempt: UUID
    owner: int
    task: UUID = TASK

    def confirmed(self, response: object) -> bool:
        if not isinstance(response, dict) or not clean_success(response):
            return False
        msg = response.get("result")
        if not isinstance(msg, dict) or not isinstance(msg.get("chat"), dict):
            return False
        chat = msg["chat"]
        return (
            type(msg.get("message_id")) is int
            and msg["message_id"] > 0
            and chat.get("type") == "private"
            and type(chat.get("id")) is int
            and chat["id"] == self.owner
            and msg.get("text") == NOTICE
            and text_receipt_matches(
                msg,
                chat_id=str(self.owner),
                business_connection_id=None,
                text=NOTICE,
            )
            and "business_connection_id" not in msg
        )


async def reserve_notice(
    session: AsyncSession,
    execution: Execution,
    principal: Principal,
) -> Notice:
    """Commit this token before the sole owner notice. Lost response is terminal."""
    execution.check(principal)
    plan = execution.plan
    fingerprint = plan.fingerprint()
    decision = await ledger._locked(session, plan.task)
    require(decision is not None and decision.metadata_ == {"plan": fingerprint}, "inactive")
    require(await session.get(AuditLog, ledger._id("revoke", plan.task)) is None, "revoked")
    owner = await ledger._bindings(session, plan)
    require(digest(owner) == plan.notice_owner_sha256, "owner_changed")
    require(
        await session.scalar(
            select(Project.id)
            .where(Project.id == DEFAULT_PROJECT_ID, Project.is_active.is_(True))
            .with_for_update()
        )
        == DEFAULT_PROJECT_ID,
        "project_unavailable",
    )
    for step in plan.actions:
        prior = await session.get(AuditLog, ledger._id("attempt", step.draft))
        result = await session.get(AuditLog, ledger._id("result", step.draft))
        require(
            prior is not None
            and prior.actor == ledger._ACTOR
            and prior.action == ledger._ACTOR + ".reserved"
            and prior.metadata_.get("plan") == fingerprint
            and result is not None
            and result.actor == ledger._ACTOR
            and result.action == ledger._ACTOR + ".sent"
            and result.metadata_ == prior.metadata_,
            "not_complete",
        )
        pending = await session.get(AuditLog, ledger._id("projection", step.draft))
        if plan.task == D2_PAIR:
            require(
                pending is not None and pending.actor == ledger._ACTOR
                and pending.action == ledger._ACTOR + ".projection_pending",
                "projection_unverified",
            )
        if pending is not None:
            projected = await session.get(AuditLog, ledger._id("projected", step.draft))
            require(
                projected is not None
                and projected.actor == ledger._ACTOR
                and projected.action == ledger._ACTOR + ".projected"
                and projected.metadata_ == pending.metadata_
                and prior is not None
                and projected.metadata_ == {"attempt": prior.metadata_.get("attempt")},
                "projection_unverified",
            )
    key = ledger._id("notice", plan.task)
    require(await session.get(AuditLog, key) is None, "notice_consumed")
    require(await _now(session) < plan.expires, "expired")
    attempt = uuid4()
    session.add(
        ledger._event(key, "notice", plan=fingerprint, attempt=str(attempt), owner=digest(owner))
    )
    await session.flush()
    return Notice(attempt, owner, plan.task)


async def settle_notice(session: AsyncSession, token: Notice, response: object) -> None:
    """Only for the trusted transport. An unknown outcome never enables retry."""
    await ledger._locked(session, token.task)
    row = await session.get(AuditLog, ledger._id("notice", token.task))
    require(
        row is not None
        and row.actor == ledger._ACTOR
        and row.action == ledger._ACTOR + ".notice"
        and row.metadata_.get("attempt") == str(token.attempt)
        and row.metadata_.get("owner") == digest(token.owner),
        "unknown_notice",
    )
    key = ledger._id("notice_result", token.task)
    state = "notice_sent" if token.confirmed(response) else "notice_unknown"
    meta = {"attempt": str(token.attempt)}
    if state == "notice_sent":
        assert isinstance(response, dict)
        meta["provider_message_id"] = str(response["result"]["message_id"])
    existing = await session.get(AuditLog, key)
    if existing is not None:
        require(
            existing.actor == ledger._ACTOR
            and existing.action == ledger._ACTOR + "." + state
            and existing.metadata_ == meta,
            "settlement_conflict",
        )
        return
    session.add(ledger._event(key, state, **meta))
    await session.flush()


async def decide(session: AsyncSession, receipt_id: UUID, decision: str) -> None:
    """The outer transaction owns receipt + outbox. Denied commands confer nothing."""
    try:
        async with session.begin_nested():
            if decision == "stop":
                await stop(session, receipt_id)
            elif decision == "stop_followup":
                await stop_trial(session, receipt_id=receipt_id, task=FOLLOWUP)
                await ledger.revoke(session, D2_PAIR)
            elif decision == "stop_pair":
                await stop_trial(session, receipt_id=receipt_id, task=D2_PAIR)
            else:
                await approve(session, receipt_id, decision)
    except AdmissionDenied:
        # Keep rejected receipts durable. Database failures must propagate.
        return


async def execute_notice(
    session: AsyncSession,
    execution: Execution,
    principal: Principal,
    settings: Settings,
    *,
    probe: Callable[[str], Awaitable[object]],
    deliver: Callable[[str, str], Awaitable[object]],
    refresh: Callable[[], Awaitable[Principal]] | None = None,
) -> str:
    """Private, one-shot dispatcher. A failed or interrupted delivery consumes its slot."""
    execution.check(principal)
    require(
        settings.gate_send_enabled
        and settings.gate_account_ru_send_enabled
        and settings.gate_workspace_id == "mark-personal"
        and settings.telegram_bot_username == "gate_m_bot",
        "runtime_send_disabled",
    )
    async with session.begin():
        decision = await ledger._locked(session, execution.plan.task)
        require(
            decision is not None
            and decision.metadata_ == {"plan": execution.plan.fingerprint()}
            and await session.get(AuditLog, ledger._id("revoke", execution.plan.task)) is None
            and await session.get(AuditLog, ledger._id("notice", execution.plan.task)) is None
            and await _now(session) < execution.plan.expires,
            "notice_unavailable",
        )
        pair = await _pair(session)
    for endpoint in pair.values():
        _check_live(endpoint, await probe(endpoint.connection))
    if refresh is not None:
        principal = await refresh()
    async with session.begin():
        await lock_dialog_ingress(session)
        token = await reserve_notice(session, execution, principal)
        require(
            await _pair(session) == pair
            and token.owner == pair[TELEGRAM_MARK_RU_ACCOUNT_ID].identity,
            "binding_changed",
        )
    response = None
    if datetime.now(UTC).timestamp() < execution.plan.expires:
        try:
            response = await deliver(str(token.owner), NOTICE)
        except Exception:
            pass
    async with session.begin():
        await settle_notice(session, token, response)
    return "sent" if token.confirmed(response) else "unknown"
