"""Private Business text trial. No tool registration, activation or default transport."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.application.acceptance_plan import (
    FOLLOWUP,
    PAIR,
    TASK,
    AcceptancePlan,
    AdmissionDenied,
    TestAction,
    digest,
    exact_trial_scope,
    executor,
    require,
)
from app.application.acceptance_trial import synthetic_text, validate_trial
from app.application.delivery_outcome import Dispatch, Projection, Receipt, classify_delivery
from app.application.dialog_snapshots import REVISION_KEY, SNAPSHOT_KEY
from app.application.reply_sends import ReplySendError
from app.application.telegram_ack import clean_success
from app.application.telegram_formatting import FORMAT_KEY, FormattingError, stored_preview
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure.dialog_snapshots import (
    dialog_event_revision,
    lock_dialog_ingress,
    require_dialog_snapshot,
)
from app.infrastructure.reply_sends import SqlTelegramReplySender, _runtime_send_enabled
from app.models.alpha import AgentInstallationModel
from app.models.canonical import Dialog, TransportConnector, Workspace
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    AuditLog,
    Bot,
    Conversation,
    Message,
    Project,
    ReplyDocument,
    ReplyDraft,
    ReplyTask,
    SendAttempt,
    TelegramBusinessConnection,
)
from app.models.reply_media import ReplyMediaPackage
from app.services.telegram import TelegramApiError

_SCOPE = AccessScope("mark-personal", PAIR, frozenset({DEFAULT_PROJECT_ID}))


@dataclass(frozen=True, repr=False)
class _Owner:
    identity: int
    connection: str
    label: str


async def _pair(session: AsyncSession) -> dict[UUID, _Owner]:
    conn = TelegramBusinessConnection
    rows = (
        await session.execute(
            select(
                Account.id,
                Account.country_code,
                Account.telegram_user_id,
                conn.business_connection_id,
            )
            .join(conn, conn.account_id == Account.id)
            .where(
                Account.id.in_(PAIR),
                Account.owner == _SCOPE.workspace_id,
                Account.is_active.is_(True),
                Account.read_enabled.is_(True),
                Account.send_enabled.is_(True),
                conn.is_enabled.is_(True),
                conn.last_error.is_(None),
                conn.telegram_user_id == Account.telegram_user_id,
                conn.user_chat_id == Account.telegram_user_id,
                conn.rights["can_reply"].as_boolean().is_(True),
            )
            .order_by(Account.id)
        )
    ).all()
    result = {}
    for key, country, identity, connection in rows:
        label = "RU" if key == TELEGRAM_MARK_RU_ACCOUNT_ID else "BY"
        require(
            type(identity) is int
            and 0 < identity < 2**52
            and country == label
            and bool(connection)
            and connection == connection.strip(),
            "owner_pair_unavailable",
        )
        result[key] = _Owner(identity, connection, label)
    require(
        len(rows) == 2
        and result.keys() == PAIR
        and len({owner.identity for owner in result.values()}) == 2
        and len({owner.connection for owner in result.values()}) == 2,
        "owner_pair_unavailable",
    )
    # Check both sides. A Business send may also arrive on the owner's
    # other connection. Never opt a bound dialog into a synthetic run.
    binding = await session.scalar(
        select(AgentInstallationModel.id)
        .join(Dialog, Dialog.id == AgentInstallationModel.dialog_id)
        .join(TransportConnector, TransportConnector.id == Dialog.connector_id)
        .join(Workspace, Workspace.id == Dialog.workspace_id)
        .where(
            Workspace.key == _SCOPE.workspace_id,
            Dialog.provider_dialog_id.in_([str(o.identity) for o in result.values()]),
            TransportConnector.connector_kind == "telegram_business",
            AgentInstallationModel.state == "active",
        )
        .limit(1)
    )
    require(binding is None, "agent_bound")
    return result


@dataclass(frozen=True, repr=False)
class _Snapshot:
    action: TestAction
    conversation: UUID
    task: UUID
    bot: UUID
    last_inbound: datetime


def _plain(draft: ReplyDraft) -> None:
    meta = draft.prompt_context
    require(
        isinstance(meta, dict)
        and meta.keys()
        <= {
            "source",
            "bounded_context",
            "follow_up",
            "dialog_snapshot_workspace",
            SNAPSHOT_KEY,
            REVISION_KEY,
            FORMAT_KEY,
        }
        and meta.get("source") == draft.source == "chatgpt-mcp"
        and meta.get("bounded_context") is True
        and meta.get("follow_up") is False
        and meta.get("dialog_snapshot_workspace") == _SCOPE.workspace_id,
        "plain_draft_required",
    )
    try:
        preview = stored_preview(draft.draft_text, meta)
    except FormattingError:
        raise AdmissionDenied("plain_draft_required") from None
    require(preview is None or (preview.text_format == "plain" and not preview.entities))


async def _read(
    session: AsyncSession,
    draft_id: UUID,
    pair: dict[UUID, _Owner],
    *,
    lock: bool = False,
    own: set[UUID] | None = None,
) -> _Snapshot:
    # Filter by both owner's accounts and project before fetching any draft.
    # No inbound message content or raw receipt is returned.
    stmt = (
        select(ReplyDraft, Conversation, Message.telegram_message_id)
        .join(Conversation, Conversation.id == ReplyDraft.conversation_id)
        .join(ReplyTask, ReplyTask.id == ReplyDraft.reply_task_id)
        .join(Message, Message.id == ReplyDraft.trigger_message_id)
        .join(Bot, Bot.id == Conversation.bot_id)
        .join(Project, Project.id == ReplyDraft.project_id)
        .options(
            load_only(
                Conversation.id,
                Conversation.bot_id,
                Conversation.chat_id,
                Conversation.account_id,
                Conversation.project_id,
                Conversation.business_connection_id,
                Conversation.last_inbound_at,
            )
        )
        .where(
            ReplyDraft.id == draft_id,
            ReplyDraft.status == "generated",
            or_(
                *(
                    and_(
                        ReplyDraft.account_id == sender,
                        Conversation.chat_id == str(pair[next(iter(PAIR - {sender}))].identity),
                        Conversation.business_connection_id == owner.connection,
                    )
                    for sender, owner in pair.items()
                )
            ),
            ReplyDraft.account_id.in_(PAIR),
            ReplyDraft.project_id == DEFAULT_PROJECT_ID,
            Project.is_active.is_(True),
            Bot.is_active.is_(True),
            ReplyTask.account_id == ReplyDraft.account_id,
            ReplyTask.project_id == ReplyDraft.project_id,
            ReplyTask.conversation_id == Conversation.id,
            ReplyTask.trigger_message_id == Message.id,
            ReplyTask.status == "needs_reply",
            Conversation.account_id == ReplyDraft.account_id,
            Conversation.project_id == ReplyDraft.project_id,
            Conversation.status == "open",
            Conversation.requires_reply.is_(True),
            Message.bot_id == Conversation.bot_id,
            Message.account_id == ReplyDraft.account_id,
            Message.project_id == ReplyDraft.project_id,
            Message.direction == "inbound",
            Message.event_type == "business_message",
            Message.chat_id == Conversation.chat_id,
            Message.sender_id == Conversation.chat_id,
            Message.telegram_message_id > 0,
            Message.business_connection_id == Conversation.business_connection_id,
            ~select(ReplyDocument.id).where(ReplyDocument.reply_draft_id == ReplyDraft.id).exists(),
            ~select(ReplyMediaPackage.id)
            .where(ReplyMediaPackage.reply_draft_id == ReplyDraft.id)
            .exists(),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update(of=(ReplyDraft, ReplyTask, Message, Bot, Project))
    row = (await session.execute(stmt)).one_or_none()
    require(row is not None, "draft_unavailable")
    assert row is not None
    draft, dialog, message_id = row
    _plain(draft)
    source = pair[draft.account_id]
    recipient = pair[next(iter(PAIR - {draft.account_id}))].identity
    require(
        dialog.chat_id == str(recipient)
        and dialog.business_connection_id == source.connection
        and draft.prompt_context.get(SNAPSHOT_KEY) == str(message_id)
    )
    try:
        await require_dialog_snapshot(
            session,
            scope=_SCOPE,
            expected=draft.prompt_context[SNAPSHOT_KEY],
            expected_revision=draft.prompt_context.get(REVISION_KEY),
            conversation=dialog,
            own_messages=own,
        )
    except ReplySendError:
        raise AdmissionDenied("dialog_unavailable") from None
    revision = await dialog_event_revision(session, conversation=dialog, own_messages=own)
    last = dialog.last_inbound_at
    require(last is not None, "business_window_closed")
    assert last is not None
    context = digest(
        [
            "gate.acceptance/1008/context/v1",
            str(dialog.id),
            str(draft.reply_task_id),
            str(draft.trigger_message_id),
            draft.updated_at.astimezone(UTC).isoformat(),
            str(message_id),
            revision,
            source.identity,
            last.astimezone(UTC).isoformat(),
            draft.prompt_context,
        ]
    )
    action = TestAction(
        draft.id,
        draft.account_id,
        draft.project_id,
        recipient,
        source.connection,
        context,
        hashlib.sha256(draft.draft_text.encode("utf-8")).hexdigest(),
    )
    action.fingerprint()
    return _Snapshot(action, dialog.id, draft.reply_task_id, dialog.bot_id, last)


async def review_snapshots(
    session: AsyncSession, drafts: tuple[UUID, ...]
) -> tuple[tuple[TestAction, ...], int]:
    """Bound a pending review by the earliest actual Business window."""
    pair = await _pair(session)
    snapshots = [await _read(session, draft, pair) for draft in drafts]
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    require(all(item.last_inbound <= now for item in snapshots), "business_window_closed")
    end = min(item.last_inbound for item in snapshots) + timedelta(hours=24)
    return tuple(item.action for item in snapshots), int(end.timestamp())


async def snapshot_text(session: AsyncSession, draft_id: UUID) -> TestAction:
    """Private server reconstruction only. A snapshot grants no send authority."""
    return (await _read(session, draft_id, await _pair(session))).action


async def observe_text(session: AsyncSession, principal: Principal, draft_id: UUID) -> TestAction:
    scope = principal.access_scope
    require(
        principal.auth_method == "oauth2"
        and {"gate:messages:send", "gate:inbox:read"}.issubset(principal.scopes)
        and exact_trial_scope(scope)
    )
    return await snapshot_text(session, draft_id)


def _check_live(owner: _Owner, response: object) -> None:
    require(
        isinstance(response, dict)
        and clean_success(response)
        and isinstance(response.get("result"), dict),
        "probe_unavailable",
    )
    assert isinstance(response, dict)
    item = response["result"]
    user, rights = item.get("user"), item.get("rights")
    require(
        item.get("id") == owner.connection
        and item.get("is_enabled") is True
        and isinstance(user, dict)
        and user.get("is_bot") is False
        and type(user.get("id")) is int
        and type(item.get("user_chat_id")) is int
        and user["id"] == item["user_chat_id"] == owner.identity
        and isinstance(rights, dict)
        and rights.get("can_reply") is True,
        "probe_mismatch",
    )


def _receipt(response: object, step: TestAction, owner: _Owner, text: str) -> str | None:
    """Only an unambiguous literal message on this exact connection proves delivery."""
    if not isinstance(response, dict) or set(response) != {"ok", "result"}:
        return None
    item = response["result"]
    if response["ok"] is not True or not isinstance(item, dict):
        return None
    chat, author, number = item.get("chat"), item.get("from"), item.get("message_id")
    if (
        item.keys()
        <= {
            "message_id",
            "date",
            "business_connection_id",
            "chat",
            "from",
            "sender_business_bot",
            "text",
        }
        and type(number) is int
        and 0 < number < 2**31
        and type(item.get("date")) is int
        and item["date"] > 0
        and isinstance(chat, dict)
        and chat.get("type") == "private"
        and type(chat.get("id")) is int
        and chat["id"] == step.recipient
        and isinstance(author, dict)
        and author.get("is_bot") is False
        and type(author.get("id")) is int
        and author["id"] == owner.identity
        and item.get("business_connection_id") == step.connection == owner.connection
        and item.get("text") == text
    ):
        return str(number)
    return None


async def _check_time(session: AsyncSession, snapshot: _Snapshot, expires: int) -> datetime:
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    require(now.timestamp() < expires, "expired")
    require(
        timedelta(0) <= now - snapshot.last_inbound < timedelta(hours=24),
        "business_window_closed",
    )
    return now


async def _guards(sender: SqlTelegramReplySender, snapshot: _Snapshot, owner: _Owner) -> None:
    step = snapshot.action
    session = sender._session
    require(
        _runtime_send_enabled(settings=sender._settings, account_label_value=owner.label),
        "runtime_send_disabled",
    )
    require(
        await sender._attempts.by_draft(draft_id=step.draft) is None,
        "draft_already_used",
    )
    await sender._raise_if_task_send_blocked(
        conversation_id=snapshot.conversation,
        task_id=snapshot.task,
        draft_id=step.draft,
    )
    await sender._raise_if_personal_peer_blocked(
        account_id=step.sender,
        target_chat_id=str(step.recipient),
    )
    # Do not stop or interfere with an existing series, or cross an ambiguous
    # Business attempt for the same peer under a previous conversation ID.
    sequence = ReplyDraft.prompt_context["reply_sequence"]
    busy = await session.scalar(
        select(ReplyDraft.id)
        .where(
            ReplyDraft.account_id == step.sender,
            sequence["state"].as_string() == "scheduled",
            sequence["expected_recipient_chat_id"].as_string() == str(step.recipient),
        )
        .limit(1)
    )
    require(busy is None, "sequence_busy")
    prior = await session.scalar(
        select(SendAttempt.id)
        .where(
            SendAttempt.account_id == step.sender,
            SendAttempt.target_chat_id == str(step.recipient),
            SendAttempt.status.in_(("reserved", "sending", "unknown")),
        )
        .limit(1)
    )
    require(prior is None, "peer_busy")
    await sender._require_no_pause(snapshot.bot)


async def _progress(
    session: AsyncSession,
    plan: AcceptancePlan,
    step: TestAction,
    principal: Principal,
    pair: dict[UUID, _Owner],
) -> set[UUID]:
    """Exclude only our own proven prior deliveries. All new ingress remains visible."""
    own: set[UUID] = set()
    for position, prior in enumerate(plan.actions, 1):
        if prior.draft == step.draft:
            return own
        result = await session.get(AuditLog, ledger._id("result", prior.draft))
        require(
            result is not None
            and result.actor == ledger._ACTOR
            and result.action == ledger._ACTOR + ".sent",
            "outcome_unresolved",
        )
        assert result is not None
        rows = (
            await session.execute(
                select(SendAttempt.id, Message.id, SendAttempt.finished_at, func.clock_timestamp())
                .join(
                    Message,
                    Message.payload["_gate_send_attempt_id"].as_string()
                    == cast(SendAttempt.id, String),
                )
                .where(
                    SendAttempt.reply_draft_id == prior.draft,
                    SendAttempt.principal_subject == principal.subject,
                    SendAttempt.status == "sent",
                    SendAttempt.finished_at.is_not(None),
                    SendAttempt.account_id == prior.sender,
                    SendAttempt.project_id == prior.project,
                    SendAttempt.target_chat_id == str(prior.recipient),
                    SendAttempt.business_connection_id == prior.connection,
                    Message.source == "gate-approved-draft",
                    Message.direction == "outbound",
                    Message.account_id == prior.sender,
                    Message.project_id == prior.project,
                    Message.business_connection_id == prior.connection,
                    Message.sender_id == str(pair[prior.sender].identity),
                    Message.chat_id == str(prior.recipient),
                    Message.telegram_message_id > 0,
                    cast(Message.telegram_message_id, String) == SendAttempt.provider_message_id,
                    Message.text == synthetic_text(plan.task, position),
                )
                .limit(2)
            )
        ).all()
        require(len(rows) == 1, "delivery_unverified")
        attempt, message, finished, now = rows[0]
        require(result.metadata_ == {"plan": plan.fingerprint(), "attempt": str(attempt)})
        require(finished is not None and now >= finished + timedelta(seconds=60), "not_due")
        own.add(message)
    raise AdmissionDenied("step_mismatch")


async def _preflight(
    sender: SqlTelegramReplySender,
    plan: AcceptancePlan,
    step: TestAction,
    principal: Principal,
) -> tuple[dict[UUID, _Owner], _Snapshot]:
    session = sender._session
    async with session.begin():
        session.expire_all()
        decision = await ledger._locked(session, plan.task)
        require(
            decision is not None and decision.metadata_ == {"plan": plan.fingerprint()},
            "approval_unavailable",
        )
        require(await session.get(AuditLog, ledger._id("revoke", plan.task)) is None, "revoked")
        require(
            digest(await ledger._bindings(session, plan)) == plan.notice_owner_sha256,
            "owner_changed",
        )
        pair = await _pair(session)
        own = await _progress(session, plan, step, principal, pair)
        snapshot = await _read(session, step.draft, pair, own=own)
        require(snapshot.action == step, "step_mismatch")
        await _guards(sender, snapshot, pair[step.sender])
        await _check_time(session, snapshot, plan.expires)
        return pair, snapshot


async def _admit(
    sender: SqlTelegramReplySender,
    plan: AcceptancePlan,
    principal: Principal,
    proof: bytes,
    pair: dict[UUID, _Owner],
    previous: _Snapshot,
) -> ledger.Admission:
    session = sender._session
    step = previous.action
    async with session.begin():
        session.expire_all()
        await lock_dialog_ingress(session)
        await ledger._locked(session, plan.task)
        # Match owner approval's connector-before-project lock order.
        require(
            digest(await ledger._bindings(session, plan)) == plan.notice_owner_sha256,
            "owner_changed",
        )
        require(await _pair(session) == pair, "owner_pair_changed")
        require(
            await session.scalar(
                select(Conversation.id)
                .where(Conversation.id == previous.conversation)
                .with_for_update()
            )
            == previous.conversation
        )
        own = await _progress(session, plan, step, principal, pair)
        current = await _read(session, step.draft, pair, lock=True, own=own)
        require(current == previous, "step_mismatch")
        owner = pair[step.sender]
        await _guards(sender, current, owner)
        token = await ledger.reserve(session, plan, principal, proof, current.action)
        now = await _check_time(session, current, plan.expires)
        # A committed reservation already fences every other path. Crashing
        # before/during/after I/O must never turn this back into a sendable draft.
        session.add(
            SendAttempt(
                id=token.attempt,
                reply_draft_id=step.draft,
                reply_task_id=current.task,
                conversation_id=current.conversation,
                account_id=step.sender,
                project_id=step.project,
                principal_subject=principal.subject,
                account_label=owner.label,
                target_chat_id=str(step.recipient),
                business_connection_id=step.connection,
                status="unknown",
                reserved_at=now,
                started_at=now,
            )
        )
        await session.flush()
        await _check_time(session, current, plan.expires)
        return token


async def _finish(
    session: AsyncSession,
    token: ledger.Admission,
    snapshot: _Snapshot,
    owner: _Owner,
    content: str,
    message_id: str | None,
) -> str:
    step = snapshot.action
    async with session.begin():
        await lock_dialog_ingress(session)
        attempt = await session.get(
            SendAttempt,
            token.attempt,
            with_for_update=True,
            populate_existing=True,
        )
        require(
            attempt is not None
            and attempt.status == "unknown"
            and attempt.reply_draft_id == step.draft
            and attempt.reply_task_id == snapshot.task
            and attempt.conversation_id == snapshot.conversation
            and attempt.account_id == step.sender
            and attempt.project_id == step.project
            and attempt.target_chat_id == str(step.recipient)
            and attempt.business_connection_id == step.connection
            and attempt.finished_at is None
            and attempt.provider_message_id is None,
            "attempt_mismatch",
        )
        assert attempt is not None
        if message_id is not None:
            duplicate = await session.scalar(
                select(SendAttempt.id)
                .where(
                    SendAttempt.account_id == step.sender,
                    SendAttempt.target_chat_id == str(step.recipient),
                    SendAttempt.provider_message_id == message_id,
                )
                .limit(1)
            )
            if duplicate is not None:
                message_id = None
        evidence = Receipt.NONE if message_id is None else Receipt.ACCEPTED
        delivery = classify_delivery(evidence, Dispatch.POSSIBLE, Projection.UNOBSERVED)
        outcome = "sent" if delivery.accepted else "unknown"
        await ledger.settle(session, token, outcome)
        attempt.status = outcome
        attempt.finished_at = (await session.execute(select(func.clock_timestamp()))).scalar_one()
        attempt.provider_message_id = message_id
        if message_id is None:
            return outcome
        finished = attempt.finished_at
        # Commit the validated ACK before writing the dialog projection. The
        # marker also blocks the notice on process loss between transactions.
        session.add(
            ledger._event(
                ledger._id("projection", step.draft),
                "projection_pending",
                attempt=str(token.attempt),
            )
        )
    try:
        async with session.begin():
            await lock_dialog_ingress(session)
            # Do not mark unrelated open tasks replied.
            session.add(
                Message(
                    bot_id=snapshot.bot,
                    account_id=step.sender,
                    project_id=step.project,
                    direction="outbound",
                    source="gate-approved-draft",
                    event_type="telegram_business_reply",
                    chat_id=str(step.recipient),
                    sender_id=str(owner.identity),
                    recipient_id=str(step.recipient),
                    telegram_message_id=int(message_id),
                    text=content,
                    business_connection_id=step.connection,
                    payload={"_gate_send_attempt_id": str(token.attempt)},
                    sent_at=finished,
                )
            )
            session.add(
                ledger._event(
                    ledger._id("projected", step.draft), "projected", attempt=str(token.attempt)
                )
            )
    except Exception:
        # Even a lost local commit acknowledgement cannot retract the first receipt.
        projection = Projection.PENDING
    else:
        projection = Projection.COMPLETE
    result = classify_delivery(evidence, Dispatch.POSSIBLE, projection)
    if result.accepted and result.projection is Projection.PENDING:
        return "sent_projection_pending"
    return outcome


async def execute_text(
    sender: SqlTelegramReplySender,
    plan: AcceptancePlan,
    principal: Principal,
    proof: bytes,
    draft_id: UUID,
    *,
    probe: Callable[[str], Awaitable[object]],
    deliver: Callable[[str, str, str], Awaitable[object]],
    refresh: Callable[[], Awaitable[Principal]] | None = None,
) -> str:
    """One private worker step. The worker supplies trusted, single-call transport ports."""
    validate_trial(plan)
    require(plan.task in (TASK, FOLLOWUP) and bool(plan.notice_owner_sha256), "wrong_assignment")
    require(
        executor(principal, proof) == plan.worker
        and DEFAULT_PROJECT_ID in principal.access_scope.project_ids
        and len(principal.subject) <= 255,
    )
    position = next((i for i, a in enumerate(plan.actions, 1) if a.draft == draft_id), 0)
    content = synthetic_text(plan.task, position)
    step = plan.actions[position - 1]
    session = sender._session
    pair, snapshot = await _preflight(sender, plan, step, principal)
    try:
        for owner in pair.values():
            sender._require_provider_outside_transaction()
            _check_live(owner, await probe(owner.connection))
    except TelegramApiError as exc:
        if exc.retry_after:
            async with session.begin():
                sender._record_pause(snapshot.bot, exc.retry_after)
        raise AdmissionDenied("probe_unavailable") from None
    # OAuth may have expired while Telegram checked the two connections.
    if refresh is not None:
        principal = await refresh()
    token = await _admit(sender, plan, principal, proof, pair, snapshot)
    owner = pair[step.sender]
    message_id = None
    try:
        sender._require_provider_outside_transaction()
        if datetime.now(UTC).timestamp() < plan.expires:
            response = await deliver(step.connection, str(step.recipient), content)
            message_id = _receipt(response, step, owner, content)
    except TelegramApiError as exc:
        if exc.retry_after:
            async with session.begin():
                sender._record_pause(snapshot.bot, exc.retry_after)
    except Exception:
        # Never retry, log the transport exception, or infer non-delivery.
        pass
    try:
        return await _finish(session, token, snapshot, owner, content, message_id)
    except Exception:
        # A lost commit acknowledgement is not proof of failure. Leave the durable
        # fence in place and stop. Reconciliation must inspect the committed state.
        return "unknown"
