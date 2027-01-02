"""Owner Business Stories. Immutable, content-free PostgreSQL receipts fence retries."""

import hashlib
import hmac
from datetime import timedelta
from uuid import UUID, uuid5

from sqlalchemy import Table, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.telegram_ack import clean_success
from app.models.domain import Account, AuditLog, TelegramBusinessConnection
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.story_contract import (
    StoryCheck,
    StoryExecute,
    StoryPrepare,
    StoryResult,
    prepare_file,
)
from app.services.telegram import TelegramClient

ACTOR = "gate.story.business.v1"


async def binding(session: AsyncSession, account_id: UUID) -> tuple[str, int]:
    conn = TelegramBusinessConnection
    row = (await session.execute(
        select(conn.business_connection_id, conn.telegram_user_id, conn.user_chat_id,
               Account.telegram_user_id)
        .join(Account, conn.account_id == Account.id)
        .where(Account.id == account_id, Account.owner == "mark-personal",
               Account.is_active.is_(True), Account.read_enabled.is_(True),
               Account.send_enabled.is_(True), conn.is_enabled.is_(True),
               conn.last_error.is_(None))
    )).one_or_none()
    if (row is None or not row[0] or type(row[1]) is not int
            or not row[1] == row[2] == row[3] > 0):
        raise CommandRuntimeError("story_connection_unavailable")
    return row[0], row[1]


async def can_post(telegram: TelegramClient, connection: str, owner: int) -> bool:
    raw = await telegram.get_business_connection(business_connection_id=connection)
    result = raw.get("result")
    if (not clean_success(raw) or not isinstance(result, dict)
            or result.get("id") != connection or result.get("is_enabled") is not True
            or result.get("user_chat_id") != owner or result.get("user", {}).get("id") != owner):
        raise CommandRuntimeError("story_connection_mismatch")
    return (result.get("rights") or {}).get("can_manage_stories") is True


async def event(session: AsyncSession, op: UUID, account_id: UUID,
                stage: str, **fields: str | int) -> bool:
    table = AuditLog.__table__
    assert isinstance(table, Table)
    statement = insert(table).values(
        id=uuid5(op, stage), actor=ACTOR, action=stage, account_id=account_id,
        metadata={"operation": op.hex, **fields},
    ).on_conflict_do_nothing(index_elements=["id"]).returning(AuditLog.id)
    return (await session.scalar(statement)) is not None


async def status(session: AsyncSession, account_id: UUID, op: UUID,
                 namespace: str) -> dict[str, object]:
    rows = (await session.scalars(
        select(AuditLog).where(
            AuditLog.id.in_([uuid5(op, s) for s in ("preview", "dispatch", "ack")]),
            AuditLog.account_id == account_id, AuditLog.actor == ACTOR,
        )
    )).all()
    facts = {row.action: row for row in rows}
    preview = facts.get("preview")
    if preview is None or preview.metadata_.get("client") != namespace:
        raise CommandRuntimeError("story_operation_not_found")
    common = {"operation_id": "story_" + op.hex}
    if "ack" in facts:
        return {**common, "state": "succeeded", "story_id": facts["ack"].metadata_["story_id"]}
    if "dispatch" in facts:
        return {**common, "state": "unknown", "next": "Never retry or change route."}
    expiry = preview.created_at + timedelta(minutes=15)
    return {**common, "state": "prepared" if utc_now() < expiry else "expired",
            "expires_at": expiry.isoformat(), "digest": preview.metadata_["digest"]}


async def business_story(
    session: AsyncSession, telegram: TelegramClient, account: str, account_id: UUID,
    namespace: str, key: bytes, query: StoryCheck, hosts: tuple[str, ...],
) -> dict[str, object]:
    if query.route != "business":
        raise CommandRuntimeError("story_route_mismatch")
    if isinstance(query, StoryResult):
        result = await status(session, account_id, UUID(hex=query.operation_id[6:]), namespace)
        result.pop("digest", None)
        return result

    connection, owner = await binding(session, account_id)
    await session.rollback()
    if not await can_post(telegram, connection, owner):
        return {"state": "blocked", "reason": "can_manage_stories_required"}
    if not isinstance(query, StoryPrepare):
        return {"state": "ready", "can_manage_stories": True, "audience": "telegram_default"}

    op = uuid5(account_id, f"{ACTOR}/{namespace}/{query.request_key}")
    tokens = RxTokens(hmac.digest(key, ACTOR.encode(), "sha256"), owner, namespace)
    file, preview, digest = await prepare_file(account, query, hosts)
    digest = hashlib.sha256(f"{connection}/{owner}/{digest}".encode()).hexdigest()
    ticket = {"purpose": ACTOR, "operation": op.hex, "digest": digest}
    execute = isinstance(query, StoryExecute)
    if isinstance(query, StoryExecute):
        if (query.operation_id != "story_" + op.hex
                or tokens.decode(query.approval) != ticket):
            raise CommandRuntimeError("story_approval_mismatch")
        if not await can_post(telegram, connection, owner):
            raise CommandRuntimeError("story_right_revoked")

    async with session.begin():
        if await binding(session, account_id) != (connection, owner):
            raise CommandRuntimeError("story_connection_mismatch")
        if not execute:
            await event(session, op, account_id, "preview", client=namespace, digest=digest)
        current = await status(session, account_id, op, namespace)
        if current["state"] != "prepared":
            current.pop("digest", None)
            return current
        if current.pop("digest") != digest:
            raise CommandRuntimeError("story_key_reused")
        if not execute:
            return {**current, "preview": preview, "approval": tokens.encode(ticket)}
        if not await event(session, op, account_id, "dispatch"):
            return await status(session, account_id, op, namespace)

    # Committed dispatch before any bytes leave for Telegram, including on cancellation.
    answer = await telegram.post_story(
        connection=connection, kind=query.kind, data=file.data,
        media=preview["file"], caption=query.caption, hours=query.hours,
        protect=query.protect_content,
    )
    story = answer.get("result")
    if (not clean_success(answer) or not isinstance(story, dict)
            or story.get("chat", {}).get("id") != owner
            or story["chat"].get("type") != "private"
            or type(story.get("id")) is not int or story["id"] <= 0):
        return {"state": "unknown", "operation_id": "story_" + op.hex}
    async with session.begin():
        await event(session, op, account_id, "ack", story_id=story["id"])
    return {"state": "succeeded", "operation_id": "story_" + op.hex, "story_id": story["id"]}
