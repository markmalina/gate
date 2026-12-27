"""Pure calendar rules for approved sequence journals."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.application.reply_sends import ReplySendError
from app.application.reply_sequences import next_sequence_time
from app.infrastructure.reply_sequence_state import require_continuation_due


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_latest_bound_wins_without_shortening_the_fixed_gap():
    t = datetime(2026, 12, 27, tzinfo=UTC)
    for interval, expected in ((5, 60), (60, 60), (90, 90)):
        assert next_sequence_time(
            t, previous_finished_at=t, interval_seconds=interval,
        ) == t + timedelta(seconds=expected)
    delayed = t + timedelta(seconds=90)
    assert next_sequence_time(delayed, previous_finished_at=t) == delayed
    assert next_sequence_time(t, previous_finished_at=t, continuation_at=delayed) == delayed


@pytest.mark.anyio
@pytest.mark.parametrize("meta", [
    {"dispatch_mode": "scheduled"},
    {"dispatch_mode": "work", "scheduled_at": None},
    {"dispatch_mode": "work", "scheduled_at": "bad"},
    {"dispatch_mode": "work", "scheduled_at": "2026-01-01T00:00:00"},
])
async def test_invalid_calendar_value_cannot_waive_admission(meta):
    draft = SimpleNamespace(prompt_context={"reply_sequence": meta})
    with pytest.raises(ReplySendError) as invalid:
        await require_continuation_due(AsyncMock(), draft)
    assert invalid.value.code == "context_changed"
