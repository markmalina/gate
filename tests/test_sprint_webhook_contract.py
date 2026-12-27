"""Legacy callback projection and account-scoped connection selection, without Telegram."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.api import sprint11b_routes as callback
from app.api.sprint15b_routes import sprint15b_telegram_webhook
from app.api.sprint17_send_draft_routes import _resolve_send_connection
from fastapi import HTTPException


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action,text,expected",
    [
        ("send", "Draft sent: fixture", "sent"),
        ("send", "Use Gate MCP", "rejected"),
        ("edit", "Edit draft: fixture", "edit_link_sent"),
        ("edit", "Draft not found: fixture", "rejected"),
    ],
)
async def test_callback_after_commit_and_duplicate(monkeypatch, action, text, expected):
    # A callback has no normalized message. It must reach the original callback guard.
    payload = {
        "update_id": 123,
        "callback_query": {
            "id": "synthetic",
            "from": {"id": 101},
            "data": f"gate:{action}:abcd1234",
            "message": {"message_id": 11, "chat": {"id": 101}},
        },
    }
    request = SimpleNamespace(json=AsyncMock(return_value=payload))
    bot = SimpleNamespace(id=uuid4())
    event = SimpleNamespace(id=uuid4())
    session = SimpleNamespace(add=Mock(), commit=AsyncMock())
    receipt = AsyncMock(side_effect=[(bot, event, False), (bot, event, True)])
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "synthetic")
    monkeypatch.setenv("TELEGRAM_ADMIN_USER_IDS", "101")
    monkeypatch.setattr(callback.sprint9, "_persist_admin_command_receipt", receipt)
    monkeypatch.setattr(callback, "_answer_callback_safely", AsyncMock())
    monkeypatch.setattr(callback, "_clear_callback_keyboard_safely", AsyncMock())
    monkeypatch.setattr(callback, "_lock_draft_and_task_by_ref", AsyncMock())
    send, edit = AsyncMock(return_value=text), AsyncMock(return_value=text)
    monkeypatch.setattr(callback.sprint10, "_send_approved_draft_once", send)
    monkeypatch.setattr(callback.sprint10, "_send_draft_edit_link", edit)

    async def dispatch(secret):
        return await sprint15b_telegram_webhook(
            request=request, x_telegram_secret=secret,
            settings=object(), telegram=object(), session=session,
        )

    with pytest.raises(HTTPException) as exc:
        await dispatch("wrong")
    assert exc.value.status_code == 403
    receipt.assert_not_awaited()
    result = await dispatch("synthetic")
    assert result["send_status"] == expected and result["auto_reply"] == text
    assert (await dispatch("synthetic"))["send_status"] == "duplicate"
    session.commit.assert_awaited_once()
    assert send.await_count == int(action == "send")
    assert edit.await_count == int(action == "edit")


@pytest.mark.anyio
@pytest.mark.parametrize("found", [True, False])
async def test_account_fallback_returns_plain_pair(found):
    account, connection = object(), object()
    row = [connection, account] if found else None
    result = SimpleNamespace(one_or_none=Mock(return_value=row))
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    source = SimpleNamespace(business_connection_id=None)
    pair = await _resolve_send_connection(
        session=session, account_id=uuid4(), conversation=source, trigger_message=source,
    )
    assert pair == ((connection, account) if found else (None, None))
    result.one_or_none.assert_called_once_with()
