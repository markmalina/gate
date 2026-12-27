"""Sprint 15b Telegram diagnostics for account-scoped Business messages."""

import os
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy import String, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.expression import cast as sql_cast

from app.api import routes as legacy
from app.api import sprint14_routes as sprint14
from app.api import sprint14b_routes as sprint14b
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.api.scoped_admin import TelegramAdminContext, resolve_telegram_admin_context
from app.core.config import Settings, get_settings
from app.models.domain import (
    AuditLog,
    GateEvent,
    Message,
    MessageDirection,
    ReplyTask,
    TelegramBusinessConnection,
    TelegramUpdate,
)
from app.services.telegram import TelegramClient
from app.services.telegram_webhook import TELEGRAM_ALLOWED_UPDATES, build_public_webhook_url

router = APIRouter()
settings_dependency = Depends(get_settings)
db_session_dependency = Depends(get_db_session)
telegram_client_dependency = Depends(get_telegram_client)

JsonObject = dict[str, Any]


@router.post("/telegram/webhook")
async def sprint15b_telegram_webhook(
    request: Request,
    x_telegram_secret: Annotated[
        str | None, Header(alias="X-Telegram-Bot-Api-Secret-Token")
    ] = None,
    settings: Settings = settings_dependency,
    session: AsyncSession = db_session_dependency,
    telegram: TelegramClient = telegram_client_dependency,
) -> JsonObject:
    """Handle account-scoped Telegram diagnostics commands."""

    update = await sprint14._read_update(request)
    normalized = legacy._extract_update_event(update)
    text = normalized.text if normalized else None
    is_events_command = _is_events_command(text)
    is_webhook_command = _is_webhook_command(text)
    is_webhook_drop_pending_command = _is_webhook_drop_pending_command(text)
    if normalized is None or (
        not is_events_command and not is_webhook_command and not is_webhook_drop_pending_command
    ):
        return await sprint14b.sprint14b_telegram_webhook(
            request=request,
            x_telegram_secret=x_telegram_secret,
            settings=settings,
            session=session,
            telegram=telegram,
        )

    sprint14._require_telegram_secret(x_telegram_secret=x_telegram_secret)
    bot = await legacy._get_or_create_bot(
        session=session,
        username=settings.telegram_bot_username,
    )
    existing_update = await legacy._find_telegram_update(
        session=session,
        bot_id=bot.id,
        update_id=normalized.update_id,
    )
    if existing_update is not None:
        return {
            "ok": True,
            "event_type": normalized.event_type,
            "auto_reply": None,
            "duplicate": True,
            "send_status": "duplicate",
        }

    gate_event = GateEvent(
        bot_id=bot.id,
        chat_id=normalized.chat_id,
        sender_id=normalized.sender_id,
        event_type=normalized.event_type,
        text=normalized.text,
        payload=update,
        telegram_update_id=normalized.update_id,
        telegram_message_id=normalized.message_id,
        business_connection_id=normalized.business_connection_id,
    )
    session.add(
        TelegramUpdate(
            bot_id=bot.id,
            update_id=normalized.update_id,
            payload=update,
            processing_status="processed",
            processed_at=datetime.now(UTC),
        )
    )
    session.add(gate_event)
    await session.flush()

    admin_context = await resolve_telegram_admin_context(
        normalized=normalized,
        session=session,
    )
    if admin_context.is_admin:
        if is_webhook_command:
            reply_text = await _build_webhook_reply(settings=settings)
            audit_action = "telegram_admin_console_webhook_sent"
        elif is_webhook_drop_pending_command:
            reply_text = await _build_webhook_drop_pending_reply(settings=settings)
            audit_action = "telegram_admin_console_webhook_drop_pending_sent"
        else:
            reply_text = await _build_recent_events_reply(
                session=session,
                admin_context=admin_context,
                settings=settings,
            )
            audit_action = "telegram_admin_console_events_sent"
    else:
        reply_text = "Gate online"
        audit_action = "telegram_admin_console_rejected"

    try:
        send_result = await telegram.send_message(
            chat_id=normalized.chat_id,
            text=reply_text,
            business_connection_id=normalized.business_connection_id,
        )
    except Exception as exc:
        session.add(
            AuditLog(
                actor="gate",
                action="telegram_admin_console_reply_failed",
                bot_id=bot.id,
                gate_event_id=gate_event.id,
                metadata_={
                    "command": normalized.text,
                    "error_type": exc.__class__.__name__,
                },
            )
        )
        await session.commit()
        return {
            "ok": True,
            "event_type": normalized.event_type,
            "auto_reply": reply_text,
            "duplicate": False,
            "send_status": "failed",
        }

    session.add(
        Message(
            bot_id=bot.id,
            gate_event_id=gate_event.id,
            direction=MessageDirection.OUTBOUND.value,
            source="gate",
            event_type="telegram_admin_console_reply",
            chat_id=normalized.chat_id,
            sender_id=settings.telegram_bot_username,
            recipient_id=normalized.chat_id,
            text=reply_text,
            business_connection_id=normalized.business_connection_id,
            payload=send_result,
            sent_at=datetime.now(UTC),
        )
    )
    session.add(
        AuditLog(
            actor="gate",
            action=audit_action,
            bot_id=bot.id,
            gate_event_id=gate_event.id,
            metadata_={
                "command": normalized.text,
                "admin_context": admin_context.is_admin,
                "admin_super": admin_context.is_super_admin,
                "admin_account_alias": admin_context.account_alias,
                "admin_account_id": str(admin_context.account_id)
                if admin_context.account_id is not None
                else None,
            },
        )
    )
    await session.commit()

    return {
        "ok": True,
        "event_type": normalized.event_type,
        "auto_reply": reply_text,
        "duplicate": False,
        "send_status": "sent",
    }


async def _build_recent_events_reply(
    *,
    session: AsyncSession,
    admin_context: TelegramAdminContext,
    settings: Settings,
) -> str:
    account_id = admin_context.scoped_account_id
    query = (
        select(Message, ReplyTask)
        .outerjoin(ReplyTask, ReplyTask.trigger_message_id == Message.id)
        .where(Message.direction == MessageDirection.INBOUND.value)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(10)
    )
    if account_id is not None:
        connection_ids = select(TelegramBusinessConnection.business_connection_id).where(
            TelegramBusinessConnection.account_id == account_id,
            TelegramBusinessConnection.is_enabled.is_(True),
        )
        user_chat_ids = select(sql_cast(TelegramBusinessConnection.user_chat_id, String)).where(
            TelegramBusinessConnection.account_id == account_id,
            TelegramBusinessConnection.is_enabled.is_(True),
            TelegramBusinessConnection.user_chat_id.is_not(None),
        )
        query = query.where(
            or_(
                Message.account_id == account_id,
                Message.business_connection_id.in_(connection_ids),
                Message.chat_id.in_(user_chat_ids),
                Message.sender_id.in_(user_chat_ids),
            )
        )

    result = await session.execute(query)
    rows = result.all()
    scope = (
        "all" if admin_context.is_super_admin else admin_context.account_alias or "unknown"
    )
    lines = [_commit_header(settings), "", "Recent inbound messages", f"scope: {scope}"]
    if not rows:
        lines.append("No recent inbound messages in this account scope.")
        return "\n".join(lines)

    for index, (message, task) in enumerate(rows, start=1):
        text = legacy._truncate_text(message.text or "", 140)
        task_label = "no"
        if task is not None:
            task_label = f"yes {str(task.id)[:8]} {task.status}"
        lines.extend(
            [
                "",
                f"{index}. {message.event_type}",
                f"chat: {message.chat_id}",
                f"sender: {message.sender_id}",
                f"account_id: {message.account_id or 'unknown'}",
                f"business_id: {_short_id(message.business_connection_id)}",
                f"task: {task_label}",
                f"created: {legacy._serialize_datetime(message.created_at)}",
                f"text: {text or '<empty>'}",
            ]
        )
    return "\n".join(lines)


async def _build_webhook_reply(*, settings: Settings) -> str:
    header = _commit_header(settings)
    if not settings.telegram_bot_token:
        return f"{header}\n\nTelegram webhook\nstatus: missing TELEGRAM_BOT_TOKEN"

    api_base = os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org").rstrip("/")
    bot_api_base = f"{api_base}/bot{settings.telegram_bot_token}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(f"{bot_api_base}/getWebhookInfo", json={})
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        return "\n".join(
            [
                header,
                "",
                "Telegram webhook",
                "status: failed",
                f"error_type: {exc.__class__.__name__}",
            ]
        )

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return "\n".join(
            [
                header,
                "",
                "Telegram webhook",
                "status: rejected",
            ]
        )

    result = payload.get("result")
    if not isinstance(result, dict):
        return "\n".join(
            [
                header,
                "",
                "Telegram webhook",
                "status: invalid_response",
            ]
        )

    allowed_updates = result.get("allowed_updates")
    if not isinstance(allowed_updates, list):
        allowed_updates_text = "unknown"
    elif not allowed_updates:
        allowed_updates_text = "all"
    else:
        allowed_updates_text = ", ".join(
            str(item) for item in allowed_updates if isinstance(item, str)
        )

    expected_text = ", ".join(TELEGRAM_ALLOWED_UPDATES)
    return "\n".join(
        [
            header,
            "",
            "Telegram webhook",
            f"url: {result.get('url') or 'empty'}",
            f"pending_update_count: {result.get('pending_update_count', 'unknown')}",
            f"allowed_updates: {allowed_updates_text}",
            f"expected_updates: {expected_text}",
            f"last_error_date: {result.get('last_error_date') or 'none'}",
            f"last_error_message: {result.get('last_error_message') or 'none'}",
        ]
    )


async def _build_webhook_drop_pending_reply(*, settings: Settings) -> str:
    header = _commit_header(settings)
    if not settings.telegram_bot_token:
        return f"{header}\n\nTelegram webhook reset\nstatus: missing TELEGRAM_BOT_TOKEN"

    webhook_url = build_public_webhook_url(os.environ)
    webhook_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if webhook_url is None:
        return f"{header}\n\nTelegram webhook reset\nstatus: missing_public_domain"
    if not webhook_secret:
        return f"{header}\n\nTelegram webhook reset\nstatus: missing_webhook_secret"

    api_base = os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org").rstrip("/")
    bot_api_base = f"{api_base}/bot{settings.telegram_bot_token}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{bot_api_base}/setWebhook",
                json={
                    "url": webhook_url,
                    "secret_token": webhook_secret,
                    "drop_pending_updates": True,
                    "allowed_updates": TELEGRAM_ALLOWED_UPDATES,
                },
            )
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        return "\n".join(
            [
                header,
                "",
                "Telegram webhook reset",
                "status: failed",
                f"error_type: {exc.__class__.__name__}",
            ]
        )

    status = "dropped" if isinstance(payload, dict) and payload.get("ok") is True else "rejected"
    return "\n".join(
        [
            header,
            "",
            "Telegram webhook reset",
            f"status: {status}",
            f"url: {webhook_url}",
            "drop_pending_updates: true",
            f"allowed_updates: {', '.join(TELEGRAM_ALLOWED_UPDATES)}",
            "next: /webhook",
        ]
    )


def _commit_header(settings: Settings) -> str:
    commit = (settings.deployment_sha or "unknown")[:12]
    return f"Commit: {commit}"


def _is_events_command(text: str | None) -> bool:
    normalized = (text or "").strip().casefold()
    return normalized in {
        "/events",
        "events",
        "/messages",
        "messages",
        "события",
        "сообщения",
    }


def _is_webhook_command(text: str | None) -> bool:
    normalized = (text or "").strip().casefold()
    return normalized in {
        "/webhook",
        "webhook",
        "/вебхук",
        "вебхук",
    }


def _is_webhook_drop_pending_command(text: str | None) -> bool:
    normalized = (text or "").strip().casefold()
    return normalized in {
        "/webhook_drop_pending",
        "webhook_drop_pending",
        "/webhook_reset",
        "webhook_reset",
        "/webhook_drop",
        "webhook_drop",
    }


def _short_id(value: str | None) -> str:
    if not value:
        return "unknown"
    if len(value) <= 14:
        return value
    return f"{value[:10]}...{value[-4:]}"
