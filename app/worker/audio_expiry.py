"""Owner policy #989. Expire only local audio in the named Gate installation."""

import asyncio
import logging
import os
from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)
Factory = async_sessionmaker[AsyncSession]
_TARGET = {
    "RAILWAY_PROJECT_ID": "972b6ab7-988a-421c-abfa-425451ad714f",
    "RAILWAY_ENVIRONMENT_ID": "a148b138-44b3-4349-9d4b-292880503055",
    "RAILWAY_SERVICE_ID": "099cbf8c-1d94-43fe-8714-90725bf93998",
}
_ACCOUNTS = "'0d8e025f-323d-5e86-a44c-a620f690ae4f','0f26e375-e470-5aa2-9a4e-c2f9ad9d24b2'"
_SCOPE = {
    "phone_call_recordings": "workspace_key='mark-personal'",
    "telegram_voice_archives": f"account_id IN ({_ACCOUNTS})",
    "watch_voice_notes": "workspace_key='mark-personal'",
}
# A fixed rolling budget across restarts and replicas. Never split one object.
_BUDGET = 128 * 1024**2
_USAGE = " UNION ALL ".join(
    f"""SELECT size_bytes FROM public.{table}
        WHERE original_receipt->>'disposition'='gate_expired_14d_v1'
        AND CAST(original_receipt->>'deleted_at' AS timestamptz)
            >= transaction_timestamp() - interval '6 minutes'"""
    for table in _SCOPE
)
_LOCK = text("SELECT pg_try_advisory_xact_lock(988,1) AND pg_try_advisory_xact_lock(989,1)")


def enabled(workspace: str, env: Mapping[str, str] = os.environ) -> bool:
    return (
        workspace == "mark-personal"
        and env.get("GATE_AUDIO_EXPIRY_DISABLED", "0") == "0"
        and all(env.get(k) == v for k, v in _TARGET.items())
    )


def _statement(table: str) -> str:
    scope = _SCOPE[table]
    return f"""
    WITH picked AS (
        SELECT id FROM public.{table}
        WHERE {scope} AND data IS NOT NULL AND original_receipt IS NULL
          AND received_at < transaction_timestamp() - interval '336 hours'
          AND size_bytes > 0 AND size_bytes <= :available
        ORDER BY received_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
    )
    UPDATE public.{table} AS a
       SET data=NULL, original_receipt=jsonb_build_object(
            'disposition','gate_expired_14d_v1',
            'reason','Удалён как неактуальный для очистки базы',
            'row',a.id::text,'sha256',a.sha256,'size_bytes',a.size_bytes,
            'cutoff',transaction_timestamp()-interval '336 hours',
            'deleted_at',transaction_timestamp())
      FROM picked WHERE a.id=picked.id AND a.original_receipt IS NULL
       AND a.received_at < transaction_timestamp() - interval '336 hours'
       AND a.size_bytes=octet_length(a.data) AND encode(sha256(a.data),'hex')=a.sha256
    RETURNING a.size_bytes
    """


async def expire_one(factory: Factory) -> tuple[str, int] | None:
    async with factory.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='500ms'"))
        await db.execute(text("SET LOCAL statement_timeout='30s'"))
        await db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        if not await db.scalar(_LOCK):
            return None
        if await db.scalar(
            text(f"SELECT EXISTS(SELECT FROM public.accounts WHERE id NOT IN ({_ACCOUNTS}))")
        ):
            raise RuntimeError("installation scope changed")
        # A long-lived snapshot can hold back reclamation while a backup runs.
        if await db.scalar(
            text(
                "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE pid<>pg_backend_pid() "
                "AND datname=current_database() AND xact_start < now()-interval '2 minutes')"
            )
        ):
            return None
        used = await db.scalar(text(f"SELECT coalesce(sum(size_bytes),0) FROM ({_USAGE}) s"))
        remaining = _BUDGET - int(used or 0)
        if remaining <= 0:
            return None
        for table in _SCOPE:
            size = await db.scalar(text(_statement(table)), {"available": remaining})
            if size:
                return table, int(size)
    return None


async def expiry_loop(factory: Factory) -> None:
    # Let startup and readiness finish. This loop has no Dropbox or model access.
    await asyncio.sleep(45)
    while True:
        try:
            result = await expire_one(factory)
            if result is None:
                logger.info("audio_expiry_14d idle")
                await asyncio.sleep(360)
            else:
                logger.info("audio_expiry_14d table=%s bytes=%s", *result)
                await asyncio.sleep(2)
        except Exception as exc:
            logger.error("audio_expiry_14d stopped type=%s", type(exc).__name__)
            await asyncio.sleep(360)
