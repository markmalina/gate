"""Shared receipt dependency for the four Telegram ingress routers."""

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db_session
from app.application.telegram_processing import TelegramReceiptStore
from app.infrastructure.telegram_processing import SqlTelegramReceiptStore

db_session_dependency = Depends(get_db_session)


def get_telegram_receipt_store(
    session: AsyncSession = db_session_dependency,
) -> TelegramReceiptStore:
    """Compose the existing atomic PostgreSQL receipt adapter for one request."""

    return SqlTelegramReceiptStore(session)
