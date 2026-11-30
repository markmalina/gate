"""Read selected broadcast subscriptions and supply sources for a Work summary."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import AliasChoices, AwareDatetime, Field, field_validator, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import SNAPSHOT_SECONDS, decode_dialog_ref
from app.personal_telegram.ru_history import (
    ChannelGrant,
    HistoryItem,
    HistoryQuery,
    read_ru_history,
)
from app.personal_telegram.rx_contract import RxInput
from app.personal_telegram.rx_operations import RxTokens

CHANNEL_POSTS_TOOL = "gate_personal_ru_channel_posts"
CHANNEL_SUMMARY_TOOL = "gate_personal_ru_channel_summary"
_MAX_CHANNELS = 3


class ChannelPostsQuery(RxInput):
    peer_refs: list[str] | None = Field(default=None, min_length=1, max_length=_MAX_CHANNELS)
    cursor: str | None = Field(default=None, min_length=1, max_length=24000)
    page_size: int = Field(default=3, ge=1, le=5)

    @field_validator("peer_refs")
    @classmethod
    def valid_references(cls, refs: list[str] | None) -> list[str] | None:
        if refs is not None and any(not 0 < len(ref) <= 1600 for ref in refs):
            raise ValueError("Expected catalog peer references")
        return refs

    @model_validator(mode="after")
    def validate_target(self) -> ChannelPostsQuery:
        if self.cursor is not None:
            if self.model_fields_set != {"cursor"}:
                raise ValueError("Pass the continuation by itself")
        elif self.peer_refs is None:
            raise ValueError("Select one to three subscriptions from the catalog")
        return self


class ChannelSummaryQuery(RxInput):
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    cursor: str | None = Field(default=None, min_length=1, max_length=24000)
    from_at: AwareDatetime | None = Field(
        default=None, validation_alias=AliasChoices("from", "from_at"),
    )
    until: AwareDatetime | None = None
    count: int = Field(default=100, ge=1, le=200)
    page_size: int = Field(default=10, ge=1, le=20)

    @model_validator(mode="after")
    def validate_period(self) -> ChannelSummaryQuery:
        if self.cursor is not None:
            if self.model_fields_set != {"cursor"}:
                raise ValueError("Pass the continuation by itself")
        elif (
            self.peer_ref is None or self.from_at is None or self.until is None
            or self.from_at >= self.until
        ):
            raise ValueError("Select a channel and an inclusive start and exclusive end")
        return self


CHANNEL_INPUTS: dict[str, type[RxInput]] = {
    CHANNEL_POSTS_TOOL: ChannelPostsQuery,
    CHANNEL_SUMMARY_TOOL: ChannelSummaryQuery,
}
ChannelQuery = ChannelPostsQuery | ChannelSummaryQuery
Coverage = Literal["complete", "more", "scan_limit", "count_limit", "access_denied"]
TextStatus = Literal[
    "available", "protected", "forwarded_content", "official_telegram_required",
    "content_not_granted",
]


class ChannelSource(RxInput):
    post: HistoryItem
    text_status: TextStatus


class ChannelResult(RxInput):
    peer_ref: str
    coverage: Coverage
    post_count: int
    scanned: int
    oldest_post_at: AwareDatetime | None = None
    newest_post_at: AwareDatetime | None = None
    sources: list[ChannelSource] = Field(max_length=20)
    reason: Literal["history_dialog_unavailable", "history_reselect_dialog"] | None = None


class ChannelPage(RxInput):
    as_of: AwareDatetime
    from_at: AwareDatetime | None = None
    until: AwareDatetime | None = None
    post_count: int
    items: list[ChannelResult] = Field(max_length=_MAX_CHANNELS)
    next_cursor: str | None = Field(max_length=24000)
    history_rpc_count: int = Field(ge=0, le=4 * _MAX_CHANNELS)


class _SourceCursor(RxInput):
    peer_ref: str
    cursor: str | None = None
    post_count: int = 0
    scanned: int = 0
    oldest_post_at: AwareDatetime | None = None
    newest_post_at: AwareDatetime | None = None


def _source(post: HistoryItem, *, official_client: bool) -> ChannelSource:
    status: TextStatus = "content_not_granted"
    if post.text or post.caption:
        status = "available"
    elif post.protected:
        status = "protected"
    elif post.forwarded_from is not None:
        status = "forwarded_content"
    elif official_client:
        status = "official_telegram_required"
    return ChannelSource(post=post, text_status=status)


async def read_ru_channels(
    client: Any, query: ChannelQuery, tokens: RxTokens, *, owner_id: int,
    by_id: int | None, bot_id: int | None, channel_grant: ChannelGrant | None,
) -> ChannelPage:
    now = int(datetime.now(UTC).timestamp())
    if isinstance(query, ChannelSummaryQuery):
        purpose = "ru-channel-summary-v1"
        from_at, until, count = query.from_at, query.until, query.count
        refs = [query.peer_ref] if query.peer_ref is not None else []
    else:
        purpose = "ru-channel-posts-v1"
        from_at, until, count = None, None, 100
        refs = query.peer_refs or []
    total = 0
    if query.cursor is not None:
        try:
            data = tokens.decode(query.cursor)
            as_of = data["as_of"]
            if data["purpose"] != purpose or not 0 <= now - as_of <= SNAPSHOT_SECONDS:
                raise ValueError("Invalid continuation")
            states = [_SourceCursor.model_validate(state) for state in data["sources"]]
            total = data["post_count"]
            from_at, until = (
                datetime.fromisoformat(value) if value is not None else None
                for value in data["period"]
            )
        except (CommandRuntimeError, KeyError, TypeError, ValueError):
            raise CommandRuntimeError("channel_cursor_invalid_or_expired") from None
    else:
        as_of = now
        peers = set()
        states = []
        for ref in refs:
            peer, entry, _, _ = decode_dialog_ref(ref, tokens, now)
            if entry.kind != "channel":
                raise CommandRuntimeError("channel_selection_required")
            if peer in peers:
                raise CommandRuntimeError("history_duplicate_dialog")
            peers.add(peer)
            states.append(_SourceCursor(peer_ref=ref))

    items = []
    pending = []
    calls = 0

    async def request(rpc: Any) -> Any:
        nonlocal calls
        calls += 1
        return await client(rpc)

    for state in states:
        history_query = (
            HistoryQuery(cursor=state.cursor)
            if state.cursor is not None
            else HistoryQuery(
                peer_ref=state.peer_ref, from_at=from_at, until=until,
                count=count, page_size=query.page_size,
            )
        )
        try:
            page = await read_ru_history(
                request, history_query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
                subscription=True, channel_grant=channel_grant,
            )
        except CommandRuntimeError as exc:
            if str(exc) == "history_dialog_unavailable":
                reason: Literal["history_dialog_unavailable", "history_reselect_dialog"] = (
                    "history_dialog_unavailable"
                )
            elif str(exc) == "history_reselect_dialog":
                reason = "history_reselect_dialog"
            else:
                raise
            items.append(ChannelResult(
                peer_ref=state.peer_ref, coverage="access_denied", reason=reason,
                post_count=state.post_count, scanned=state.scanned,
                oldest_post_at=state.oldest_post_at, newest_post_at=state.newest_post_at,
                sources=[],
            ))
            continue

        dates = [post.sent_at for post in page.items]
        if dates:
            state.oldest_post_at = min(state.oldest_post_at or dates[-1], dates[-1])
            state.newest_post_at = max(state.newest_post_at or dates[0], dates[0])
        state.post_count += len(page.items)
        state.scanned = page.scanned
        total += len(page.items)
        coverage: Coverage = "count_limit" if page._count_limited else page.coverage
        official_client = page._channel_text_reason == "official_telegram_required"
        items.append(ChannelResult(
            peer_ref=state.peer_ref, coverage=coverage,
            post_count=state.post_count, scanned=state.scanned,
            oldest_post_at=state.oldest_post_at, newest_post_at=state.newest_post_at,
            sources=[_source(post, official_client=official_client) for post in page.items],
        ))
        if page.next_cursor is not None:
            state.cursor = page.next_cursor
            pending.append(state.model_dump(mode="json"))

    continuation = tokens.encode({
        "purpose": purpose, "as_of": as_of, "sources": pending, "post_count": total,
        "period": [value.isoformat() if value is not None else None for value in (from_at, until)],
    }) if pending else None
    return ChannelPage(
        as_of=datetime.fromtimestamp(as_of, UTC), from_at=from_at, until=until,
        post_count=total, items=items, next_cursor=continuation, history_rpc_count=calls,
    )
