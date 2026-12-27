"""Private one-shot executor. No API registration or automatic restart."""

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.acceptance_plan import AdmissionDenied, require
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure.acceptance_run import Execution, execute_notice
from app.infrastructure.acceptance_text import execute_text
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.services.telegram import TelegramClient


async def dispatch(
    factory: async_sessionmaker[AsyncSession],
    execution: Execution,
    settings: Settings,
    telegram: TelegramClient,
    *,
    authenticate: Callable[[], Awaitable[Principal]],
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str:
    """Only for an approved execution. A fresh call cannot resume or retry it."""

    async def probe(connection: str) -> object:
        return await telegram.get_business_connection(business_connection_id=connection)

    async def deliver(connection: str, chat: str, content: str) -> object:
        return await telegram.send_plain_message(
            business_connection_id=connection, chat_id=chat, text=content
        )

    async def notify(owner: str, content: str) -> object:
        return await telegram.send_plain_message(chat_id=owner, text=content)

    async def current() -> Principal:
        principal = await authenticate()
        execution.check(principal)
        require("gate:drafts:write" in principal.scopes, "scope_denied")
        return principal

    try:
        for index, step in enumerate(execution.plan.actions):
            if index:
                # The durable DB clock independently enforces the minimum delay.
                # No open transaction or checked out connection while waiting.
                await wait(60)
            principal = await current()
            async with factory() as session:
                sender = SqlTelegramReplySender(
                    session=session, telegram=telegram, settings=settings
                )
                state = await execute_text(
                    sender,
                    execution.plan,
                    principal,
                    execution.proof,
                    step.draft,
                    probe=probe,
                    deliver=deliver,
                    refresh=current,
                )
            if state != "sent":
                return state if state == "sent_projection_pending" else "unknown"
        principal = await current()
        async with factory() as session:
            return await execute_notice(
                session,
                execution,
                principal,
                settings,
                probe=probe,
                deliver=notify,
                refresh=current,
            )
    except AdmissionDenied:
        return "blocked"
    except Exception:
        # Never disclose provider payloads or credentials or retry ambiguous I/O.
        return "unknown"
