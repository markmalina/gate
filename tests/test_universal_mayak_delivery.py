"""Safety tests for the exact Telegram Business Mayak delivery adapter."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from app.application.universal_mayak_demo import DemoDeliveryState
from app.infrastructure.universal_mayak_delivery import (
    TelegramBusinessUniversalMayakDelivery,
    _grant_id,
    _provider_failure,
    _provider_message_id,
    _terminal_receipt,
)

GRANT_ID = UUID("11111111-1111-1111-1111-111111111111")


def test_delivery_reference_is_an_exact_gate_uuid() -> None:
    assert _grant_id(str(GRANT_ID)) == GRANT_ID
    with pytest.raises(ValueError, match="mayak_business_delivery_ref_invalid"):
        _grant_id("provider-selected-target")


def test_provider_message_id_requires_confirmed_telegram_result() -> None:
    assert _provider_message_id({"ok": True, "result": {"message_id": 42}}) == "42"
    assert _provider_message_id({"ok": False, "result": {"message_id": 42}}) is None
    assert _provider_message_id({"ok": True, "result": {}}) is None
    assert _provider_message_id({"ok": True, "result": {"message_id": True}}) is None


def test_transport_failure_is_terminal_unknown() -> None:
    request = httpx.Request("POST", "https://api.telegram.org")
    state, code = _provider_failure(httpx.ConnectError("offline", request=request))

    assert state is DemoDeliveryState.UNKNOWN
    assert code == "telegram_transport_unknown"


def test_terminal_attempt_replays_without_new_provider_call() -> None:
    receipt = _terminal_receipt(
        str(GRANT_ID),
        SimpleNamespace(
            state="unknown",
            provider_message_id=None,
            error_code="telegram_transport_unknown",
        ),
    )

    assert receipt is not None
    assert receipt.state is DemoDeliveryState.UNKNOWN
    assert receipt.error_code == "telegram_transport_unknown"


def test_nonterminal_attempt_does_not_project_a_receipt() -> None:
    assert (
        _terminal_receipt(
            str(GRANT_ID),
            SimpleNamespace(
                state="sending",
                provider_message_id=None,
                error_code=None,
            ),
        )
        is None
    )


class _EmptyRows:
    def all(self):
        return []


class _DeliverySession:
    def __init__(self) -> None:
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        return _EmptyRows()


class _DeliverySessions:
    def __init__(self) -> None:
        self.session = _DeliverySession()

    def begin(self):
        return self.session


class _TelegramMustNotRun:
    async def send_plain_message(self, **_kwargs):
        raise AssertionError("provider call is outside this query regression test")


def test_delivery_binds_account_through_message_not_shared_connector_label() -> None:
    sessions = _DeliverySessions()
    adapter = TelegramBusinessUniversalMayakDelivery(
        sessions=sessions,  # type: ignore[arg-type]
        telegram=_TelegramMustNotRun(),  # type: ignore[arg-type]
        enabled=True,
    )

    receipt = asyncio.run(adapter._reserve(GRANT_ID))

    assert receipt.state is DemoDeliveryState.BLOCKED
    assert receipt.error_code == "mayak_business_binding_invalid"
    statement = str(sessions.session.statements[0])
    assert "accounts.id = messages.account_id" in statement
    assert "accounts.alias = transport_connectors.connector_key" not in statement


def test_provider_free_recovery_requires_one_exact_blocked_binding() -> None:
    sessions = _DeliverySessions()
    adapter = TelegramBusinessUniversalMayakDelivery(
        sessions=sessions,  # type: ignore[arg-type]
        telegram=_TelegramMustNotRun(),  # type: ignore[arg-type]
        enabled=True,
    )

    receipt = asyncio.run(adapter.recover_one_binding_block())

    assert receipt is None
    statement = str(sessions.session.statements[0])
    for required in (
        "agent_installations.installation_key",
        "agent_installations.state",
        "delivery_grants.used_at IS NULL",
        "delivery_grants.revoked_at IS NOT NULL",
        "agent_send_attempts.state",
        "agent_send_attempts.provider_message_id IS NULL",
        "agent_send_attempts.error_code",
        "agent_turns.status",
        "agent_turns.result_code",
    ):
        assert required in statement


def test_unconfirmed_or_conflicting_business_receipt_is_unknown():
    from app.services.telegram import TelegramApiError

    assert _provider_message_id({"ok": True, "result": {"message_id": 0}}) is None
    for code, status in [(400, 503), (None, 200)]:
        state, _ = _provider_failure(TelegramApiError(
            error_code=code, http_status=status, description="fixture",
        ))
        assert state == DemoDeliveryState.UNKNOWN
