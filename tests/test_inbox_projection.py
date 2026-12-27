"""Pure read decisions and cursor binding for MCP inbox projections."""

from uuid import UUID

import pytest
from app.application.inbox_projection import (
    _decode_dialog_events_cursor,
    project_read_status,
)


def decision(**changes):
    args = {
        "task_id": UUID(int=1), "initial_revision": "a", "final_revision": "a",
        "initial_snapshot": "1", "final_snapshot": "1", "cursor": None,
        "dialog_events_cursor": None, "events": [], "events_has_more": False,
        "dialog_scope_complete": True, "issue": None,
    }
    return project_read_status(**(args | changes))


@pytest.mark.parametrize(("changes", "reason"), [
    ({"final_snapshot": "2", "cursor": "page"}, "context_changed_during_read"),
    ({"final_revision": "b"}, "context_changed_during_read"),
    ({"cursor": "page", "dialog_scope_complete": False}, "historical_page"),
    ({"dialog_events_cursor": "older"}, "historical_page"),
    ({"dialog_scope_complete": False, "issue": "gap"}, "context_scope_incomplete"),
    ({"initial_snapshot": None, "final_snapshot": None}, "last_message_id_unavailable"),
    ({"issue": "gap"}, "gap"),
    ({"events": [{"content_available": False, "text_truncated": False}]}, None),
])
def test_unready_read_never_projects_an_authority(changes, reason):
    result = decision(**changes)
    assert not result["context_ready"]
    assert result["context_snapshot"] is None and result["context_revision"] is None
    assert result["context_reason"] == reason


def test_event_page_and_fragment_cursors_are_bound_to_task_and_snapshot():
    receipt = UUID(int=3)
    result = decision(events=[{
        "content_available": True, "text_truncated": True, "text_offset": 4096,
        "received_at": "2026-01-01T10:00:00+00:00", "event_ref": str(receipt),
    }], events_has_more=True)
    assert result["context_ready"] and result["context_snapshot"] == "1"
    fragment = result["dialog_events"][0]["text_next_cursor"]
    page = result["dialog_events_next_cursor"]
    assert _decode_dialog_events_cursor(fragment, task_id=UUID(int=1), snapshot="1") == {
        "receipt_id": receipt, "text_offset": 8192,
    }
    assert _decode_dialog_events_cursor(page, task_id=UUID(int=1), snapshot="1")["before"][1] == (
        receipt
    )
    for cursor in (fragment, page):
        with pytest.raises(ValueError):
            _decode_dialog_events_cursor(cursor, task_id=UUID(int=2), snapshot="1")
        with pytest.raises(ValueError):
            _decode_dialog_events_cursor(cursor, task_id=UUID(int=1), snapshot="2")
