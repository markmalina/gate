"""Gate M owner admission, durable one-shot claims and same-channel replies."""

import hmac
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.owner_agents as agents
import app.owner_tasks as tasks
from app.api import owner_bonus as bonus
from app.api.mcp_results import JsonObject, tool_error_result, tool_result
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.core.telegram_connectors import TelegramConnectorKey
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    UNCLASSIFIED_PROJECT_ID,
    Account,
    AuditLog,
    TelegramBusinessConnection,
    TelegramReceipt,
)
from app.services.telegram import TelegramClient

_CLAIM = "gate.owner_api.v1.reserve"
_STOP = "gate.owner_api.v1.stop"
_SOL_STOP = "gate.owner_api.v1.sol_stop"
_MINI_STOP = "gate.owner_api.v1.mini_stop"
# #1040: only this reviewed v2 access refusal is settled. Never advance the shared epoch.
_ACK_WORK_401 = datetime.fromisoformat("2026-12-18T20:48:21.554402+00:00")


def _settlement(error: str | None, use_agent: bool) -> str:
    if error is None:
        return "gate.owner_api.v1.done"
    # Isolate access/configuration failures only. Financial and uncertain stops stay shared.
    if any(tag in error for tag in ("quota", "billing", "credit_balance")):
        return _STOP
    if use_agent and error.startswith(("agent_http_401", "agent_http_403")):
        return _SOL_STOP
    if not use_agent and error in {"provider_rejected_401", "provider_rejected_403"}:
        return _MINI_STOP
    return _STOP

_LOCK = bonus.LOCK


def configured(settings: Settings) -> bool:
    return bool(
        settings.gate_workspace_id == "mark-personal"
        and settings.gate_mcp_enabled
        and settings.openai_api_base_url.rstrip("/") == "https://api.openai.com/v1"
        and settings.gate_owner_task_grant.get_secret_value().strip()
    )


async def _claim(
    session: AsyncSession,
    grant: tasks.Grant,
    route: str,
    event: str,
    target: bonus.Binding | None = None,
    *,
    use_agent: bool = False,
) -> str | None:
    # Serialize both channels. All attempts (including uncertain ones) keep their reserve.
    async with session.begin():
        await session.execute(text(_LOCK))
        now = int(time.time())
        if not grant.checked_at <= now < grant.end - tasks.TIMEOUT:
            return "bonus_verification_required"
        if target and bonus.current(
            await bonus.latest(session), target, now, route, event
        ) != grant:
            return "bonus_verification_required"
        identity = f"gate:owner-tasks:v1:{route}:{event}"
        uid = uuid.uuid5(uuid.NAMESPACE_URL, identity)
        if await session.get(AuditLog, uid) is not None:
            return "duplicate_event"
        if grant.smoke:
            marker = uuid.uuid5(uuid.NAMESPACE_URL, f"gate:owner-tasks:v2:{route}:smoke")
            if await session.get(AuditLog, marker) is not None:
                return "duplicate_event"
        # Renewals never reset a rolling hour of reserves or a provider stop.
        start = now - bonus.TTL if target else grant.checked_at - tasks.TIMEOUT
        since = datetime.fromtimestamp(start, UTC)
        stop_since = datetime.fromtimestamp(target.epoch, UTC) if target else since
        recent = AuditLog.created_at >= since
        stops = select(AuditLog.id).where(
            AuditLog.created_at >= stop_since,
            AuditLog.action.in_((_STOP, _SOL_STOP if use_agent else _MINI_STOP)),
        )
        if use_agent and target and route == "work":
            stops = stops.where(~and_(
                AuditLog.actor == "gate.owner_api",
                AuditLog.action == _SOL_STOP,
                AuditLog.created_at == _ACK_WORK_401,
                AuditLog.metadata_ == {"route": "work", "error": "agent_http_401"},
            ))
        if await session.scalar(stops.limit(1)) is not None:
            return "bonus_recheck_required"
        count = await session.scalar(
            select(func.count()).select_from(AuditLog).where(recent, AuditLog.action == _CLAIM)
        )
        if count is None or (count + 1) * tasks.RESERVE > grant.allowance:
            return "bonus_reserve_exhausted"
        if grant.smoke:
            session.add(AuditLog(id=marker, actor="gate.owner_api", action="gate.owner_api.smoke"))
        session.add(
            AuditLog(
                id=uid,
                actor="gate.owner_api",
                action=_CLAIM,
                metadata_={"route": route, "reserve_microusd": tasks.RESERVE, "smoke": grant.smoke},
            )
        )
    return None


async def execute(
    session: AsyncSession,
    settings: Settings,
    route: str,
    event: str,
    task: str,
) -> JsonObject:
    if route not in tasks.SMOKE or not tasks.valid_task(task) or not configured(settings):
        return {"error": "task_unavailable"}
    raw = settings.gate_owner_task_grant.get_secret_value()
    target = bonus.binding(raw)
    use_agent = route == "work" and task.startswith(agents.PREFIX)
    if use_agent:
        task = task.removeprefix(agents.PREFIX)
        if not target or not agents.installed() or not tasks.valid_task(task):
            return {"error": "agent_unavailable"}
        if len(task.encode()) > agents.MAX_TASK_BYTES:
            return {"error": "invalid_task"}
    if target:
        try:
            async with session.begin():
                grant = bonus.current(
                    await bonus.latest(session), target, int(time.time()), route, event
                )
        except Exception:
            return {"error": "bonus_verification_required"}
    else:
        grant = tasks.read_grant(raw, int(time.time()))
    if grant is None:
        return {"error": "bonus_verification_required"}
    if grant.smoke and task != tasks.SMOKE[route]:
        return {"error": "smoke_only"}
    try:
        error = await _claim(session, grant, route, event, target, use_agent=use_agent)
        if error:
            return {"error": error}
    except Exception:
        return {"error": "claim_unavailable"}
    if int(time.time()) >= grant.end - tasks.TIMEOUT:
        return {"error": "bonus_verification_required"}
    if use_agent:
        result = await agents.generate(task, grant)
    else:
        result = await tasks.generate(task, grant)
    if grant.smoke and "answer" in result and result["answer"] != tasks.SMOKE[route].split()[-1]:
        result = {"error": "smoke_mismatch"}
    try:
        async with session.begin():
            session.add(
                AuditLog(
                    actor="gate.owner_api",
                    action=_settlement(result.get("error"), use_agent),
                    metadata_={
                        "route": route,
                        **{k: v for k, v in result.items() if k != "answer"},
                    },
                )
            )
    except Exception:
        result["receipt_warning"] = "settlement_unavailable"
    return result


def _owner(principal: Principal, settings: Settings) -> bool:
    subject = settings.gate_watch_voice_work_owner_subject.get_secret_value()
    return bool(
        subject.strip()
        and principal.auth_method == "oauth2"
        and hmac.compare_digest(subject.encode(), principal.subject.encode())
        and tasks.SCOPE in principal.scopes
        and principal.access_scope.workspace_id == "mark-personal"
        and principal.access_scope.is_explicit
        and TELEGRAM_MARK_RU_ACCOUNT_ID in principal.access_scope.account_ids
        and UNCLASSIFIED_PROJECT_ID in principal.access_scope.project_ids
    )


async def sync(
    request_id: Any,
    args: JsonObject,
    principal: Principal,
    settings: Settings,
    session: AsyncSession,
) -> JsonObject:
    if not configured(settings) or not _owner(principal, settings):
        return tool_error_result(request_id=request_id, code="owner_required", message="Denied")
    target = bonus.binding(settings.gate_owner_task_grant.get_secret_value())
    if not target:
        return tool_error_result(request_id=request_id, code="sync_disabled", message="Disabled")
    try:
        await session.rollback()
        result = await bonus.record(session, target, args, _STOP)
    except Exception:
        return tool_error_result(request_id=request_id, code="sync_failed", message="Unavailable")
    return tool_result(result, str(result), request_id)


async def work(
    request_id: Any,
    args: JsonObject,
    principal: Principal,
    settings: Settings,
    session: AsyncSession,
    telegram: TelegramClient | None = None,
) -> JsonObject:
    if not _owner(principal, settings):
        return tool_error_result(request_id=request_id, code="owner_required", message="Denied")
    try:
        resume = set(args) == {"telegram", "event"} and args["telegram"] is True
        if not resume and (set(args) != {"task", "event"} or not tasks.valid_task(args["task"])):
            raise ValueError
        if not isinstance(args["event"], str):
            raise ValueError
        event = uuid.UUID(args["event"])
        if str(event) != args["event"] or event.version != 4:
            raise ValueError
    except ValueError:
        return tool_error_result(request_id=request_id, code="bad_task", message="Invalid task")
    # Release the read-only workspace resolution transaction before the durable claim.
    await session.rollback()
    if resume:
        result = await _resume(event, settings, session, telegram)
        if "error" not in result:
            return tool_result(result, "Ответ отправлен в исходный диалог Telegram.", request_id)
    else:
        result = await execute(session, settings, "work", str(event), args["task"])
    if "error" in result:
        return tool_error_result(
            request_id=request_id,
            code=result["error"],
            message=tasks.display(result),
        )
    if result.get("model") == agents.MODEL:
        return tool_result(result, str(result["answer"]), request_id)
    return tool_result(result, tasks.display(result), request_id)


def _bot(settings: Settings) -> bool:
    return (
        configured(settings)
        and settings.gate_send_enabled
        and settings.telegram_bot_username.lstrip("@").lower() == "gate_m_bot"
    )


async def _recipient(session: AsyncSession, msg: JsonObject) -> int | None:
    conn = TelegramBusinessConnection
    async with session.begin():
        rows = (
            await session.execute(
                select(conn.telegram_user_id, conn.user_chat_id, Account.telegram_user_id)
                .join(Account, conn.account_id == Account.id)
                .where(
                    Account.owner == "mark-personal",
                    Account.is_active.is_(True),
                    Account.read_enabled.is_(True),
                    Account.send_enabled.is_(True),
                    conn.is_enabled.is_(True),
                    Account.id == TELEGRAM_MARK_RU_ACCOUNT_ID,
                )
                .limit(2)
            )
        ).all()
    if len(rows) != 1:
        return None
    owner, chat, account = rows[0]
    if (
        owner is None
        or not tasks.private_owner(msg, owner)
        or chat != owner
        or account not in (None, owner)
    ):
        return None
    return int(owner)


def _ticket_id(event: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"gate:owner-tasks:ticket:{event}")


def _fresh(row: TelegramReceipt, now: float) -> bool:
    return (
        row.bot_key == TelegramConnectorKey.BUSINESS.value
        and 0 <= now - row.received_at.timestamp() < 900
    )


async def _ticket(session: AsyncSession, update: JsonObject) -> uuid.UUID | None:
    # Only the existing immutable business receipt holds the original text.
    if type(update.get("update_id")) is not int:
        return None
    async with session.begin():
        await session.execute(text(_LOCK))
        row = await session.scalar(
            select(TelegramReceipt).where(
                TelegramReceipt.bot_key == TelegramConnectorKey.BUSINESS.value,
                TelegramReceipt.update_id == update["update_id"],
            )
        )
        if row is None or not _fresh(row, time.time()) or row.payload != update:
            return None
        marker = _ticket_id(row.id)
        if await session.get(AuditLog, marker) is not None:
            return None
        session.add(AuditLog(id=marker, actor="gate.owner_api", action="gate.owner_api.ticket"))
        return row.id


async def _reply(
    telegram: TelegramClient, owner: int, msg: JsonObject, body: str
) -> bool:
    try:
        for i in range(0, len(body), 4000):
            await telegram.send_plain_message(
                chat_id=str(owner), text=body[i : i + 4000], reply_to_message_id=msg["message_id"]
            )
    except Exception:
        return False
    return True


async def _resume(
    event: uuid.UUID,
    settings: Settings,
    session: AsyncSession,
    telegram: TelegramClient | None,
) -> JsonObject:
    denied = {"error": "ticket_unavailable"}
    if not telegram or not _bot(settings):
        return denied
    target = bonus.binding(settings.gate_owner_task_grant.get_secret_value())
    if not target:
        return denied
    async with session.begin():
        if not bonus.current(
            await bonus.latest(session), target, int(time.time()), "telegram", str(event)
        ):
            return {"error": "bonus_verification_required"}
        if await session.get(AuditLog, _ticket_id(event)) is None:
            return denied
        row = await session.get(TelegramReceipt, event)
        if row is None or not _fresh(row, time.time()):
            return denied
        update = row.payload
    task = tasks.command(update)
    if task is None or not tasks.valid_task(task):
        return denied
    msg = update["message"]
    owner = await _recipient(session, msg)
    if owner is None:
        return denied
    result = await execute(session, settings, "telegram", str(event), task)
    if "error" in result:
        return result
    if not await _reply(telegram, owner, msg, tasks.display(result)):
        return {"error": "delivery_unknown"}
    return {k: v for k, v in result.items() if k != "answer"} | {"delivered": True}


async def telegram_command(
    update: JsonObject,
    settings: Settings,
    session: AsyncSession,
    telegram: TelegramClient,
) -> bool:
    task = tasks.command(update)
    if task is None:
        return False
    if not _bot(settings) or not tasks.valid_task(task):
        return True
    msg = update["message"]
    owner = await _recipient(session, msg)
    if owner is None:
        return True
    if bonus.binding(settings.gate_owner_task_grant.get_secret_value()):
        ticket = await _ticket(session, update)
        if ticket:
            await _reply(
                telegram, owner, msg,
                "Запрос ещё не отправлен в API. В течение 15 минут передайте в Work:\n\n"
                f"Gate M, проверь бонусы и выполни мою задачу Telegram {ticket} "
                "только за бонусы. Ответь в исходном диалоге.",
            )
        return True
    result = await execute(session, settings, "telegram", str(msg["message_id"]), task)
    if result.get("error") not in {"duplicate_event", "claim_unavailable"}:
        await _reply(telegram, owner, msg, tasks.display(result))
    return True
