"""Private, one-shot admission ledger for #1008. No public activation or send route."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import (
    PAIR,
    AcceptancePlan,
    AdmissionDenied,
    TestAction,
    executor,
    require,
)
from app.core.mcp_security import Principal
from app.core.telegram_connectors import TelegramConnectorKey
from app.models.canonical import TransportConnector, Workspace
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    AuditLog,
    TelegramBusinessConnection,
    TelegramReceipt,
)
from app.owner_tasks import private_owner

_ACTOR = "gate.acceptance.1008.v1"


def _id(kind: str, key: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"{_ACTOR}/{kind}/{key}")


def _event(key: UUID, kind: str, **fields: str) -> AuditLog:
    return AuditLog(id=key, actor=_ACTOR, action=f"{_ACTOR}.{kind}", metadata_=fields)


async def _locked(session: AsyncSession, task: UUID) -> AuditLog | None:
    require(session.in_transaction() and session.get_bind().dialect.name == "postgresql")
    # A missing row cannot be locked by SELECT FOR UPDATE. Order even the first
    # activation and a concurrent stop. Read the committed decision after waiting.
    require(
        await session.scalar(text("SHOW transaction_isolation")) == "read committed",
        "isolation_unsupported",
    )
    lock = int.from_bytes(_id("decision", task).bytes[:8], "big", signed=True)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
    current: AuditLog | None = await session.scalar(
        select(AuditLog)
        .where(
            AuditLog.id == _id("decision", task),
            AuditLog.actor == _ACTOR,
            AuditLog.action == f"{_ACTOR}.approved",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return current


async def _bindings(session: AsyncSession, plan: AcceptancePlan) -> int:
    connector = await session.scalar(
        select(TransportConnector.id)
        .join(Workspace)
        .where(
            Workspace.key == "mark-personal",
            Workspace.is_active.is_(True),
            TransportConnector.id == plan.installation,
            TransportConnector.connector_kind == "telegram_business",
            TransportConnector.connector_key == TelegramConnectorKey.BUSINESS.value,
            TransportConnector.is_enabled.is_(True),
        )
        .with_for_update()
    )
    require(connector is not None, "installation_unavailable")
    conn = TelegramBusinessConnection
    rows = (
        await session.execute(
            select(
                Account.id,
                Account.telegram_user_id,
                conn.business_connection_id,
                conn.telegram_user_id.label("user_id"),
                conn.user_chat_id,
                conn.rights,
            )
            .join(conn, conn.account_id == Account.id)
            .where(
                Account.id.in_(PAIR),
                Account.owner == "mark-personal",
                Account.is_active.is_(True),
                Account.read_enabled.is_(True),
                Account.send_enabled.is_(True),
                conn.is_enabled.is_(True),
                conn.last_error.is_(None),
            )
            .order_by(Account.id)
            .with_for_update()
        )
    ).all()
    accounts = {row.id: row for row in rows}
    require(len(rows) == 2 and accounts.keys() == PAIR, "owner_pair_unavailable")
    identities: dict[UUID, int] = {}
    for row in rows:
        identity = row.telegram_user_id
        require(
            type(identity) is int
            and identity > 0
            and identity == row.user_id == row.user_chat_id
            and row.rights.get("can_reply") is True,
            "owner_pair_unavailable",
        )
        identities[row.id] = identity
    require(len(set(identities.values())) == 2)
    for step in plan.actions:
        other = next(iter(PAIR - {step.sender}))
        require(
            step.recipient == identities[other]
            and step.connection == accounts[step.sender].business_connection_id
        )
    return identities[TELEGRAM_MARK_RU_ACCOUNT_ID]


async def activate(session: AsyncSession, plan: AcceptancePlan, receipt_id: UUID) -> None:
    """Trusted ingress only. Load the immutable receipt, never accept a consent boolean."""
    fingerprint = plan.fingerprint()
    decision = await _locked(session, plan.task)
    require(
        decision is None and await session.get(AuditLog, _id("revoke", plan.task)) is None,
        "already_decided",
    )
    owner = await _bindings(session, plan)
    receipt = await session.get(TelegramReceipt, receipt_id, populate_existing=True)
    require(receipt is not None, "approval_missing")
    assert receipt is not None
    msg = receipt.payload.get("message")
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    require(
        receipt.bot_key == TelegramConnectorKey.BUSINESS.value
        and receipt.payload.get("update_id") == receipt.update_id
        and 0 <= (now - receipt.received_at).total_seconds() < 900
        and isinstance(msg, dict)
        and private_owner(msg, owner)
        and type(msg.get("date")) is int
        and 0 <= now.timestamp() - msg["date"] < 900
        and msg.get("text") == f"/gate_test {fingerprint}"
        and "edit_date" not in msg
        and now.timestamp() < (plan.review_until or plan.expires),
        "approval_invalid",
    )
    assert isinstance(msg, dict)
    active = plan.bind(msg["date"])
    if plan.review_until:
        session.add(_event(
            _id("binding", plan.task), "binding", review=fingerprint, sent=str(msg["date"])
        ))
    # The source receipt can never be reused by a different task.
    session.add(_event(_id("source", receipt_id), "source", plan=fingerprint))
    session.add(_event(_id("decision", plan.task), "approved", plan=active.fingerprint()))
    await session.flush()


async def revoke(session: AsyncSession, task: UUID) -> None:
    """Trusted stop path. A tombstone also prevents a later activation."""
    await _locked(session, task)
    key = _id("revoke", task)
    if await session.get(AuditLog, key) is None:
        session.add(_event(key, "revoked"))
        await session.flush()


@dataclass(frozen=True)
class Admission:
    task: UUID
    draft: UUID
    attempt: UUID


async def reserve(
    session: AsyncSession,
    plan: AcceptancePlan,
    principal: Principal,
    proof: bytes,
    observed: TestAction,
) -> Admission:
    """Call with an authoritative draft snapshot inside the final admission transaction.

    Commit before transport. Any interruption after commit consumes this draft.
    No unresolved reservation permits a later step, even in a different process.
    """
    fingerprint = plan.fingerprint()
    require(executor(principal, proof) == plan.worker)
    require(observed.project in principal.access_scope.project_ids)
    decision = await _locked(session, plan.task)
    require(
        decision is not None and decision.metadata_ == {"plan": fingerprint}, "approval_unavailable"
    )
    require(await session.get(AuditLog, _id("revoke", plan.task)) is None, "revoked")
    await _bindings(session, plan)
    for step in plan.actions:
        key = _id("attempt", step.draft)
        prior = await session.get(AuditLog, key)
        if prior is not None:
            require(
                prior.actor == _ACTOR and prior.metadata_.get("plan") == fingerprint,
                "draft_already_used",
            )
            result = await session.get(AuditLog, _id("result", step.draft))
            require(
                result is not None
                and result.actor == _ACTOR
                and result.action == f"{_ACTOR}.sent"
                and result.metadata_ == prior.metadata_,
                "outcome_unresolved",
            )
            continue
        require(observed.fingerprint() == step.fingerprint(), "step_mismatch")
        now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
        require(now.timestamp() < plan.expires, "expired")
        token = Admission(plan.task, step.draft, uuid4())
        session.add(_event(key, "reserved", plan=fingerprint, attempt=str(token.attempt)))
        await session.flush()
        return token
    raise AdmissionDenied("spent")


async def settle(session: AsyncSession, token: Admission, outcome: str) -> None:
    """Internal provider receipt only. Unknown and rejected are terminal stops."""
    require(outcome in {"unknown", "rejected", "sent"})
    decision = await _locked(session, token.task)
    prior = await session.get(AuditLog, _id("attempt", token.draft))
    require(
        decision is not None
        and prior is not None
        and prior.actor == _ACTOR
        and prior.action == f"{_ACTOR}.reserved"
        and prior.metadata_ == {"plan": decision.metadata_["plan"], "attempt": str(token.attempt)}
    )
    assert prior is not None
    existing = await session.get(AuditLog, _id("result", token.draft))
    if existing is not None:
        require(
            existing.actor == _ACTOR
            and existing.action == f"{_ACTOR}.{outcome}"
            and existing.metadata_ == prior.metadata_,
            "settlement_conflict",
        )
        return
    session.add(_event(_id("result", token.draft), outcome, **prior.metadata_))
    await session.flush()
