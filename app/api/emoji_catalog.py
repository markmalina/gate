"""Only the fixed public pack name is sent to Telegram."""

import hmac
from typing import Any

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.telegram_emoji import (
    ALTS,
    NAME,
    SET_NAME,
    Catalog,
    Pack,
    assignable,
    parse_pack,
)
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure.emoji_bindings import bindings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.services.telegram import TelegramClient


def is_owner(settings: Settings, principal: Principal) -> bool:
    subject = settings.gate_watch_voice_work_owner_subject.get_secret_value()
    return bool(
        subject.strip() and principal.auth_method == "oauth2"
        and hmac.compare_digest(subject.encode(), principal.subject.encode())
        and principal.access_scope.workspace_id == settings.gate_workspace_id == "mark-personal"
        and TELEGRAM_MARK_RU_ACCOUNT_ID in principal.access_scope.account_ids
    )


async def live_pack(telegram: TelegramClient | None) -> Pack | None:
    if telegram is None:
        return None
    try:
        response = await telegram.get_sticker_set(SET_NAME)
    except (httpx.HTTPError, RuntimeError, ValueError):
        return None
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    return parse_pack(response.get("result"))


async def for_markdown(
    params: dict[str, Any], telegram: TelegramClient | None,
    owner_session: AsyncSession | None = None,
) -> Catalog:
    text = params.get("text")
    if (params.get("text_format") != "markdown" or not isinstance(text, str)
            or len(text) > 65536):
        return {}
    requested = set(NAME.findall(text))
    if not requested:
        return {}
    pack = await live_pack(telegram)
    if pack is None:
        return {}
    manual = {n for n in requested if assignable(n)}
    registered: dict[str, str] = {}
    if manual and owner_session is not None:
        try:
            registered = await bindings(owner_session, manual)
        except SQLAlchemyError:
            await owner_session.rollback()
            return {}
    return {n: pair for n in requested.union(ALTS) if (pair := pack.resolve(n, registered))}
