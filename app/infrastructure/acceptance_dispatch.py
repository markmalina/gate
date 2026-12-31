"""Private one-shot executor. No API registration or automatic restart."""

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.acceptance_plan import AdmissionDenied, require
from app.application.reply_sends import ReplySendError
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure.acceptance_run import Execution, execute_notice
from app.infrastructure.acceptance_text import execute_text
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.services.telegram import TelegramClient

STOP_CODES = frozenset({
    "auth_error", "dispatch_error", "checks_error", "approval_error", "expired",
    "task_send_blocked", "telegram_rate_limited",
    "worker_timeout", "worker_error", "scope_denied", "execution_changed",
    "trial_identity_denied", "trial_identity_unavailable", "probe_mismatch",
    "probe_unavailable", "owner_pair_unavailable", "business_window_closed", "peer_busy",
    "sequence_busy", "runtime_send_disabled", "draft_already_used", "step_mismatch",
    "dialog_unavailable", "draft_unavailable", "plain_draft_required", "owner_changed",
    "owner_pair_changed", "approval_unavailable", "binding_mismatch", "decision_mismatch",
})


async def dispatch(
    factory: async_sessionmaker[AsyncSession],
    execution: Execution,
    settings: Settings,
    telegram: TelegramClient,
    *,
    authenticate: Callable[[], Awaitable[Principal]],
    on_stop: Callable[[str], None] | None = None,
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

    stage = "dispatch"

    async def current() -> Principal:
        nonlocal stage
        stage = "auth"
        principal = await authenticate()
        execution.check(principal)
        require("gate:drafts:write" in principal.scopes, "scope_denied")
        stage = "checks"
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
    except ReplySendError as exc:
        if on_stop is not None:
            on_stop(exc.code if exc.code in STOP_CODES else "checks_error")
        return "unknown"
    except AdmissionDenied as exc:
        if on_stop is not None:
            code = exc.args[0] if len(exc.args) == 1 else None
            on_stop(code if isinstance(code, str) and code in STOP_CODES else stage + "_error")
        return "blocked"
    except Exception:
        if on_stop is not None:
            on_stop(stage + "_error")
        # Never disclose provider payloads or credentials or retry ambiguous I/O.
        return "unknown"
