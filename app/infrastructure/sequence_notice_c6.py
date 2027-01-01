"""One owner-confirmed C6 interruption. No environment switch or historical catch-up."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.acceptance_plan import (
    PAIR,
    REVIEW_SECONDS,
    AdmissionDenied,
    digest,
    exact_trial_scope,
)
from app.application.dialog_snapshots import REVISION_KEY, SNAPSHOT_KEY
from app.application.reply_sequences import QueueApprovedReplySequenceCommand, ReplySequenceError
from app.application.telegram_formatting import FORMAT_KEY
from app.core.config import Settings
from app.core.mcp_security import AccessScope
from app.core.telegram_connectors import TelegramConnectorKey
from app.infrastructure import sequence_notice as notices
from app.infrastructure.acceptance_queue import check_queue
from app.infrastructure.acceptance_text import _check_live, _pair
from app.infrastructure.dialog_snapshots import lock_dialog_ingress, recent_dialog_events
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    AuditLog,
    Conversation,
    Message,
    ReplyDraft,
    SendAttempt,
    TelegramReceipt,
)
from app.services.telegram import TelegramClient

START = "Gate #1008 · C6 · Начало проверки"
TEXTS = (
    "Gate #1008 · C6 · 1/2 · Тест остановки с уведомлением владельцу",
    "Gate #1008 · C6 · 2/2 · Остаток",
)
INTERRUPT = "Gate #1008 · C6 · Прерывание"
SLOT = notices.C6_SLOT
WINDOW = timedelta(minutes=15)
REVIEW = timedelta(seconds=REVIEW_SECONDS)


async def _binding(
    session: AsyncSession, *, probe: object | None = None,
) -> tuple[str, int, int, str]:
    pair = await _pair(session)
    ru = pair[TELEGRAM_MARK_RU_ACCOUNT_ID]
    by = pair[TELEGRAM_MARK_BY_ACCOUNT_ID]
    if probe is not None:
        _check_live(ru, probe)
    return ru.connection, ru.identity, by.identity, digest([
        ru.connection, ru.identity, by.connection, by.identity,
    ])


async def enroll(
    session: AsyncSession, command: QueueApprovedReplySequenceCommand,
    drafts: list[ReplyDraft], dialog: Conversation, trigger: Message, sequence_id: UUID,
    *, owner_subject: str | None = None,
) -> dict[str, str | int]:
    """The queue already checked the complete preview and holds the ingress lock."""
    denied = ReplySequenceError(
        code="c6_unavailable", message="The one-time owner notice test is unavailable",
    )
    principal = command.principal
    now = datetime.now(UTC)
    if (
        notices.generation() is not None
        or principal.subject != owner_subject
        or not exact_trial_scope(principal.access_scope)
        or principal.auth_method != "oauth2" or not principal.subject.strip()
        or not {"gate:messages:send", "gate:inbox:read"}.issubset(principal.scopes)
        or command.confirmed is not True or command.expected_account != "RU"
        or command.dispatch_mode != "work" or command.continues_sequence_id is not None
        or command.interval_seconds != 60 or not command.expected_context_revision
        or not command.expected_payload_sha256s
        or tuple(d.draft_text for d in drafts) != TEXTS
        or dialog.account_id != TELEGRAM_MARK_RU_ACCOUNT_ID
        or dialog.project_id != DEFAULT_PROJECT_ID
        or trigger.text != START or trigger.direction != "inbound"
        or trigger.source != "telegram" or trigger.event_type != "business_message"
        or not trigger.telegram_message_id or not trigger.received_at
        or not timedelta(0) <= now - trigger.received_at < REVIEW
        or any(
            d.account_id != dialog.account_id or d.project_id != dialog.project_id
            or d.source != "chatgpt-mcp" or d.status != "generated"
            or not timedelta(0) <= now - d.created_at < REVIEW
            or d.prompt_context.get(SNAPSHOT_KEY) != str(trigger.telegram_message_id)
            or d.prompt_context.get(FORMAT_KEY, {}).get("text_format") != "plain"
            for d in drafts
        )
        or await session.get(AuditLog, SLOT) is not None
    ):
        raise denied
    try:
        connection, owner, peer, fingerprint = await _binding(session)
        if (
            command.expected_recipient_chat_id != str(peer)
            or dialog.business_connection_id != connection
            or trigger.business_connection_id != connection
        ):
            raise denied
        await check_queue(session, dialog.account_id, peer, "RU")
        await check_queue(session, TELEGRAM_MARK_BY_ACCOUNT_ID, owner, "BY")
    except AdmissionDenied as exc:
        raise denied from exc

    approved = datetime.now(UTC)
    # Waiting for the pair and queues can expire START before either preview.
    if (
        approved >= trigger.received_at + REVIEW
        or approved >= min(d.created_at for d in drafts) + REVIEW
    ):
        raise denied
    until = int((approved + WINDOW).timestamp())
    # Fixed PK, same transaction as the queue. Never release or recycle on expiry.
    session.add(AuditLog(
        id=SLOT, action=notices.C6, actor="gate", account_id=dialog.account_id,
        project_id=dialog.project_id,
        metadata_={"sequence": str(sequence_id), "pair": fingerprint, "until": until,
                   "approved": int(approved.timestamp()), "template": digest(TEXTS),
                   "revision": command.expected_context_revision,
                   "first_payload": command.expected_payload_sha256s[0],
                   "drafts": [str(d.id) for d in drafts]},
    ))
    return {"notice_generation": notices.C6, "notice_until": until,
            "notice_owner": notices.owner_digest(notices.C6, owner)}


async def _guard(
    session: AsyncSession, key: UUID, binding: tuple[str, int], probe: object,
) -> bool:
    """Check the isolated approval, both identities and the exact stopping event after probe."""
    await lock_dialog_ingress(session)
    slot = await session.get(AuditLog, SLOT)
    notice = await session.get(AuditLog, key)
    if (
        slot is None or notice is None or slot.action != notices.C6
        or notice.action != notices.ACTION
        or slot.account_id != TELEGRAM_MARK_RU_ACCOUNT_ID or slot.account_id != notice.account_id
        or slot.project_id != DEFAULT_PROJECT_ID or slot.project_id != notice.project_id
    ):
        return False
    plan, state = slot.metadata_, notice.metadata_
    until = plan["until"]
    if (
        state["generation"] != notices.C6 or state["state"] != "sending"
        or state["attempts"] != 1 or state["reason"] != "reply"
        or state["sequence"] != plan["sequence"] or state["until"] != until
        or key != notices.notice_key(TELEGRAM_MARK_RU_ACCOUNT_ID, plan["sequence"])
        or until != plan["approved"] + WINDOW.total_seconds()
        or plan["template"] != digest(TEXTS)
        or datetime.now(UTC).timestamp() >= until
    ):
        return False
    connection, owner, peer, fingerprint = await _binding(session, probe=probe)
    if binding != (connection, owner) or fingerprint != plan["pair"]:
        return False
    await check_queue(session, TELEGRAM_MARK_RU_ACCOUNT_ID, peer, "RU")
    await check_queue(session, TELEGRAM_MARK_BY_ACCOUNT_ID, owner, "BY")

    first, second = [UUID(i) for i in plan["drafts"]]
    head = await session.get(ReplyDraft, first)
    attempt = await session.scalar(select(SendAttempt).where(SendAttempt.reply_draft_id == first))
    tail = await session.get(ReplyDraft, second)
    if (
        attempt is None or attempt.status != "sent" or not attempt.finished_at
        or attempt.account_id != slot.account_id or attempt.project_id != slot.project_id
        or attempt.business_connection_id != connection or attempt.target_chat_id != str(peer)
        or not attempt.provider_message_id or not attempt.provider_message_id.isascii()
        or not attempt.provider_message_id.isdecimal()
        or attempt.provider_message_id.startswith("0") or tail is None
        or tail.account_id != slot.account_id or tail.project_id != slot.project_id
        or tail.reply_task_id != attempt.reply_task_id
        or tail.conversation_id != attempt.conversation_id
        or tail.draft_text != TEXTS[1]
        or head is None or head.draft_text != TEXTS[0]
        or head.prompt_context[notices.KEY]["id"] != plan["sequence"]
        or head.prompt_context[REVISION_KEY] != plan["revision"]
        or tail.prompt_context[REVISION_KEY] != plan["revision"]
    ):
        return False
    meta = tail.prompt_context[notices.KEY]
    if (
        meta["id"] != plan["sequence"] or meta["state"] != "cancelled"
        or meta.get("continued_by") or meta["stop_reason"] != "recipient_replied"
        or meta["stop_event_ref"] != state["event"]
        or meta["expected_recipient_chat_id"] != str(peer)
        or await session.scalar(select(SendAttempt.id).where(SendAttempt.reply_draft_id == second))
    ):
        return False
    receipt = await session.get(TelegramReceipt, UUID(state["event"]))
    if receipt is None or receipt.bot_key != TelegramConnectorKey.BUSINESS.value:
        return False
    dialog = await session.get(Conversation, tail.conversation_id)
    if dialog is None or dialog.account_id != slot.account_id or dialog.chat_id != str(peer):
        return False
    events, _, complete = await recent_dialog_events(
        session, scope=AccessScope(notices.WORKSPACE, PAIR, frozenset({DEFAULT_PROJECT_ID})),
        conversation=dialog, owner_id=owner, limit=1,
    )
    if not complete or len(events) != 1 or events[0]["event_ref"] != state["event"]:
        return False
    event = receipt.payload["business_message"]
    return bool(
        attempt.finished_at <= receipt.received_at
        and event["business_connection_id"] == connection
        and type(event["message_id"]) is int and event["message_id"] > 0
        and event["chat"]["type"] == "private" and type(event["chat"]["id"]) is int
        and type(event["from"]["id"]) is int and event["chat"]["id"] == peer
        and event["from"]["id"] == peer and event["from"]["is_bot"] is False
        and event["text"] == INTERRUPT and datetime.now(UTC).timestamp() < until
    )


async def dispatch_notice(
    factory: notices.Factory, telegram: TelegramClient, settings: Settings,
) -> None:
    await notices.dispatch_notice(factory, telegram, settings, trial_guard=_guard)
