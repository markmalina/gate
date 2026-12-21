"""One immutable owner decision per name, backed by the existing audit journal."""

from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.telegram_emoji import SET_NAME, assignable, valid_id
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, AuditLog

ACTION = "gate.emoji.bind.v1"


def _identity(name: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"gate/mark-personal/{SET_NAME}/{ACTION}/{name}")


async def bindings(session: AsyncSession, names: set[str] | None = None) -> dict[str, str]:
    query = select(AuditLog.id, AuditLog.metadata_).where(
        AuditLog.action == ACTION, AuditLog.account_id == TELEGRAM_MARK_RU_ACCOUNT_ID,
    )
    if names is not None:
        query = query.where(AuditLog.id.in_([_identity(n) for n in names]))
    result: dict[str, str] = {}
    for uid, data in await session.execute(query):
        name, key = data.get("name"), data.get("custom_emoji_id")
        if (data.get("set") == SET_NAME and assignable(name) and valid_id(key)
                and uid == _identity(name)):
            result[name] = key
    return result


async def bind(session: AsyncSession, name: str, key: str) -> str:
    """The unique PK serializes concurrent writers, including after a lost response."""
    if not assignable(name) or not valid_id(key):
        raise ValueError("invalid binding")
    async with session.begin():
        created = await session.scalar(
            insert(AuditLog).values(
                id=_identity(name), actor="mark-personal", action=ACTION,
                account_id=TELEGRAM_MARK_RU_ACCOUNT_ID,
                metadata_={"set": SET_NAME, "name": name, "custom_emoji_id": key},
            ).on_conflict_do_nothing(index_elements=["id"]).returning(AuditLog.id)
        )
        if created is not None:
            return "created"
        current = await bindings(session, {name})
        return "unchanged" if current.get(name) == key else "conflict"
