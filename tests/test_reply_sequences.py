import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.api.mcp_routes import _gate_queue_approved_reply_sequence_tool
from app.api.mcp_schemas import GATE_SEQUENCE_OUTPUT_SCHEMA
from app.application.reply_sequences import (
    MAX_SEQUENCE_DRAFTS,
    QueueApprovedReplySequenceCommand,
    QueueApprovedReplySequenceService,
    QueuedReplySequence,
    ReplySequenceError,
)
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.reply_sequences import SqlReplySequenceWriter
from app.worker import reply_sequences as worker
from app.worker.reply_sequences import (
    _due_items,
    _sequence_row_from_scalars,
    _SequenceRow,
)
from jsonschema import Draft202012Validator

ACCOUNT_ID = UUID("22222222-2222-2222-2222-222222222222")
PROJECT_ID = UUID("33333333-3333-3333-3333-333333333333")


def _principal() -> Principal:
    return Principal(
        subject="mark",
        auth_method="test",
        scopes=frozenset({"gate:messages:send"}),
        access_scope=AccessScope(
            workspace_id="mark-personal",
            account_ids=frozenset({ACCOUNT_ID}),
            project_ids=frozenset({PROJECT_ID}),
        ),
    )


class RecordingWriter:
    def __init__(self) -> None:
        self.command: QueueApprovedReplySequenceCommand | None = None

    async def queue(
        self, command: QueueApprovedReplySequenceCommand
    ) -> QueuedReplySequence:
        self.command = command
        return SimpleNamespace(sequence_id=uuid4())


@pytest.mark.anyio
async def test_sequence_requires_one_confirmation_and_fixed_minute_interval() -> None:
    writer = RecordingWriter()
    drafts = (uuid4(), uuid4())
    result = await QueueApprovedReplySequenceService(writer).execute(
        QueueApprovedReplySequenceCommand(
            principal=_principal(),
            draft_ids=drafts,
            confirmed=True,
            expected_account=" by ",
            expected_recipient_chat_id=" 227657716 ",
            interval_seconds=60,
        )
    )

    assert result.sequence_id
    assert writer.command is not None
    assert writer.command.draft_ids == drafts
    assert writer.command.expected_account == "BY"
    assert writer.command.expected_recipient_chat_id == "227657716"
    assert writer.command.interval_seconds == 60


@pytest.mark.anyio
@pytest.mark.parametrize("size", [2, 20, 21, 49, 50])
async def test_supported_sequence_sizes_preserve_input_order(size: int) -> None:
    writer = RecordingWriter()
    ids = tuple(uuid4() for _ in range(size))
    await QueueApprovedReplySequenceService(writer).execute(
        QueueApprovedReplySequenceCommand(
            principal=_principal(),
            draft_ids=ids,
            confirmed=True,
            expected_account="RU",
            expected_recipient_chat_id="recipient",
        )
    )
    assert writer.command is not None
    assert writer.command.draft_ids == ids


@pytest.mark.anyio
@pytest.mark.parametrize("size", [0, 1, 51])
async def test_invalid_sizes_fail_before_writer_or_sql(size: int) -> None:
    ids = tuple(uuid4() for _ in range(size))
    command = QueueApprovedReplySequenceCommand(
        principal=_principal(),
        draft_ids=ids,
        confirmed=True,
        expected_account="RU",
        expected_recipient_chat_id="recipient",
    )
    writer = RecordingWriter()
    with pytest.raises(ReplySequenceError, match="2 to 50"):
        await QueueApprovedReplySequenceService(writer).execute(command)
    assert writer.command is None

    class NoSqlSession:
        async def execute(self, *args: object) -> None:
            raise AssertionError("Invalid size reached SQL")

    with pytest.raises(ReplySequenceError, match="2 to 50"):
        await SqlReplySequenceWriter(NoSqlSession()).queue(command)  # type: ignore[arg-type]


def test_mcp_sequence_input_output_and_description_share_bounds() -> None:
    descriptor = _gate_queue_approved_reply_sequence_tool(Settings(_env_file=None))
    input_items = descriptor["inputSchema"]["properties"]["draft_ids"]
    output_items = GATE_SEQUENCE_OUTPUT_SCHEMA["oneOf"][0]["properties"]["items"]
    assert input_items["minItems"] == output_items["minItems"] == 1
    assert input_items["maxItems"] == output_items["maxItems"] == MAX_SEQUENCE_DRAFTS == 50
    assert "2 to 50" in descriptor["description"]

    input_validator = Draft202012Validator(descriptor["inputSchema"])
    single = {
        "draft_ids": [str(uuid4())], "confirmed": True, "expected_account": "RU",
        "expected_recipient_chat_id": "recipient", "interval_seconds": 60,
    }
    assert not input_validator.is_valid(single)
    assert not input_validator.is_valid({**single, "dispatch_mode": "work"})
    revision = "0" * 64
    assert input_validator.is_valid({
        **single, "dispatch_mode": "work", "expected_context_revision": revision,
    })
    assert input_validator.is_valid({
        **single, "continues_sequence_id": str(uuid4()), "expected_context_revision": revision,
    })

    payload = {
        "sequence_id": str(uuid4()),
        "sequence_ref": "12345678",
        "task_id": str(uuid4()),
        "account_id": str(ACCOUNT_ID),
        "project_id": str(PROJECT_ID),
        "account": {"alias": "test_ru", "label": "RU"},
        "recipient_chat_id": "recipient",
        "interval_seconds": 60,
        "queued": True,
        "sent": False,
        "items": [
            {
                "draft_id": str(uuid4()),
                "position": position,
                "scheduled_at": "2026-09-27T18:00:00+00:00",
            }
            for position in range(50)
        ],
    }
    validator = Draft202012Validator(GATE_SEQUENCE_OUTPUT_SCHEMA)
    assert validator.is_valid(payload)
    payload["items"].append(
        {
            "draft_id": str(uuid4()),
            "position": 50,
            "scheduled_at": "2026-09-27T18:50:00+00:00",
        }
    )
    assert not validator.is_valid(payload)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("confirmed", "draft_ids", "interval", "code"),
    [
        (False, (uuid4(), uuid4()), 60, "confirmation_required"),
        (True, (UUID(int=1), UUID(int=1)), 60, "invalid_sequence"),
        (True, (uuid4(), uuid4()), 59, "invalid_interval"),
    ],
)
async def test_sequence_validation_fails_closed(
    confirmed: bool,
    draft_ids: tuple[UUID, ...],
    interval: int,
    code: str,
) -> None:
    with pytest.raises(ReplySequenceError) as raised:
        await QueueApprovedReplySequenceService(RecordingWriter()).execute(
            QueueApprovedReplySequenceCommand(
                principal=_principal(),
                draft_ids=draft_ids,
                confirmed=confirmed,
                expected_account="BY",
                expected_recipient_chat_id="recipient",
                interval_seconds=interval,
            )
        )
    assert raised.value.code == code


def _row(
    *,
    sequence_id: str,
    position: int,
    scheduled_at: datetime,
    attempt_status: str | None = None,
    attempt_finished_at: datetime | None = None,
) -> _SequenceRow:
    return _SequenceRow(
        draft_id=uuid4(),
        task_id=UUID(int=101),
        conversation_id=UUID(int=102),
        sequence_id=sequence_id,
        position=position,
        state="scheduled",
        scheduled_at=scheduled_at,
        interval_seconds=60,
        account_id=ACCOUNT_ID,
        project_id=PROJECT_ID,
        expected_account="BY",
        expected_recipient_chat_id="recipient",
        principal_subject="mark",
        workspace_id="mark-personal",
        attempt_status=attempt_status,
        attempt_finished_at=attempt_finished_at,
    )


def test_due_items_enforce_sixty_seconds_after_confirmed_delivery() -> None:
    now = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    sequence_id = str(uuid4())
    first = _row(
        sequence_id=sequence_id,
        position=0,
        scheduled_at=now - timedelta(minutes=2),
        attempt_status="sent",
        attempt_finished_at=now - timedelta(seconds=59),
    )
    second = _row(
        sequence_id=sequence_id,
        position=1,
        scheduled_at=now - timedelta(minutes=1),
    )

    assert _due_items((first, second), now=now) == ()
    due = _due_items((first, second), now=now + timedelta(seconds=1))
    assert len(due) == 1
    assert due[0].draft_id == second.draft_id


def test_due_items_stop_after_ambiguous_attempt() -> None:
    now = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    sequence_id = str(uuid4())
    first = _row(
        sequence_id=sequence_id,
        position=0,
        scheduled_at=now,
        attempt_status="unknown",
        attempt_finished_at=now,
    )
    second = _row(sequence_id=sequence_id, position=1, scheduled_at=now)

    assert _due_items((first, second), now=now + timedelta(hours=1)) == ()


def test_fifty_item_worker_progress_uses_confirmed_completion_not_original_schedule() -> None:
    queued_at = datetime(2026, 9, 27, 18, 0, tzinfo=UTC)
    sequence_id = str(uuid4())
    rows = tuple(
        _row(
            sequence_id=sequence_id,
            position=position,
            scheduled_at=queued_at + timedelta(minutes=position),
            attempt_status="sent" if position < 49 else None,
            attempt_finished_at=(
                queued_at + timedelta(minutes=position, seconds=30)
                if position < 49
                else None
            ),
        )
        for position in range(50)
    )
    assert _due_items(rows, now=queued_at + timedelta(minutes=49, seconds=29)) == ()
    due = _due_items(rows, now=queued_at + timedelta(minutes=49, seconds=30))
    assert len(due) == 1
    assert due[0].draft_id == rows[49].draft_id
    assert due[0].position == 49


@pytest.mark.parametrize("status", ["failed", "unknown", "sending"])
def test_fifty_item_worker_stops_after_non_sent_attempt(status: str) -> None:
    now = datetime(2026, 9, 27, 18, 0, tzinfo=UTC)
    sequence_id = str(uuid4())
    rows = tuple(
        _row(
            sequence_id=sequence_id,
            position=position,
            scheduled_at=now,
            attempt_status="sent" if position < 25 else status if position == 25 else None,
            attempt_finished_at=now if position <= 25 else None,
        )
        for position in range(50)
    )
    assert _due_items(rows, now=now + timedelta(hours=2)) == ()


def test_scalar_projection_is_independent_from_mutated_source_metadata() -> None:
    now = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    metadata: dict[str, object] = {
        "reply_sequence": {
            "id": "sequence-1",
            "position": 0,
            "interval_seconds": 60,
            "scheduled_at": now.isoformat(),
            "state": "scheduled",
            "expected_account": "BY",
            "expected_recipient_chat_id": "recipient",
            "principal_subject": "mark",
            "workspace_id": "mark-personal",
        }
    }
    row = _sequence_row_from_scalars(
        draft_id=uuid4(),
        task_id=uuid4(),
        conversation_id=uuid4(),
        account_id=ACCOUNT_ID,
        project_id=PROJECT_ID,
        prompt_context=metadata,
        attempt_status=None,
        attempt_finished_at=None,
    )

    assert row is not None
    sequence = metadata["reply_sequence"]
    assert isinstance(sequence, dict)
    sequence["state"] = "cancelled"
    sequence["position"] = 99

    assert row.state == "scheduled"
    assert row.position == 0
    assert len(_due_items((row,), now=now)) == 1


def test_scheduled_limit_and_peer_selection() -> None:
    assert Settings(_env_file=None).gate_reply_sequence_max_in_flight == 1
    for invalid in [0, 3]:
        with pytest.raises(ValueError):
            Settings(_env_file=None, GATE_REPLY_SEQUENCE_MAX_IN_FLIGHT=invalid)
    now = datetime.now(UTC)
    first = replace(_row(sequence_id="a", position=0, scheduled_at=now),
                    draft_id=UUID(int=1), expected_recipient_chat_id="007")
    tie = replace(first, sequence_id="b", draft_id=UUID(int=2),
                  expected_recipient_chat_id="7")
    later = replace(tie, sequence_id="c", draft_id=UUID(int=3),
                    scheduled_at=now + timedelta(seconds=1))
    other = replace(later, sequence_id="d", draft_id=UUID(int=4), account_id=uuid4())
    rows = (later, tie, other, first)
    for order in (rows, rows[::-1]):
        due = _due_items(order, now=now + timedelta(seconds=2))
        assert [x.sequence_id for x in due] == ["a", "d"]


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "finish_first"), [(1, 0), (2, 0), (2, 1)])
async def test_independent_scheduled_lanes(monkeypatch, limit, finish_first):
    now = datetime.now(UTC)
    settings = Settings(_env_file=None, GATE_REPLY_SEQUENCE_MAX_IN_FLIGHT=limit)
    async def exercise(turn):
        rows = [
            replace(_row(sequence_id=str(i), position=0, scheduled_at=now),
                    draft_id=UUID(int=i+1), expected_recipient_chat_id=str(i+100))
            for i in range(3)
        ]
        entered = [asyncio.Event() for _ in rows]
        release = [asyncio.Event() for _ in rows]
        started, completed = [], []

        async def discovery(factory, *, now):
            return worker._due_items(rows[turn % 3:] + rows[:turn % 3], now=now)

        async def deliver(item, **kwargs):
            i = int(item.sequence_id)
            assert item.expected_recipient_chat_id == str(i+100)
            started.append(i)
            assert len(started) - len(completed) <= limit
            entered[i].set()
            await release[i].wait()
            completed.append(i)
            return int(i != 0)

        monkeypatch.setattr(worker, "_discover_due_items", discovery)
        monkeypatch.setattr(worker, "_deliver_item", deliver)
        task = asyncio.create_task(worker.run_reply_sequence_once(
            settings=settings, session_factory=None, telegram=None, now=now,
        ))
        try:
            async with asyncio.timeout(3):
                await entered[limit - 1].wait()
                assert started == list(range(limit))
                release[finish_first].set()
                await entered[limit].wait()
                assert completed == [finish_first]
                for gate in release:
                    gate.set()
                assert await task == 2
                assert started == [0, 1, 2]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    for turn in range(30):
        await exercise(turn)


@pytest.mark.anyio
async def test_disabled_loop_does_not_discover_or_send():
    settings = Settings(_env_file=None, GATE_REPLY_SEQUENCE_WORKER_ENABLED=False,
                        GATE_REPLY_SEQUENCE_MAX_IN_FLIGHT=2)
    await worker.run_reply_sequence_worker_loop(
        settings=settings, session_factory=None, telegram=None,
    )


@pytest.mark.parametrize("extreme_time", [False, True])
def test_corrupt_deadline_does_not_starve_an_unrelated_journal(extreme_time):
    now = datetime(2026, 12, 27, tzinfo=UTC)
    first = _row(
        sequence_id="broken", position=0, scheduled_at=now, attempt_status="sent",
        attempt_finished_at=datetime.max.replace(tzinfo=UTC) if extreme_time else now,
    )
    second = replace(
        _row(sequence_id="broken", position=1, scheduled_at=now),
        interval_seconds=60 if extreme_time else 10**30,
    )
    valid = replace(
        _row(sequence_id="independent", position=0, scheduled_at=now),
        expected_recipient_chat_id="2",
    )
    for rows in ([first, second, valid], [valid, second, first]):
        assert [x.draft_id for x in _due_items(rows, now=now)] == [valid.draft_id]
