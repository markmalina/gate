"""Sequence state in the existing draft journal; callers own the ingress fence.

No scheduler, inferred text identity or fresh-snapshot rebinding lives here.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dialog_snapshots import (
    CONTEXT_CHANGED_REPLY_TEXT,
    REVISION_KEY,
    SNAPSHOT_KEY,
)
from app.application.reply_sends import ReplySendError
from app.application.reply_sequences import next_sequence_time
from app.application.telegram_formatting import FORMAT_KEY
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.sequence_notice import (
    C6,
    C6_SLOT,
    add_notice_status,
    generation,
    record_stop,
)
from app.models.domain import AuditLog, Message, ReplyDraft, SendAttempt

KEY = "reply_sequence"
DIALOG_STOP_REASONS = frozenset({
    "context_changed", "recipient_replied", "owner_sent", "dialog_edited", "dialog_deleted",
    "other_work_send",
})


def sequence_peer(account_id: UUID, chat_id: str) -> tuple[UUID, str]:
    """Normalize numeric Telegram IDs only for exclusion, never for delivery."""
    value = chat_id.strip()
    digits = value.removeprefix("-")
    if len(digits) <= 255 and digits.isascii() and digits.isdecimal():
        value = str(int(value))
    return account_id, value


@dataclass(frozen=True, slots=True)
class ScheduledBinding:
    """Reject a stale discovery projection before reserving a different job."""

    task_id: UUID
    conversation_id: UUID
    sequence_id: str
    position: int

    def require_match(self, draft: ReplyDraft, principal: Principal) -> None:
        meta = (draft.prompt_context or {}).get(KEY)
        if (
            draft.reply_task_id != self.task_id or draft.conversation_id != self.conversation_id
            or not isinstance(meta, dict) or meta.get("id") != self.sequence_id
            or meta.get("position") != self.position
            or meta.get("dispatch_mode", "scheduled") != "scheduled"
            or meta.get("workspace_id") != principal.access_scope.workspace_id
            or meta.get("principal_subject") != principal.subject
        ):
            raise ReplySendError(code="context_changed", message="Scheduled binding changed")


async def stop_sequences(
    session: AsyncSession, *, account_id: UUID | None = None, chat_id: str | None = None,
    except_sequence: str | None = None, reason: str = "context_changed",
    event_ref: str | None = None, incoming_message_id: int | None = None,
    deleted_message_ids: set[str] | None = None,
    revision_reason: str | None = None, revision_only: bool = False,
) -> None:
    """Stop every matching series, without a discovery/page limit or attempt mutation."""
    predicates = [
        ReplyDraft.prompt_context[KEY]["state"].as_string() == "scheduled",
        ~select(SendAttempt.id).where(
            SendAttempt.reply_draft_id == ReplyDraft.id,
            SendAttempt.status == "sent", SendAttempt.finished_at.is_not(None),
            SendAttempt.provider_message_id.is_not(None),
        ).exists(),
    ]
    if account_id is not None:
        predicates.append(ReplyDraft.account_id == account_id)
    if chat_id is not None:
        predicates.append(
            ReplyDraft.prompt_context[KEY]["expected_recipient_chat_id"].as_string() == chat_id
        )
    drafts = (await session.scalars(
        select(ReplyDraft).where(*predicates).order_by(ReplyDraft.id).with_for_update()
    )).all()
    stopped: set[str] = set()
    for draft in drafts:
        context = dict(draft.prompt_context or {})
        metadata = context.get(KEY)
        if not isinstance(metadata, dict) or except_sequence in (
            metadata.get("id"), metadata.get("root_sequence_id", metadata.get("id")),
        ):
            continue
        revision_bound = REVISION_KEY in context
        if revision_only and not revision_bound:
            continue
        previous_id = context.get(SNAPSHOT_KEY)
        if not revision_bound and deleted_message_ids is not None and (
            not isinstance(previous_id, str) or previous_id not in deleted_message_ids
        ):
            continue
        if (
            not revision_bound and incoming_message_id is not None
            and isinstance(previous_id, str)
            and previous_id.isascii()
            and previous_id.isdecimal()
            and len(previous_id) <= 19
            and int(previous_id) >= incoming_message_id
        ):
            continue
        # The terminal stop latch is independent of an item's delivery outcome.
        # A SENDING/UNKNOWN attempt may still complete; do not cancel that attempt.
        if metadata.get("state") != "scheduled" or metadata.get("stop_reason"):
            continue
        metadata = dict(metadata)
        stop_reason = revision_reason if revision_bound and revision_reason else reason
        metadata.update(
            state="cancelled" if revision_bound else "stopped",
            error_code="context_changed", stop_reason=stop_reason,
            stopped_at=datetime.now(UTC).isoformat(), stop_event_ref=event_ref,
            auto_resume=False,
        )
        context[KEY] = metadata
        draft.prompt_context = context
        identifier = str(metadata.get("id"))
        if identifier not in stopped:
            session.add(AuditLog(
                actor="gate", action="reply_sequence_stopped",
                account_id=draft.account_id, project_id=draft.project_id,
                metadata_={"sequence_id": identifier, "reason": stop_reason,
                           "event_ref": event_ref, "auto_resume": False},
            ))
            await record_stop(session, draft, revision_reason or stop_reason)
            stopped.add(identifier)
    await session.flush()


async def confirmed_echo_sequence(
    session: AsyncSession, *, account_id: UUID, connection_id: str, chat_id: str,
    payload: dict[str, Any], receipt_id: UUID, owner_id: int | None,
) -> str | None:
    """Only an authenticated original outbound envelope + confirmed exact receipt."""
    event = payload.get("business_message", payload.get("message"))
    if not isinstance(event, dict):
        return None
    sender = event.get("from")
    if not isinstance(sender, dict) or owner_id is None or sender.get("id") != owner_id:
        return None
    message_id = event.get("message_id")
    if type(message_id) is not int or message_id <= 0:
        return None
    rows = (await session.execute(
        select(SendAttempt, ReplyDraft)
        .join(ReplyDraft, SendAttempt.reply_draft_id == ReplyDraft.id)
        .where(
            SendAttempt.account_id == account_id,
            SendAttempt.business_connection_id == connection_id,
            SendAttempt.target_chat_id == chat_id,
            SendAttempt.provider_message_id == str(message_id),
            SendAttempt.status == "sent", SendAttempt.finished_at.is_not(None),
            ReplyDraft.account_id == account_id,
            ReplyDraft.project_id == SendAttempt.project_id,
            ReplyDraft.conversation_id == SendAttempt.conversation_id,
            ReplyDraft.reply_task_id == SendAttempt.reply_task_id,
            ReplyDraft.prompt_context[KEY]["expected_recipient_chat_id"].as_string() == chat_id,
            ReplyDraft.prompt_context[KEY]["principal_subject"].as_string()
            == SendAttempt.principal_subject,
            ReplyDraft.prompt_context.has_key(KEY),  # noqa: E711
        )
    )).all()
    if len(rows) != 1:
        return None
    attempt, draft = rows[0]
    metadata = (draft.prompt_context or {}).get(KEY)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("id"), str):
        return None
    session.add(AuditLog(
        actor="gate", action="reply_sequence_own_echo",
        account_id=account_id, project_id=draft.project_id,
        metadata_={"sequence_id": metadata["id"], "draft_id": str(draft.id),
                   "attempt_id": str(attempt.id), "receipt_id": str(receipt_id),
                   "update_id": payload.get("update_id"), "message_id": message_id,
                   "connection_id": connection_id, "chat_id": chat_id},
    ))
    await session.flush()
    return str(metadata.get("root_sequence_id", metadata["id"]))


async def continuation_deadline(
    session: AsyncSession, draft: ReplyDraft, *, parent: str, child: str, root: str,
    binding: dict[str, Any], new_child: bool = False,
) -> datetime | None:
    """Follow exact stopped tails to the root, retaining the last proven send."""
    invalid = ReplySendError(code="context_changed", message="Invalid continuation journal")
    rows = (await session.execute(
        select(ReplyDraft, SendAttempt)
        .outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id)
        .where(
            ReplyDraft.account_id == draft.account_id,
            ReplyDraft.project_id == draft.project_id,
            ReplyDraft.conversation_id == draft.conversation_id,
            ReplyDraft.reply_task_id == draft.reply_task_id,
            ReplyDraft.prompt_context[KEY]["id"].as_string().is_not(None),
        )
    )).all()
    history: dict[str, list[tuple[ReplyDraft, SendAttempt | None]]] = {}
    children: dict[str, set[str]] = {}
    for item, prior_attempt in rows:
        meta = item.prompt_context[KEY]
        history.setdefault(meta["id"], []).append((item, prior_attempt))
        if meta.get("continues_sequence_id"):
            children.setdefault(meta["continues_sequence_id"], set()).add(meta["id"])
    visited = {child}
    last: datetime | None = None
    sent: dict[str, str] = {}
    while True:
        if parent in visited or parent not in history:
            raise invalid
        visited.add(parent)
        expected = set() if new_child else {child}
        if children.get(parent, set()) != expected:
            raise invalid
        new_child = False
        group = history[parent]
        previous = group[0][0].prompt_context[KEY].get("continues_sequence_id")
        positions: set[int] = set()
        delivered: set[int] = set()
        for item, attempt in group:
            data = item.prompt_context[KEY]
            pos = data.get("position")
            if (
                type(pos) is not int or data.get("size") != len(group)
                or data.get("interval_seconds") != 60
                or data.get("root_sequence_id", parent) != root
                or data.get("continues_sequence_id") != previous
                or any(data.get(k) != binding.get(k) for k in (
                    "workspace_id", "principal_subject", "expected_account",
                    "expected_recipient_chat_id",
                ))
            ):
                raise invalid
            positions.add(pos)
            if attempt is not None and (
                attempt.account_id != draft.account_id or attempt.project_id != draft.project_id
                or attempt.conversation_id != draft.conversation_id
                or attempt.reply_task_id != draft.reply_task_id
                or attempt.target_chat_id != binding["expected_recipient_chat_id"]
                or attempt.principal_subject != binding["principal_subject"]
            ):
                raise invalid
            if attempt is not None and attempt.status == "sent":
                if (not attempt.provider_message_id or not attempt.finished_at
                        or not attempt.business_connection_id or data.get("continued_by")):
                    raise invalid
                delivered.add(pos)
                sent[str(attempt.id)] = str(item.id)
                last = max(last or attempt.finished_at, attempt.finished_at)
            elif (
                data.get("continued_by") != child
                or data.get("stop_reason") not in DIALOG_STOP_REASONS
                or (attempt is not None and not (
                    attempt.status == "failed" and attempt.error_code == "context_changed"
                ))
            ):
                raise invalid
        if (positions != set(range(len(group))) or delivered != set(range(len(delivered)))
                or len(delivered) == len(group)):
            raise invalid
        if not previous:
            if parent != root:
                raise invalid
            break
        child, parent = parent, previous
    if not last:
        return None
    proofs = (await session.scalars(select(AuditLog.metadata_).where(
        AuditLog.action == "reply_send_reserved_from_mcp",
        AuditLog.account_id == draft.account_id, AuditLog.project_id == draft.project_id,
        AuditLog.metadata_["attempt_id"].as_string().in_(list(sent)),
    ))).all()
    if len(proofs) != len(sent) or {p["attempt_id"]: p.get("draft_id") for p in proofs} != sent:
        raise invalid
    return last + timedelta(seconds=60)


async def require_continuation_due(
    session: AsyncSession, draft: ReplyDraft, *, previous_finished_at: datetime | None = None,
) -> None:
    meta = draft.prompt_context[KEY]
    parent = meta.get("continues_sequence_id")
    deadline = None
    if parent:
        deadline = await continuation_deadline(
            session, draft, parent=parent, child=meta["id"], root=meta.get("root_sequence_id"),
            binding=meta,
        )
    now = datetime.now(UTC)
    if "scheduled_at" not in meta and meta.get("dispatch_mode") == "work":
        # Older manual journals stored no appointment. Their receipt and
        # continuation bounds still apply, and discovery never dispatches them.
        scheduled = now
    else:
        try:
            scheduled = datetime.fromisoformat(meta["scheduled_at"])
            if scheduled.tzinfo is None:
                raise ValueError
        except (KeyError, ValueError, TypeError) as exc:
            raise ReplySendError(
                code="context_changed", message="Missing or invalid sequence appointment",
            ) from exc
    if now < next_sequence_time(
        scheduled, previous_finished_at=previous_finished_at, continuation_at=deadline,
    ):
        raise ReplySendError(code="sequence_not_due", message="Wait for the sequence deadline")


def require_c6_window(sequence: object) -> None:
    """Only the first position is authorized in the original C6 approval."""
    if not isinstance(sequence, dict) or sequence.get("notice_generation") != C6:
        return
    until = sequence.get("notice_until")
    if (
        sequence.get("position") != 0 or sequence.get("dispatch_mode") != "work"
        or sequence.get("size") != 2 or type(until) is not int
        or datetime.now(UTC).timestamp() >= until or generation() is not None
    ):
        raise ReplySendError(code="context_changed", message="Inactive C6 approval")


async def sequence_progress(
    session: AsyncSession, *, draft: ReplyDraft, current_attempt_id: UUID | None = None,
) -> tuple[set[UUID], set[str], datetime | None]:
    """Ignore only journal-proven own messages when checking the approved ID.

    Unconfirmed early echoes stop the series permanently. Later success can
    explain them, but cannot remove the stop latch or retry UNKNOWN.
    """
    metadata = (draft.prompt_context or {}).get(KEY)
    if not isinstance(metadata, dict) or metadata.get("state") != "scheduled":
        raise ReplySendError(code="context_changed", message="Sequence is stopped")
    sequence_id = metadata.get("id")
    position = metadata.get("position")
    if type(position) is not int or not 0 <= position < 50:
        raise ReplySendError(code="context_changed", message="Invalid sequence position")
    require_c6_window(metadata)
    if metadata.get("notice_generation") == C6:
        slot = await session.get(AuditLog, C6_SLOT)
        if (
            slot is None or slot.action != C6 or slot.account_id != draft.account_id
            or slot.project_id != draft.project_id or slot.metadata_.get("sequence") != sequence_id
            or slot.metadata_.get("drafts", [])[:1] != [str(draft.id)]
            or slot.metadata_.get("revision") != draft.prompt_context.get(REVISION_KEY)
            or slot.metadata_.get("first_payload") != metadata.get("payload_sha256")
            or slot.metadata_.get("until") != metadata.get("notice_until")
        ):
            raise ReplySendError(code="context_changed", message="Changed C6 approval")
    rows = (await session.execute(
        select(ReplyDraft, SendAttempt)
        .outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id)
        .where(
            ReplyDraft.account_id == draft.account_id,
            ReplyDraft.project_id == draft.project_id,
            ReplyDraft.conversation_id == draft.conversation_id,
            ReplyDraft.reply_task_id == draft.reply_task_id,
            ReplyDraft.prompt_context[KEY]["workspace_id"].as_string()
            == metadata.get("workspace_id"),
            ReplyDraft.prompt_context[KEY]["principal_subject"].as_string()
            == metadata.get("principal_subject"),
            ReplyDraft.prompt_context[KEY]["id"].as_string() == sequence_id,
        )
    )).all()
    by_position = {(row.prompt_context or {})[KEY].get("position"): (row, attempt)
                   for row, attempt in rows}
    size = metadata.get("size")
    minimum = 1 if metadata.get("dispatch_mode") == "work" or metadata.get(
        "continues_sequence_id"
    ) else 2
    if (type(size) is not int or not minimum <= size <= 50 or len(rows) != size
            or set(by_position) != set(range(size))):
        raise ReplySendError(code="context_changed", message="Incomplete sequence journal")
    # One bounded read of the exact series journal, rather than re-reading
    # every predecessor's proof separately at each admission of 50 items.
    attempt_ids = {str(attempt.id) for _item, attempt in rows if attempt is not None}
    proof_rows = (await session.execute(select(AuditLog.action, AuditLog.metadata_).where(
        AuditLog.action.in_(("reply_send_reserved_from_mcp", "reply_sequence_own_echo")),
        AuditLog.account_id == draft.account_id, AuditLog.project_id == draft.project_id,
        AuditLog.metadata_["attempt_id"].as_string().in_(attempt_ids),
    ))).all() if attempt_ids else []
    reservations: dict[str, list[dict[str, Any]]] = {}
    own_echoes: dict[str, list[dict[str, Any]]] = {}
    for action, proof in proof_rows:
        destination = reservations if action == "reply_send_reserved_from_mcp" else own_echoes
        if action == "reply_sequence_own_echo" and proof.get("sequence_id") != sequence_id:
            continue
        destination.setdefault(proof["attempt_id"], []).append(proof)
    provider_ids = {int(attempt.provider_message_id) for _item, attempt in rows
                    if attempt is not None and attempt.provider_message_id
                    and attempt.provider_message_id.isdigit() and attempt.status == "sent"}
    own_rows = (await session.scalars(select(Message).where(
        Message.account_id == draft.account_id, Message.project_id == draft.project_id,
        Message.chat_id == metadata.get("expected_recipient_chat_id"),
        Message.direction == "outbound", Message.telegram_message_id.in_(provider_ids),
    ))).all() if provider_ids else []
    previous_finished_at: datetime | None = None
    ignored_messages: set[UUID] = set()
    ignored_receipts: set[str] = set()
    for index in range(size):
        item, attempt = by_position[index]
        item_meta = (item.prompt_context or {})[KEY]
        if (item.reply_task_id != draft.reply_task_id
                or (item.prompt_context or {}).get("dialog_snapshot")
                != (draft.prompt_context or {}).get("dialog_snapshot")
                or (item.prompt_context or {}).get(REVISION_KEY)
                != (draft.prompt_context or {}).get(REVISION_KEY)
                or any(item_meta.get(key) != metadata.get(key) for key in (
                    "size", "interval_seconds", "workspace_id", "principal_subject",
                    "expected_account", "expected_recipient_chat_id", "dispatch_mode",
                    "continues_sequence_id", "root_sequence_id",
                )) or item_meta.get("interval_seconds") != 60):
            raise ReplySendError(code="context_changed", message="Changed sequence binding")
        if attempt is not None and (
            attempt.account_id != draft.account_id or attempt.project_id != draft.project_id
            or attempt.conversation_id != draft.conversation_id
            or attempt.target_chat_id != metadata.get("expected_recipient_chat_id")
            or attempt.principal_subject != metadata.get("principal_subject")
        ):
            raise ReplySendError(code="context_changed", message="Changed attempt binding")
        if item_meta.get("stop_reason") or item_meta.get("state") in ("stopped", "cancelled"):
            raise ReplySendError(code="context_changed", message="Sequence is stopped")
        if index < position:
            if (attempt is None or attempt.status != "sent" or attempt.finished_at is None
                    or not attempt.provider_message_id):
                raise ReplySendError(code="context_changed", message="Unconfirmed predecessor")
            previous_finished_at = max(
                previous_finished_at or attempt.finished_at, attempt.finished_at,
            )
        elif attempt is not None and attempt.id != current_attempt_id:
            raise ReplySendError(code="context_changed", message="Unexpected sequence attempt")
        if attempt is None:
            continue
        reservation = reservations.get(str(attempt.id), [])
        if (len(reservation) != 1 or reservation[0].get("draft_id") != str(item.id)
                or attempt.business_connection_id is None):
            raise ReplySendError(code="context_changed", message="Missing reservation proof")
        connection = attempt.business_connection_id
        if attempt.status != "sent":
            if attempt.id != current_attempt_id or attempt.status != "sending":
                raise ReplySendError(code="context_changed", message="Ambiguous own progress")
            continue
        echoes = own_echoes.get(str(attempt.id), [])
        update_ids = [echo["update_id"] for echo in echoes]
        ignored_receipts.update(echo["receipt_id"] for echo in echoes)
        for message in own_rows:
            if (message.business_connection_id != connection
                    or str(message.telegram_message_id) != attempt.provider_message_id):
                continue
            proven = (
                (message.source == "gate-approved-draft"
                 and (message.payload or {}).get("_gate_send_attempt_id") == str(attempt.id))
                or (message.source == "telegram" and message.telegram_update_id in update_ids)
            )
            if proven and message.text == item.draft_text:
                ignored_messages.add(message.id)
    return ignored_messages, ignored_receipts, previous_finished_at


def receipt_status(attempt: SendAttempt) -> str:
    """Match Stop and continuation checks without changing the durable send fence."""
    if attempt.status == "sent" and (not attempt.provider_message_id or not attempt.finished_at):
        return "unknown"
    return attempt.status


async def scoped_sequence_status(
    session: AsyncSession, *, scope: AccessScope, task_id: UUID, principal_subject: str | None,
) -> list[dict[str, Any]]:
    if not principal_subject or not scope.is_explicit:
        return []
    rows = (await session.execute(
        select(ReplyDraft, SendAttempt)
        .outerjoin(SendAttempt, SendAttempt.reply_draft_id == ReplyDraft.id)
        .where(
            ReplyDraft.reply_task_id == task_id,
            ReplyDraft.account_id.in_(scope.account_ids),
            ReplyDraft.project_id.in_(scope.project_ids),
            ReplyDraft.prompt_context[KEY]["workspace_id"].as_string() == scope.workspace_id,
            ReplyDraft.prompt_context[KEY]["principal_subject"].as_string() == principal_subject,
        ).order_by(ReplyDraft.created_at, ReplyDraft.id)
    )).all()
    groups: dict[str, dict[str, Any]] = {}
    for draft, attempt in rows:
        metadata = (draft.prompt_context or {})[KEY]
        identifier = metadata["id"]
        group = groups.setdefault(identifier, {
            "sequence_id": identifier, "state": "scheduled", "stop_reason": None,
            "auto_resume": False, "items": [],
            "dispatch_mode": metadata.get("dispatch_mode", "scheduled"),
            "continues_sequence_id": metadata.get("continues_sequence_id"),
            "continued_by": None,
            "stop_event_ref": None,
        })
        if metadata.get("continued_by"):
            group["continued_by"] = metadata["continued_by"]
        if metadata.get("stop_event_ref"):
            group["stop_event_ref"] = metadata["stop_event_ref"]
        if metadata.get("stop_reason") or metadata.get("state") in ("stopped", "cancelled"):
            group.update(state="stopped", stop_reason=metadata.get("stop_reason")
                         or metadata.get("error_code"))
        state = receipt_status(attempt) if attempt is not None else metadata["state"]
        if attempt is not None and state in ("unknown", "failed"):
            group.update(state="stopped", stop_reason=group["stop_reason"]
                         or attempt.error_code or "ambiguous_attempt")
        item = {
            "draft_id": str(draft.id), "position": metadata["position"],
            "ordinal": metadata["position"] + 1,
            "stop_reason": metadata.get("stop_reason"),
            "dispatch_mode": metadata.get("dispatch_mode", "scheduled"),
            "scheduled_at": metadata.get("scheduled_at"),
            "state": state,
            "attempt_id": str(attempt.id) if attempt else None,
            "provider_message_id": attempt.provider_message_id if attempt else None,
            "error_code": attempt.error_code if attempt else metadata.get("error_code"),
        }
        if metadata.get("stop_reason") in DIALOG_STOP_REASONS and (
            attempt is None
            or (attempt.status == "failed" and attempt.error_code == "context_changed")
        ):
            item["text"] = draft.draft_text
            formatting = (draft.prompt_context or {}).get(FORMAT_KEY)
            if isinstance(formatting, dict):
                item.update(text_format=formatting.get("text_format"),
                            source_text=formatting.get("source_text"),
                            payload_sha256=formatting.get("payload_sha256"))
        group["items"].append(item)
    for group in groups.values():
        group["items"].sort(key=lambda item: item["position"])
        group["sent_count"] = sum(item["state"] == "sent" for item in group["items"])
        group["remaining_count"] = len(group["items"]) - group["sent_count"]
        group["ambiguous_count"] = sum(item["state"] in ("reserved", "sending", "unknown")
                                       for item in group["items"])
        if group["sent_count"] == len(group["items"]):
            group["state"] = "sent"
        elif group["state"] == "stopped" and group["stop_reason"] in DIALOG_STOP_REASONS:
            group["stop_message"] = CONTEXT_CHANGED_REPLY_TEXT
        states = [item["state"] for item in group["items"]]
        group.update(
            pending_count=states.count("scheduled"),
            in_flight_count=states.count("sending") + states.count("reserved"),
            unknown_count=states.count("unknown"), failed_count=states.count("failed"),
            stopped_count=states.count("stopped") + states.count("cancelled"),
        )
    for identifier, group in groups.items():
        seen = {identifier}
        current = group
        while current["continued_by"]:
            child = current["continued_by"]
            if child in seen or child not in groups or (
                groups[child]["continues_sequence_id"] != current["sequence_id"]
            ):
                group["current_sequence_id"] = None
                break
            seen.add(child)
            current = groups[child]
        else:
            group["current_sequence_id"] = current["sequence_id"]
    # Validate the chain first. A missing child leaves the current version
    # unknown, and neither direction may reveal an out-of-scope identifier.
    for group in groups.values():
        for link in ("continued_by", "continues_sequence_id"):
            if group[link] not in groups:
                group[link] = None
    await add_notice_status(
        session, groups, scope.account_ids, scope.project_ids, scope.workspace_id,
    )
    return list(groups.values())
