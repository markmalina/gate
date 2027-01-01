"""One private stop notice per newly enrolled approval, never per draft.

Use the existing audit primary key for a unique durable intent. Claim before RPC.
Never lease a sending row to another sender, even after a crash.
"""

import hashlib
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import event, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.application.telegram_ack import clean_success, text_receipt_matches
from app.core.config import Settings
from app.models.domain import (
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    AuditLog,
    ReplyDraft,
    SendAttempt,
    TelegramBusinessConnection,
)
from app.services.telegram import TelegramApiError, TelegramClient

ACTION = "reply_sequence_owner_notice"
KEY = "reply_sequence"
WORKSPACE = "mark-personal"
Factory = async_sessionmaker[AsyncSession]
C6 = "gate-1008-c6-once"
C6_SLOT = uuid5(NAMESPACE_URL, "https://github.com/markmalina/gate/issues/722/c6-once")
C6Guard = Callable[[AsyncSession, UUID, tuple[str, int], object], Awaitable[bool]]
# Production runs the webhook and worker in one process. A restart or a
# separate process fails closed. Never reconstruct a wake-up from history.
_wake: tuple[UUID, float] | None = None


def _after_commit(session: Session, key: UUID, until: int) -> None:
    outer = session.get_transaction()
    if outer is None or session.in_nested_transaction():
        return

    def wake(committed: Session) -> None:
        global _wake
        if committed.get_transaction() is outer and not committed.in_nested_transaction():
            _wake = key, until

    event.listen(session, "after_commit", wake, once=True)


def _trial_key() -> UUID | None:
    if _wake and datetime.now(UTC).timestamp() < _wake[1]:
        return _wake[0]
    return None


def generation() -> str | None:
    """A fresh deployment UUID per activation. Never accept it from a caller."""
    value = os.getenv("GATE_REPLY_SEQUENCE_NOTICE_GENERATION", "")
    try:
        if str(UUID(value)) == value and UUID(value).version == 4:
            return hashlib.sha256(value.encode()).hexdigest()
    except ValueError:
        pass
    return None


def enrollment(workspace: str, account_id: UUID, owner: int | None) -> dict[str, str]:
    current = generation()
    if (current and workspace == WORKSPACE and account_id == TELEGRAM_MARK_RU_ACCOUNT_ID
            and owner and owner > 0):
        return {"notice_generation": current, "notice_owner": owner_digest(current, owner)}
    return {}


def owner_digest(current: str, owner: int) -> str:
    return hashlib.sha256(f"{current}/{owner}".encode()).hexdigest()


def notice_key(account_id: UUID, sequence_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"gate/{WORKSPACE}/{account_id}/{sequence_id}/stop")


async def record_stop(session: AsyncSession, draft: ReplyDraft, reason: str) -> None:
    meta = (draft.prompt_context or {}).get(KEY)
    if not isinstance(meta, dict) or not meta.get("notice_generation"):
        return
    if (draft.account_id != TELEGRAM_MARK_RU_ACCOUNT_ID or meta.get("workspace_id") != WORKSPACE
            or meta.get("stop_reason") == "owner_cancelled" or reason == "owner_cancelled"):
        return
    sequence = meta.get("id")
    if not isinstance(sequence, str):
        return
    key = notice_key(draft.account_id, sequence)
    enabled = generation() == meta["notice_generation"]
    extra: dict[str, Any] = {}
    if meta["notice_generation"] == C6:
        if reason != "recipient_replied" or meta.get("position") != 1:
            return
        until = meta.get("notice_until")
        if not isinstance(until, int):
            return
        extra = {"until": until, "event": meta.get("stop_event_ref")}
        enabled = generation() is None and datetime.now(UTC).timestamp() < until
        if enabled:
            _after_commit(session.sync_session, key, until)
    await session.execute(insert(AuditLog).values(
        id=key, actor="gate", action=ACTION,
        account_id=draft.account_id, project_id=draft.project_id,
        metadata_={
            **extra,
            "owner": meta.get("notice_owner"),
            "sequence": sequence, "generation": meta["notice_generation"],
            "state": "pending" if enabled else "disabled", "attempts": 0,
            "reason": "reply" if reason == "recipient_replied" else "stopped",
        },
    ).on_conflict_do_nothing(index_elements=[AuditLog.id]))


async def failed_attempt(session: AsyncSession, attempt: SendAttempt) -> None:
    if not generation() or attempt.account_id != TELEGRAM_MARK_RU_ACCOUNT_ID:
        return
    draft = await session.get(ReplyDraft, attempt.reply_draft_id)
    if draft is None or draft.account_id != attempt.account_id:
        return
    await record_stop(session, draft, "failed")


async def add_notice_status(
    session: AsyncSession, groups: dict[str, dict[str, Any]], accounts: frozenset[UUID],
    projects: frozenset[UUID], workspace: str,
) -> None:
    if workspace != WORKSPACE or TELEGRAM_MARK_RU_ACCOUNT_ID not in accounts:
        return
    stopped = {notice_key(TELEGRAM_MARK_RU_ACCOUNT_ID, key): group
               for key, group in groups.items() if group["state"] == "stopped"}
    if not stopped:
        return
    for group in stopped.values():
        group["owner_notice"] = {"state": "not_requested"}
    rows = await session.scalars(select(AuditLog).where(
        AuditLog.action == ACTION, AuditLog.id.in_(list(stopped)),
        AuditLog.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID, AuditLog.project_id.in_(projects),
    ))
    for row in rows:
        meta = row.metadata_
        state = meta["state"]
        if state == "pending" and meta.get("generation") == C6:
            if generation() or _trial_key() != row.id:
                state = "disabled"
        elif state == "pending" and meta.get("generation") != generation():
            state = "disabled"
        if state == "sending" and meta["started"] < datetime.now(UTC).timestamp() - 120:
            state = "unknown"
        stopped[row.id]["owner_notice"] = {
            "state": state, "attempts": meta["attempts"],
            "confirmed": state == "sent" and bool(meta.get("receipt")),
        }


async def owner_binding(session: AsyncSession) -> tuple[str, int] | None:
    conn = TelegramBusinessConnection
    row = (await session.execute(select(
        conn.business_connection_id, conn.user_chat_id,
    ).join(Account, Account.id == conn.account_id).where(
        Account.id == TELEGRAM_MARK_RU_ACCOUNT_ID, Account.is_active.is_(True),
        Account.read_enabled.is_(True), Account.send_enabled.is_(True),
        conn.is_enabled.is_(True), conn.telegram_user_id == Account.telegram_user_id,
        conn.user_chat_id == Account.telegram_user_id, conn.user_chat_id > 0,
    ))).one_or_none()
    if not row or not row[0] or not row[1]:
        return None
    return str(row[0]), int(row[1])


def matches(live: dict[str, Any], binding: tuple[str, int]) -> bool:
    data = live.get("result")
    return bool(
        live.get("ok") is True and isinstance(data, dict)
        and data.get("is_enabled") is True and data.get("id") == binding[0]
        and isinstance(data.get("user"), dict) and data["user"].get("id") == binding[1]
        and data.get("user_chat_id") == binding[1]
    )


async def render(
    session: AsyncSession, row: AuditLog, destination: int,
) -> str | None:
    meta = ReplyDraft.prompt_context[KEY]
    parts = (await session.execute(select(
        meta["position"].as_integer(), meta["size"].as_integer(),
        meta["expected_recipient_chat_id"].as_string(), SendAttempt.status,
        SendAttempt.provider_message_id, SendAttempt.finished_at,
    ).outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id).where(
        ReplyDraft.account_id == row.account_id, ReplyDraft.project_id == row.project_id,
        meta["workspace_id"].as_string() == WORKSPACE,
        meta["notice_generation"].as_string() == row.metadata_["generation"],
        meta["id"].as_string() == row.metadata_["sequence"],
    ).order_by(meta["position"].as_integer()).limit(51))).all()
    total = len(parts)
    if not 1 <= total <= 50 or any(
        p[0] != i or p[1] != total or p[2] == str(destination)
        for i, p in enumerate(parts)
    ):
        return None
    if any(p[3] in ("reserved", "sending") for p in parts):
        return ""
    sent = sum(1 for p in parts if p[3] == "sent" and p[4] and p[5])
    if any(p[3] == "unknown" or (p[3] == "sent" and not (p[4] and p[5])) for p in parts):
        return ("Серия остановлена. Исход одной отправки не подтверждён. "
                "Повтор заблокирован.")
    if sent == total:
        return None
    reason = " из-за нового ответа" if row.metadata_["reason"] == "reply" else ""
    return (f"Серия остановлена{reason}. Подтверждено {sent} из {total}. "
            f"Осталось {total - sent}. Продолжение только после просмотра.")


async def claim(
    factory: Factory, active: str, *, key: UUID | None = None,
) -> tuple[UUID, tuple[str, int], str] | None:
    async with factory.begin() as session:
        now = datetime.now(UTC)
        data = AuditLog.metadata_
        row = await session.scalar(select(AuditLog).where(
            *((AuditLog.id == key,) if key is not None else ()),
            AuditLog.action == ACTION, AuditLog.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID,
            data["state"].as_string() == "pending",
            data["generation"].as_string() == active,
            (data["after"].as_float().is_(None) | (data["after"].as_float() <= now.timestamp())),
        ).order_by(AuditLog.created_at, AuditLog.id).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        meta = row.metadata_
        binding = await owner_binding(session)
        if (not binding or row.created_at < now - timedelta(hours=1)
                or owner_digest(active, binding[1]) != meta.get("owner")):
            row.metadata_ = {**meta, "state": "unavailable"}
            return None
        fingerprint = hashlib.sha256(f"{binding[0]}/{binding[1]}".encode()).hexdigest()
        if meta.get("binding", fingerprint) != fingerprint:
            row.metadata_ = {**meta, "state": "unavailable"}
            return None
        message = await render(session, row, binding[1])
        if message is None:
            row.metadata_ = {**meta, "state": "unavailable"}
            return None
        if not message:
            row.metadata_ = {**meta, "after": now.timestamp() + 5}
            return None
        row.metadata_ = {**meta, "state": "sending", "binding": fingerprint,
                         "attempts": meta["attempts"] + 1, "started": now.timestamp()}
        return row.id, binding, message


async def dispatch_notice(
    factory: Factory, telegram: TelegramClient, settings: Settings,
    *, trial_guard: C6Guard | None = None,
) -> None:
    global _wake
    active = generation()
    key = _trial_key() if active is None and trial_guard is not None else None
    trial = key is not None
    if key is not None:
        active = C6
    if not (active and settings.gate_send_enabled and settings.gate_account_ru_send_enabled
            and settings.gate_workspace_id == WORKSPACE
            and settings.telegram_bot_username == "gate_m_bot"):
        return
    try:
        item = await claim(factory, active, key=key)
    finally:
        if trial:
            _wake = None
    if not item:
        return
    identifier, binding, message = item
    state = "unavailable"
    receipt: int | None = None
    wait: int | None = None
    started = False
    try:
        live = await telegram.get_business_connection(business_connection_id=binding[0])
        async with factory() as session:
            current = await owner_binding(session)
            allowed = not trial
            if trial and trial_guard is not None:
                allowed = await trial_guard(session, identifier, binding, live)
        if (allowed and current == binding and matches(live, binding)
                and generation() == (None if trial else active)):
            started = True
            response = await telegram.send_message(chat_id=str(binding[1]), text=message)
            result = response.get("result")
            state = "unknown"
            if clean_success(response) and isinstance(result, dict):
                mid = result.get("message_id")
                if type(mid) is int and mid > 0 and text_receipt_matches(
                    result, chat_id=str(binding[1]), business_connection_id=None, text=message,
                ):
                    receipt, state = mid, "sent"
    except TelegramApiError as exc:
        state = "unknown" if started else "unavailable"
        if exc.error_code == 429 and exc.http_status in (200, 429) and exc.retry_after:
            state, wait = "rejected", exc.retry_after
        elif exc.error_code in (400, 401, 403, 404) and exc.http_status == exc.error_code:
            state = "rejected"
    except Exception:
        state = "unknown" if started else "unavailable"
    async with factory.begin() as session:
        row = await session.get(AuditLog, identifier, with_for_update=True)
        if row is None or row.metadata_["state"] != "sending":
            return
        now = datetime.now(UTC).timestamp()
        meta = {**row.metadata_, "state": state, "receipt": receipt, "finished": now}
        if wait and meta["attempts"] < 3 and not trial:
            meta.update(state="pending", after=now + wait)
        row.metadata_ = meta
