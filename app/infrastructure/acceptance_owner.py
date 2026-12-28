"""Private trial preparation and trusted owner receipt adapters. Caller owns the transaction."""

from dataclasses import replace
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import (
    MAX_SECONDS,
    REVIEW_SECONDS,
    AcceptancePlan,
    digest,
    executor,
    require,
)
from app.application.acceptance_trial import MAX_TEXTS, validate_trial
from app.core.mcp_security import Principal
from app.core.telegram_connectors import TelegramConnectorKey
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure.acceptance_text import review_snapshots, snapshot_text
from app.models.canonical import TransportConnector, Workspace
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    Project,
    TelegramReceipt,
    TelegramReceiptStatus,
)


async def _now(session: AsyncSession) -> datetime:
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    return now


def _reserve_seconds(drafts: tuple[UUID, ...]) -> int:
    # Preserve the mandatory gaps and two minutes for checks and provider I/O.
    return 120 + 60 * (len(drafts) - 1)


async def rebuild_trial(
    session: AsyncSession, *, worker: str, task: UUID, drafts: tuple[UUID, ...], expires: int,
    review: bool = False,
) -> AcceptancePlan:
    """Rebuild from private journal references only. This confers no authority."""
    require(
        isinstance(task, UUID)
        and task.int != 0
        and type(expires) is int
        and type(drafts) is tuple
        and 1 <= len(drafts) <= MAX_TEXTS
        and all(isinstance(item, UUID) for item in drafts)
        and len(set(drafts)) == len(drafts),
        "invalid_trial",
    )
    await ledger._locked(session, task)
    now = (await _now(session)).timestamp()
    reserve = _reserve_seconds(drafts)
    limit = REVIEW_SECONDS + reserve if review else MAX_SECONDS
    require(now < expires <= now + limit, "invalid_deadline")
    installation = await session.scalar(
        select(TransportConnector.id)
        .join(Workspace)
        .where(
            Workspace.key == "mark-personal",
            Workspace.is_active.is_(True),
            TransportConnector.connector_kind == "telegram_business",
            TransportConnector.connector_key == TelegramConnectorKey.BUSINESS.value,
            TransportConnector.is_enabled.is_(True),
        )
        .with_for_update()
    )
    require(isinstance(installation, UUID), "installation_unavailable")
    assert isinstance(installation, UUID)
    require(
        await session.scalar(
            select(Project.id)
            .where(Project.id == DEFAULT_PROJECT_ID, Project.is_active.is_(True))
            .with_for_update()
        )
        == DEFAULT_PROJECT_ID,
        "project_unavailable",
    )
    if review:
        actions, window = await review_snapshots(session, drafts)
        expires = min(expires, window)
        require(now < expires - reserve, "review_unavailable")
    else:
        actions = tuple([await snapshot_text(session, draft_id) for draft_id in drafts])
    require(tuple(action.draft for action in actions) == drafts, "draft_mismatch")
    plan = AcceptancePlan(installation, task, worker, actions, expires)
    validate_trial(plan)
    user_id = await ledger._bindings(session, plan)
    return replace(
        plan, notice_owner_sha256=digest(user_id), review_until=expires - reserve if review else 0
    )


async def prepare_trial(
    session: AsyncSession,
    *,
    principal: Principal,
    proof: bytes,
    task: UUID,
    drafts: tuple[UUID, ...],
    expires: int,
    review: bool = False,
) -> AcceptancePlan:
    """Prepare a preview from authenticated execution and Gate-owned snapshots."""
    worker = executor(principal, proof)
    require(DEFAULT_PROJECT_ID in principal.access_scope.project_ids, "project_denied")
    if review:
        now = int((await _now(session)).timestamp())
        expires = min(expires, now + REVIEW_SECONDS + _reserve_seconds(drafts))
    return await rebuild_trial(
        session, worker=worker, task=task, drafts=drafts, expires=expires, review=review
    )


def _owner_message(payload: object, update_id: int, owner: int, command: str) -> int:
    """Only a standalone unedited command in the owner's private bot chat."""
    require(
        isinstance(payload, dict)
        and set(payload) == {"update_id", "message"}
        and type(payload["update_id"]) is int
        and payload["update_id"] == update_id
        and isinstance(payload["message"], dict),
        "invalid_update",
    )
    assert isinstance(payload, dict)
    msg = payload["message"]
    chat, sender = msg.get("chat"), msg.get("from")
    entities = msg.get("entities", [])
    require(
        not msg.keys() - {"message_id", "from", "chat", "date", "text", "entities"}
        and type(msg.get("message_id")) is int
        and msg["message_id"] > 0
        and isinstance(chat, dict)
        and isinstance(sender, dict)
        and chat.get("type") == "private"
        and sender.get("is_bot") is False
        and type(chat.get("id")) is int
        and type(sender.get("id")) is int
        and chat["id"] == sender["id"] == owner
        and type(msg.get("date")) is int
        and msg["date"] > 0
        and msg.get("text") == command
        and (
            entities == []
            or entities == [{"type": "bot_command", "offset": 0, "length": len(command.split()[0])}]
        ),
        "invalid_owner_command",
    )
    return int(msg["date"])


async def _receipt(
    session: AsyncSession, receipt_id: UUID, command: str, *, activation: bool
) -> None:
    require(isinstance(receipt_id, UUID), "invalid_update")
    row = (
        await session.execute(
            select(
                TelegramReceipt.payload,
                TelegramReceipt.received_at,
                TelegramReceipt.update_id,
            )
            .where(
                TelegramReceipt.id == receipt_id,
                TelegramReceipt.bot_key == TelegramConnectorKey.BUSINESS.value,
                TelegramReceipt.status.in_(
                    (
                        TelegramReceiptStatus.RECEIVED.value,
                        TelegramReceiptStatus.PROCESSING.value,
                        TelegramReceiptStatus.PROCESSED.value,
                    )
                ),
            )
            .with_for_update()
        )
    ).one_or_none()
    require(row is not None, "invalid_update")
    assert row is not None
    # Revocation must remain possible when either Business connection has gone away.
    owner = await session.scalar(
        select(Account.telegram_user_id)
        .where(Account.id == TELEGRAM_MARK_RU_ACCOUNT_ID, Account.owner == "mark-personal")
        .with_for_update()
    )
    require(type(owner) is int and 0 < owner < 2**52, "owner_unavailable")
    assert isinstance(owner, int)
    sent = _owner_message(row.payload, row.update_id, owner, command)
    now = (await _now(session)).timestamp()
    received = row.received_at.timestamp()
    require(sent <= received <= now, "invalid_time")
    # Do not silently drop a delayed stop. A task UUID is never recycled.
    if activation:
        require(now - sent < 900 and now - received < 900, "stale_approval")


async def apply_owner_receipt(
    session: AsyncSession, *, receipt_id: UUID, plan: AcceptancePlan
) -> Literal["activated"]:
    """Only for a trusted, freshly rebuilt plan; never accepts a supplied update."""
    validate_trial(plan)
    await ledger._locked(session, plan.task)
    await _receipt(session, receipt_id, f"/gate_test {plan.fingerprint()}", activation=True)
    await ledger.activate(session, plan, receipt_id)
    return "activated"


async def stop_trial(session: AsyncSession, *, receipt_id: UUID, task: UUID) -> Literal["revoked"]:
    """Owner-only tombstone, independent of proof, active grants, drafts and BY."""
    require(isinstance(task, UUID) and task.int != 0, "invalid_trial")
    await ledger._locked(session, task)
    await _receipt(session, receipt_id, f"/gate_test_stop {task}", activation=False)
    await ledger.revoke(session, task)
    return "revoked"
