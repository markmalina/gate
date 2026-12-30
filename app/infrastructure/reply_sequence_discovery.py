"""One PostgreSQL snapshot, bounded fetches, no provider calls or row locks."""

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

from sqlalchemy import (
    RowMapping,
    String,
    and_,
    func,
    literal_column,
    or_,
    select,
    text,
    true,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.reply_sequences import MAX_SEQUENCE_DRAFTS
from app.infrastructure.reply_sequences import SEQUENCE_CONTEXT_KEY
from app.models.domain import ReplyDraft, SendAttempt, SendAttemptStatus

# Bound one cursor fetch, never the number of eligible journals in a tick.
FETCH_ROWS = 64

# Keep these fixed keys and states literal so even a generic prepared plan
# can use a partial index. Older approvals have no dispatch_mode.
_ACTIVE = (
    "(prompt_context -> 'reply_sequence' ->> 'state') = 'scheduled' "
    "AND (prompt_context -> 'reply_sequence' ->> 'dispatch_mode') IS DISTINCT FROM 'work'"
)

# A lower bound to the second for UTC ISO appointments, without a fallible
# timestamp cast. Other offsets and legacy forms go to the usual Python parser.
# This bound is NOT a delivery decision. The exact interval and predecessor
# checks stay in the shared application code.
_BOUND = """
CASE WHEN prompt_context -> 'reply_sequence' ->> 'scheduled_at'
    ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?([+]00([:]00)?|Z)$'
     THEN replace(left(prompt_context -> 'reply_sequence' ->> 'scheduled_at', 19), ' ', 'T')
     ELSE '' END COLLATE "C"
"""


async def journal_pages(
    session: AsyncSession, *, now: datetime | None,
) -> AsyncIterator[Sequence[RowMapping]]:
    """One complete journal per yield. Omit cutoff to inspect future and blocked journals."""
    meta = ReplyDraft.prompt_context[SEQUENCE_CONTEXT_KEY]
    journal = (
        ReplyDraft.account_id, ReplyDraft.project_id, ReplyDraft.conversation_id,
        ReplyDraft.reply_task_id, meta["workspace_id"].as_string().label("workspace"),
        meta["principal_subject"].as_string().label("subject"), meta["id"].as_string().label("seq"),
    )
    keys = select(*journal).where(text(_ACTIVE)).group_by(*journal)
    if now is not None:
        # Look up attempts only for active drafts via uq_send_attempts_reply_draft_id.
        # OFFSET 0 keeps this correlated lookup local in PostgreSQL even when
        # estimates for the JSON predicate favour hashing the full attempt log.
        # It discards no positions. The second join still loads whole journals.
        attempt = (
            select(SendAttempt.id, SendAttempt.status, SendAttempt.finished_at)
            .where(SendAttempt.reply_draft_id == ReplyDraft.id)
            .correlate(ReplyDraft)
            .offset(0)
            .lateral()
        )
        bound = func.min(literal_column(_BOUND, String)).filter(attempt.c.id.is_(None))
        blocked_head = and_(
            meta["position"].as_string() == "0",
            attempt.c.id.is_not(None),
            or_(attempt.c.status != SendAttemptStatus.SENT.value,
                attempt.c.finished_at.is_(None)),
        )
        keys = (
            keys.outerjoin(attempt, true())
            .add_columns(bound.label("appointment"))
            .having(
                bound <= now.astimezone(UTC).isoformat(timespec="seconds")[:19],
                func.bool_or(blocked_head).is_not(True),
            )
        )
    active = keys.cte("active_journals")
    identity = tuple(active.c)[:len(journal)]
    order = (active.c.appointment, *identity) if now is not None else identity
    # The second SELECT gets every position of the selected journals, including
    # stops and predecessors. A single statement gives both SELECTs one snapshot.
    positions = (
        select(
            *identity, ReplyDraft.id.label("draft_id"), meta.label("metadata"),
            SendAttempt.status.label("attempt_status"),
            SendAttempt.finished_at.label("attempt_finished_at"),
        )
        .select_from(ReplyDraft)
        .join(active, tuple_(*journal) == tuple_(*identity))
        .outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id)
        .order_by(*order)
        .execution_options(yield_per=FETCH_ROWS)
    )
    stream = await session.stream(positions)
    rows: list[RowMapping] = []
    previous: tuple[object, ...] | None = None
    try:
        async for page in stream.mappings().partitions(FETCH_ROWS):
            for row in page:
                current = tuple(row[column] for column in identity)
                if current != previous:
                    if rows and len(rows) <= MAX_SEQUENCE_DRAFTS:
                        yield rows
                    previous, rows = current, []
                # Keep one overflow marker. Never authorize a truncated journal.
                if len(rows) <= MAX_SEQUENCE_DRAFTS:
                    rows.append(row)
        if rows and len(rows) <= MAX_SEQUENCE_DRAFTS:
            yield rows
    finally:
        await stream.close()
