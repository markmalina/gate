"""Bounded history orchestration and compatibility exports."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import (
    normalize,
)
from app.personal_telegram.history_contract import (
    _ACCESS_ERRORS as _ACCESS_ERRORS,
)
from app.personal_telegram.history_contract import (
    _COVERAGE as _COVERAGE,
)
from app.personal_telegram.history_contract import (
    _FILTERS as _FILTERS,
)
from app.personal_telegram.history_contract import (
    _INBOX_COVERAGE as _INBOX_COVERAGE,
)
from app.personal_telegram.history_contract import (
    _MAX_ID as _MAX_ID,
)
from app.personal_telegram.history_contract import (
    _MAX_PEERS as _MAX_PEERS,
)
from app.personal_telegram.history_contract import (
    _REFERENCE_TTL as _REFERENCE_TTL,
)
from app.personal_telegram.history_contract import (
    _SCAN_LIMIT as _SCAN_LIMIT,
)
from app.personal_telegram.history_contract import (
    _SCAN_PAGE as _SCAN_PAGE,
)
from app.personal_telegram.history_contract import (
    _SOURCE_ERRORS as _SOURCE_ERRORS,
)
from app.personal_telegram.history_contract import (
    HISTORY_ENTITIES_HEADER as HISTORY_ENTITIES_HEADER,
)
from app.personal_telegram.history_contract import (
    HISTORY_PATH as HISTORY_PATH,
)
from app.personal_telegram.history_contract import (
    HISTORY_STOP_HEADER as HISTORY_STOP_HEADER,
)
from app.personal_telegram.history_contract import (
    HISTORY_TOOL as HISTORY_TOOL,
)
from app.personal_telegram.history_contract import (
    INBOX_TOOL as INBOX_TOOL,
)
from app.personal_telegram.history_contract import (
    Author as Author,
)
from app.personal_telegram.history_contract import (
    ChannelGrant as ChannelGrant,
)
from app.personal_telegram.history_contract import (
    Direction as Direction,
)
from app.personal_telegram.history_contract import (
    HistoryItem as HistoryItem,
)
from app.personal_telegram.history_contract import (
    HistoryPage as HistoryPage,
)
from app.personal_telegram.history_contract import (
    HistoryPageFields as HistoryPageFields,
)
from app.personal_telegram.history_contract import (
    HistoryQuery as HistoryQuery,
)
from app.personal_telegram.history_contract import (
    HistoryTarget as HistoryTarget,
)
from app.personal_telegram.history_contract import (
    InboxItem as InboxItem,
)
from app.personal_telegram.history_contract import (
    InboxPage as InboxPage,
)
from app.personal_telegram.history_contract import (
    InboxQuery as InboxQuery,
)
from app.personal_telegram.history_contract import (
    InboxSource as InboxSource,
)
from app.personal_telegram.history_contract import (
    McpHistoryPage as McpHistoryPage,
)
from app.personal_telegram.history_contract import (
    MessageKind as MessageKind,
)
from app.personal_telegram.history_contract import (
    OwnerAccount as OwnerAccount,
)
from app.personal_telegram.history_contract import (
    ResolvedHistory as ResolvedHistory,
)
from app.personal_telegram.history_contract import (
    parse_group_message_link as parse_group_message_link,
)
from app.personal_telegram.history_cursor import (
    HistoryPosition as HistoryPosition,
)
from app.personal_telegram.history_cursor import (
    HistoryStream as HistoryStream,
)
from app.personal_telegram.history_cursor import (
    InboxScan as InboxScan,
)
from app.personal_telegram.history_cursor import (
    MessageOrder as MessageOrder,
)
from app.personal_telegram.history_cursor import (
    _continuation as _continuation,
)
from app.personal_telegram.history_projection import (
    _author as _author,
)
from app.personal_telegram.history_projection import (
    _kind as _kind,
)
from app.personal_telegram.history_projection import (
    _matches_metadata as _matches_metadata,
)
from app.personal_telegram.history_projection import (
    _project as _project,
)
from app.personal_telegram.history_projection import (
    _sender_id as _sender_id,
)
from app.personal_telegram.history_projection import (
    _telegram_date as _telegram_date,
)
from app.personal_telegram.history_projection import (
    message_protection_reason as message_protection_reason,
)
from app.personal_telegram.history_targets import (
    _history_rows as _history_rows,
)
from app.personal_telegram.history_targets import (
    _is_access_error as _is_access_error,
)
from app.personal_telegram.history_targets import (
    _is_control_group as _is_control_group,
)
from app.personal_telegram.history_targets import (
    _resolve as _resolve,
)
from app.personal_telegram.history_targets import (
    _resolve_owner_history as _resolve_owner_history,
)
from app.personal_telegram.history_targets import (
    _resolve_subscription as _resolve_subscription,
)
from app.personal_telegram.history_targets import (
    exact_message as exact_message,
)
from app.personal_telegram.history_targets import history_telegram
from app.personal_telegram.history_targets import (
    matches_message as matches_message,
)
from app.personal_telegram.history_targets import (
    message_reference as message_reference,
)
from app.personal_telegram.history_targets import (
    resolve_group_target as resolve_group_target,
)
from app.personal_telegram.history_targets import (
    resolve_history_target as resolve_history_target,
)
from app.personal_telegram.history_targets import (
    target_from_message_ref as target_from_message_ref,
)
from app.personal_telegram.history_targets import (
    target_from_peer_ref as target_from_peer_ref,
)
from app.personal_telegram.ru_formatting import TextEntity, observed
from app.personal_telegram.rx_operations import RxTokens


async def _stream(
    client: Any, dialog: ResolvedHistory, position: HistoryPosition, *,
    query: HistoryQuery, reverse: bool, limit: int,
    first_rows: tuple[list[Any], bool] | None = None,
) -> HistoryStream:
    utils = history_telegram()[0]

    if position.exhausted:
        return HistoryStream(dialog, position, [], True)
    if first_rows is None:
        first_rows = await _history_rows(
            client, dialog.peer, offset=position.boundary, reverse=reverse, limit=limit,
        )
    rows, ends = first_rows
    previous = position.boundary
    bounded = []
    for row in rows:
        if not 0 < row.id <= _MAX_ID or (row.id <= previous if reverse else row.id >= previous):
            raise CommandRuntimeError("history_provider_order_invalid")
        previous = row.id
        if row.id > position.snapshot:
            ends = True
            break
        if getattr(row, "peer_id", None) is not None:
            if utils.get_peer_id(row.peer_id) != dialog.target.peer_id:
                raise CommandRuntimeError("history_peer_mismatch")
        date = getattr(row, "date", None)
        if date is not None:
            if not isinstance(date, datetime) or date.utcoffset() is None:
                raise CommandRuntimeError("history_provider_response_invalid")
            if (
                (not reverse and query.from_at is not None and date < query.from_at)
                or (reverse and query.until is not None and date >= query.until)
            ):
                ends = True
                break
        bounded.append(row)
    if not bounded:
        position.exhausted = True
    return HistoryStream(dialog, position, bounded, ends)


def _strictly_before(row: Any, cutoff: datetime) -> bool:
    date = getattr(row, "date", None)
    return isinstance(date, datetime) and date.utcoffset() is not None and date < cutoff


async def _read_history(
    client: Any, requested: HistoryQuery, tokens: RxTokens, *,
    owner_id: int, by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    inbox: InboxScan | None = None,
    subscription: bool = False, channel_grant: ChannelGrant | None = None,
    owner_account: OwnerAccount = "ru",
) -> HistoryPage:
    RPCError = history_telegram()[2]

    if subscription:
        purpose = "ru-channel-history-v1"
    else:
        purpose = "ru-history-page-v1" if inbox is None else "ru-inbox-page-v1"
    now, scanned, emitted, calls = int(datetime.now(UTC).timestamp()), 0, 0, 0
    query = requested
    positions: list[HistoryPosition] = []
    if query.is_exact():
        requested_thread = None
        if query.message_link is not None:
            selector, message_id, requested_thread = parse_group_message_link(query.message_link)
            if message_id > _MAX_ID:
                raise CommandRuntimeError("history_message_not_found")
            target = await resolve_group_target(client, selector)
        else:
            assert query.message_ref is not None
            target, message_id = target_from_message_ref(query.message_ref, tokens)
        dialog = await resolve_history_target(
            client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
            owner_view=query.owner_view,
        )
        dialog = replace(dialog, owner_account=owner_account)
        row = await exact_message(client, dialog, message_id)
        exact = _project(dialog, row, tokens, requested_thread=requested_thread)
        assert exact is not None
        # Hidden link targets must not leak via restricted text, feeds or channel grants.
        if (query.message_ref and exact.direction == "outgoing" and exact.text
                and exact.text == row.message and dialog.channel_grant is None):
            spans = observed(row)
            if len(spans) <= 100 and all(
                len(e.get("url", "")) <= 2048 and len(e.get("language", "")) <= 64
                for e in spans
            ):
                exact.entities = [TextEntity.model_validate(e) for e in spans]
        return HistoryPage(
            state="ok", items=[exact], coverage="complete", next_cursor=None,
            scanned=1, history_rpc_count=dialog.rpc_count + 1, applied={},
        )
    previous, visibility = 0, "full"
    if query.cursor:
        query, targets, positions, scanned, emitted, now, previous, visibility = _continuation(
            tokens, query, now, purpose, inbox,
        )
    else:
        refs = query.peer_refs or ([query.peer_ref] if query.peer_ref else [])
        targets = [target_from_peer_ref(ref, tokens) for ref in refs]
        if len({target.peer_id for target in targets}) != len(targets):
            raise CommandRuntimeError("history_duplicate_dialog")
    sources = inbox.sources if inbox is not None else None
    boundary_dialog = None
    if inbox is not None and not requested.cursor:
        sources = inbox.sources = [
            InboxSource(chat=target.entry, peer_ref=ref, coverage="partial")
            for target, ref in zip(targets, refs, strict=True)
        ]
        if inbox.after_ref is not None:
            origin, message_id = target_from_message_ref(inbox.after_ref, tokens)
            selected_target = next((t for t in targets if t.peer_id == origin.peer_id), None)
            if selected_target is None:
                raise CommandRuntimeError("inbox_boundary_outside_selection")
            boundary_dialog = await resolve_history_target(
                client, selected_target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
                owner_view=query.owner_view,
            )
            boundary_dialog = replace(boundary_dialog, owner_account=owner_account)
            anchor = _project(
                boundary_dialog, await exact_message(client, boundary_dialog, message_id), tokens,
            )
            assert anchor is not None
            calls += boundary_dialog.rpc_count + 1
            if (
                anchor.direction != "incoming" or query.until is None
                or anchor.sent_at >= query.until
            ):
                raise CommandRuntimeError("inbox_boundary_invalid")
            inbox.after = (anchor.sent_at, selected_target.peer_id, message_id)
            query = query.model_copy(update={"from_at": anchor.sent_at})
    if sources is not None:
        for source in sources:
            if source.chat.kind == "group":
                source.chat = source.chat.model_copy(update={"label": None})
    author_id = None
    if query.author_ref is not None:
        try:
            selected_author = tokens.decode(query.author_ref)
            if (
                selected_author["purpose"] != "ru-history-author-v1"
                or len(targets) != 1 or selected_author["peer"] != targets[0].peer_id
                or type(selected_author["sender"]) is not int
            ):
                raise ValueError("Author does not identify a sender in this dialog")
            author_id = selected_author["sender"]
        except (CommandRuntimeError, KeyError, TypeError, ValueError):
            raise CommandRuntimeError("history_author_ref_invalid_or_expired") from None
    if subscription and len(targets) != 1:
        raise CommandRuntimeError("channel_selection_required")
    reverse = query.order == "oldest_first"
    streams = []
    channel_text_reason = "content_not_granted"
    # Individual reads are deliberately bounded. Merge only as long as the next
    # candidate of every active stream is known.
    budget = min(_SCAN_PAGE, _SCAN_LIMIT - scanned)
    for index, target in enumerate(targets):
        if index < len(positions) and positions[index].exhausted:
            continue
        try:
            if subscription:
                dialog = await _resolve_subscription(
                    client, target, owner_id, by_id, bot_id, channel_grant,
                )
                calls += dialog.rpc_count
                channel_text_reason = dialog.channel_text_reason
            elif boundary_dialog is not None and target.peer_id == boundary_dialog.target.peer_id:
                dialog = boundary_dialog
            else:
                if not query.owner_view and _is_control_group(target, group_peer_id, by_id):
                    calls += 1
                dialog = await resolve_history_target(
                    client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
                    owner_view=query.owner_view,
                )
                if query.owner_view:
                    calls += dialog.rpc_count
            if owner_account != "ru":
                dialog = replace(dialog, owner_account=owner_account)
            if sources is not None:
                sources[index].chat = dialog.target.entry
            if query.text is not None and (
                not (dialog.share_text or dialog.owner_view) or dialog.restricted
            ):
                raise CommandRuntimeError("history_search_requires_control_dialog")
            first_rows = None
            if index == len(positions):
                calls += 1
                # Subscription queries reuse the first history response as the snapshot anchor.
                initial = await _history_rows(
                    client, dialog.peer, offset=0,
                    limit=budget if subscription and not reverse else 1,
                    date=_telegram_date(query.until),
                )
                top, _ = initial
                if subscription and not reverse:
                    first_rows = initial
                snapshot = top[0].id if top else 0
                if not 0 <= snapshot <= _MAX_ID:
                    raise CommandRuntimeError("history_provider_response_invalid")
                boundary = 0 if reverse else snapshot + 1
                lower_date = _telegram_date(query.from_at)
                if reverse and snapshot and lower_date is not None:
                    calls += 1
                    prior, _ = await _history_rows(
                        client, dialog.peer, offset=0, limit=1, date=lower_date,
                    )
                    # Some providers return a row ON the requested second.
                    # Its ID is not a safe exclusive anchor: other messages can
                    # share that second. Seek one second earlier in that case.
                    if prior and not _strictly_before(prior[0], lower_date):
                        earlier = _telegram_date(lower_date - timedelta(seconds=1))
                        prior = []
                        if earlier is not None:
                            calls += 1
                            prior, _ = await _history_rows(
                                client, dialog.peer, offset=0, limit=1, date=earlier,
                            )
                            if prior and not _strictly_before(prior[0], lower_date):
                                raise CommandRuntimeError("history_provider_order_invalid")
                    boundary = prior[0].id if prior else 0
                exhausted = not snapshot or (reverse and boundary >= snapshot)
                positions.append(HistoryPosition(snapshot, boundary, exhausted))
            position = positions[index]
            if not position.exhausted and budget > 0:
                if first_rows is None:
                    calls += 1
                streams.append(await _stream(
                    client, dialog, position, query=query, reverse=reverse, limit=budget,
                    first_rows=first_rows,
                ))
        except (RPCError, CommandRuntimeError) as error:
            if sources is None:
                raise
            if isinstance(error, CommandRuntimeError) and str(error) in _SOURCE_ERRORS:
                reason = str(error)
            elif isinstance(error, RPCError) and _is_access_error(error):
                reason = "history_dialog_unavailable"
            else:
                raise
            sources[index].coverage = "no_access"
            sources[index].reason = reason
            if sources[index].chat.kind == "group":
                sources[index].chat = target.entry.model_copy(update={"label": None})
            if index == len(positions):
                positions.append(HistoryPosition(0, 0, True))
            else:
                positions[index].exhausted = True

    items: list[HistoryItem] = []
    source_refs = {
        target.peer_id: source.peer_ref
        for target, source in zip(targets, sources, strict=True)
    } if sources is not None else {}
    cap = min(query.page_size, query.count - emitted)
    while scanned < _SCAN_LIMIT and budget > 0 and len(items) < cap:
        active = [stream for stream in streams if not stream.position.exhausted]
        if not active or any(stream.head() is None for stream in active):
            break

        def key(stream: HistoryStream) -> MessageOrder:
            row = stream.head()
            assert row is not None
            return row.date, stream.dialog.target.peer_id, row.id

        # An empty row has no timestamp. Consume it before comparing streams
        # so that it cannot hide a candidate that sorts before another chat.
        missing = next(
            (stream for stream in active if getattr(stream.head(), "date", None) is None), None,
        )
        selected = missing if missing is not None else (min if reverse else max)(active, key=key)
        row = selected.head()
        assert row is not None
        selected.advance(row.id)
        budget -= 1
        scanned += 1
        if subscription and not getattr(row, "post", False):
            continue
        item = _project(selected.dialog, row, tokens)
        if (
            item is not None and (not subscription or item.kind != "service")
            and _matches_metadata(item, query)
            and (author_id is None or _sender_id(selected.dialog, row, item.author) == author_id)
            and (
                inbox is None or inbox.after is None
                or (item.sent_at, selected.dialog.target.peer_id, item.message_id) > inbox.after
            )
        ):
            if query.text is not None:
                if item._limited:
                    visibility = "limited"
                if normalize(query.text) not in normalize(item.text or item.caption or ""):
                    continue
            items.append(item)
            if inbox is not None:
                inbox.item_refs.append(source_refs[selected.dialog.target.peer_id])

    emitted += len(items)
    remaining = any(not position.exhausted for position in positions)
    pending = emitted < query.count and remaining
    coverage: _COVERAGE = "count_limit" if remaining else "complete"
    cursor = None
    if inbox is not None and sources is not None:
        inbox.matched = emitted
        for source, position in zip(sources, positions, strict=True):
            if source.coverage != "no_access":
                source.coverage = "complete" if position.exhausted else "partial"
    if pending:
        coverage = "scan_limit" if scanned >= _SCAN_LIMIT else "more"
        if coverage == "more" or query.continue_scan:
            data: dict[str, Any] = {
                "purpose": purpose,
                "at": now,
                "targets": [target.dump() for target in targets],
                "positions": [
                    [position.snapshot, position.boundary, position.exhausted]
                    for position in positions
                ],
                "scanned": scanned, "emitted": emitted, "size": query.page_size,
                "filter": query.filters(),
            }
            if inbox is not None:
                data["inbox"] = inbox.dump()
            if query.text is not None:
                data["visibility"] = visibility
            if query.continue_scan:
                resume = coverage == "scan_limit"
                data.update(purpose=purpose.removesuffix("v1") + "v2",
                            step="resume" if resume else "page",
                            previous=previous + (scanned if resume else 0),
                            scanned=0 if resume else scanned)
            cursor = tokens.encode(data)
            if len(cursor) > 18000:
                raise CommandRuntimeError("history_cursor_capacity")
    state: Literal["ok", "empty", "partial"] = (
        "partial" if pending and len(items) < cap else "ok" if items else "empty"
    )
    page = HistoryPage(
        state=state, items=items, coverage=coverage, scanned=scanned,
        next_cursor=cursor if coverage == "more" else None,
        resume_cursor=cursor if coverage == "scan_limit" else None,
        scanned_total=previous + scanned if query.continue_scan else None,
        history_rpc_count=calls, applied={
            **query.filters(), **({"text_coverage": visibility} if query.text else {}),
        },
    )
    page._channel_text_reason = channel_text_reason
    return page


async def read_dialog_history(
    client: Any, query: HistoryQuery, tokens: RxTokens, *, owner_id: int,
    by_id: int | None, bot_id: int | None, group_peer_id: int | None = None,
    subscription: bool = False,
    channel_grant: ChannelGrant | None = None,
    owner_account: OwnerAccount = "ru",
) -> HistoryPage:
    RPCError = history_telegram()[2]

    try:
        return await _read_history(
            client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id, subscription=subscription, channel_grant=channel_grant,
            owner_account=owner_account,
        )
    except RPCError as error:
        if _is_access_error(error):
            raise CommandRuntimeError("history_dialog_unavailable") from None
        raise


read_ru_history = read_dialog_history


async def read_ru_inbox(
    client: Any, requested: InboxQuery, tokens: RxTokens, *, owner_id: int,
    by_id: int | None, bot_id: int | None, group_peer_id: int | None = None,
    owner_account: OwnerAccount = "ru", owner_view: bool = False,
) -> InboxPage:
    RPCError = history_telegram()[2]

    snapshot_at = datetime.now(UTC)
    try:
        query = requested.history_query(snapshot_at)
        if owner_view and not query.cursor:
            query = query.model_copy(update={"owner_view": True})
    except ValueError:
        raise CommandRuntimeError("inbox_period_invalid") from None
    inbox = InboxScan(snapshot_at, requested.timezone, requested.after_message_ref)
    try:
        history = await _read_history(
            client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id, inbox=inbox, owner_account=owner_account,
        )
    except RPCError as error:
        if _is_access_error(error):
            raise CommandRuntimeError("inbox_boundary_unavailable") from None
        raise
    assert inbox.sources is not None
    coverage: _INBOX_COVERAGE = history.coverage
    inaccessible = sum(source.coverage == "no_access" for source in inbox.sources)
    if inaccessible and coverage == "complete":
        coverage = "access_limited"
    state: Literal["ok", "empty", "partial", "no_access"]
    if inaccessible == len(inbox.sources):
        state = "no_access"
    elif coverage != "complete":
        state = "partial"
    else:
        state = "ok" if inbox.matched else "empty"
    return InboxPage(
        state=state,
        items=[
            InboxItem.model_validate({**item.model_dump(), "peer_ref": ref})
            for item, ref in zip(history.items, inbox.item_refs, strict=True)
        ],
        sources=inbox.sources,
        next_cursor=history.next_cursor, coverage=coverage,
        resume_cursor=history.resume_cursor, scanned_total=history.scanned_total,
        from_at=history.applied["from_at"], until=history.applied["until"],
        timezone=inbox.timezone, snapshot_at=inbox.snapshot_at, after_message_ref=inbox.after_ref,
        matched=inbox.matched, scanned=history.scanned,
        history_rpc_count=history.history_rpc_count,
    )
