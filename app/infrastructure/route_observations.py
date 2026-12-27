"""One bounded read-only observation. Nothing from a payload leaves PostgreSQL."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Delays are measured from eligibility, not receipt. An in-flight operation
# without a lock time is not evidence that the worker is making progress.
_ROUTES = """
WITH inbox AS (
    SELECT status, locked_at, delivered_at,
           CASE WHEN status IN ('pending', 'retry_scheduled') AND available_at <= now()
                THEN floor(extract(epoch FROM now() - available_at))::bigint END AS age
    FROM telegram_outbox_events
), ingress AS (
    SELECT count(age) AS due,
           count(*) FILTER (WHERE age < 120) AS due_under_120s,
           count(*) FILTER (WHERE age >= 120 AND age < 600) AS due_120_to_600s,
           count(*) FILTER (WHERE age >= 600) AS due_over_600s,
           max(age) AS oldest_due_seconds,
           count(*) FILTER (WHERE status = 'processing') AS leases,
           count(*) FILTER (WHERE status = 'processing' AND locked_at IS NULL)
               AS missing_lease_time,
           extract(epoch FROM now() -
               max(delivered_at) FILTER (WHERE status = 'delivered'))::bigint
               AS last_delivery_seconds,
           extract(epoch FROM now() -
               min(locked_at) FILTER (WHERE status = 'processing'))::bigint
               AS oldest_lease_seconds,
           count(*) FILTER (WHERE status = 'dead_letter') AS dead_letters,
           count(*) FILTER (WHERE status NOT IN
               ('pending','retry_scheduled','processing','dead_letter','delivered'))
               AS unclassified
    FROM inbox
), outbound AS (
    SELECT count(*) FILTER (WHERE status = 'unknown') AS unknown_sends,
           count(*) FILTER (WHERE status IN ('reserved', 'sending')) AS active_sends,
           extract(epoch FROM now() - min(reserved_at)
               FILTER (WHERE status IN ('reserved','sending')))::bigint AS oldest_send_seconds,
           extract(epoch FROM now() - max(finished_at)
               FILTER (WHERE status = 'sent'))::bigint AS last_sent_seconds
    FROM send_attempts
), notices AS (
    SELECT count(*) FILTER (WHERE metadata->>'state' = 'unknown') AS unknown_notices,
           count(*) FILTER (WHERE metadata->>'state' = 'sending') AS sending_notices,
           count(*) FILTER (WHERE metadata->>'state' = 'pending') AS pending_notices
    FROM audit_logs WHERE action = 'reply_sequence_owner_notice'
)
SELECT ingress.*, outbound.*, notices.*,
       (current_setting('default_transaction_read_only') = 'on' OR pg_is_in_recovery())
           AS read_only,
       has_table_privilege('telegram_outbox_events', 'UPDATE') AND
       has_table_privilege('telegram_outbox_events', 'INSERT') AS queue_permissions
FROM ingress CROSS JOIN outbound CROSS JOIN notices
"""


async def read_routes(factory: async_sessionmaker[AsyncSession]) -> dict[str, int | bool | None]:
    async with asyncio.timeout(3), factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout = '1500ms'"))
        result = await session.execute(text(_ROUTES))
        row = dict(result.mappings().one())
        if any(value is not None and type(value) not in (int, bool) for value in row.values()):
            raise ValueError("unexpected_metric_type")
        return row
