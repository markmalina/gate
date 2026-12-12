"""One private alert per exhausted-credit episode, rearmed by a later success."""

import asyncio
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.billing import BillingBudgetReservationModel as Hold
from app.models.billing import OpenAIAction
from app.models.canonical import Workspace
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, Account, TelegramBusinessConnection
from app.services.telegram import TelegramClient

NOTICE = (
    "Gate. В OpenAI закончились API-кредиты. Распознавание прервано. "
    "Проверь баланс в https://platform.openai.com/settings/organization/billing"
)


def exhausted(response: httpx.Response) -> bool:
    if response.status_code != 429:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("code") == "credit_balance_exhausted"


async def claim(session: AsyncSession, workspace_id: UUID, action: str) -> bool:
    result = await session.scalar(
        insert(OpenAIAction).values(workspace_id=workspace_id, action=action, state="claimed")
        .on_conflict_do_nothing().returning(OpenAIAction.action)
    )
    return result is not None


async def notify(
    sessions: async_sessionmaker[AsyncSession], workspace: str, key: UUID, bot: TelegramClient,
) -> None:
    if workspace != "mark-personal":
        return
    async with sessions.begin() as session:
        wid = await session.scalar(select(Workspace.id).where(
            Workspace.key == workspace, Workspace.is_active.is_(True)
        ).with_for_update())
        if wid is None:
            return
        failure = await session.scalar(select(Hold).where(
            Hold.id == key, Hold.workspace_id == wid, Hold.scope_kind == "openai_project",
            Hold.state == "released",
        ))
        if failure is None:
            return
        latest = await session.scalar(select(Hold).where(
            Hold.workspace_id == wid, Hold.scope_kind == "openai_project", Hold.state == "settled",
        ).order_by(Hold.updated_at.desc(), Hold.id.desc()).limit(1))
        if latest and latest.updated_at > failure.updated_at:
            return
        action = "credit:" + (str(latest.id) if latest else "initial")
        link = TelegramBusinessConnection
        recipient = await session.scalar(select(link.user_chat_id).join(
            Account, Account.id == link.account_id
        ).where(
            Account.id == TELEGRAM_MARK_RU_ACCOUNT_ID, Account.is_active.is_(True),
            Account.send_enabled.is_(True), link.is_enabled.is_(True),
            link.user_chat_id == link.telegram_user_id, link.user_chat_id > 0,
            Account.telegram_user_id.is_(None)
            | (Account.telegram_user_id == link.telegram_user_id),
        ))
        if recipient is None:
            raise ValueError("owner_recipient_unverified")
        if not await claim(session, wid, action):
            return
    # The claim is committed before the only send. Ambiguous outcomes never replay.
    state = "unknown"
    try:
        async with asyncio.timeout(8):
            response = await bot.send_plain_message(chat_id=str(recipient), text=NOTICE)
        if response.get("ok") is True:
            state = "sent"
    finally:
        async with sessions.begin() as session:
            row = await session.get(OpenAIAction, (wid, action))
            if row:
                row.state = state
