# ruff: noqa
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator, FormatChecker

from app.api import mcp_agent_reads, mcp_routes, mcp_status
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.api.mcp_schemas import MCP_TOOL_OUTPUT_SCHEMAS
from app.api.mcp_routes import (
    MCP_TOOL_SCOPES,
    _counterparty,
    _serialize_connection_health,
)
from app.core.config import get_settings
from app.main import app
from test_reply_formatting_mcp_transport import _assert_main_legacy_output

TOKEN = "mcp-read-token"
ACCOUNT_ID = "22222222-2222-2222-2222-222222222222"
PROJECT_ID = "33333333-3333-3333-3333-333333333333"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _assert_valid_output(tool_name: str, payload: dict[str, Any]) -> None:
    schema = MCP_TOOL_OUTPUT_SCHEMAS[tool_name]
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def _voice_status_payload() -> dict[str, Any]:
    return {
        "state": "disabled",
        "enabled": False,
        "api_key_configured": True,
        "model": "gpt-4o-mini-transcribe",
        "entitlement_active": True,
        "period_key": "2026-07",
        "hard_limit_microusd": 1_000_000,
        "settled_microusd": 1_100,
        "reserved_microusd": 2_000,
        "remaining_microusd": 996_900,
        "settled_count": 1,
        "open_count": 1,
        "unknown_count": 0,
        "reconciliation_required": False,
        "received_count": 3,
        "processing_count": 1,
        "pending_count": 1,
        "active_processing_count": 0,
        "stale_processing_count": 0,
        "nonterminal_archive_missing_count": 0,
        "nonterminal_archive_pending_count": 1,
        "nonterminal_archive_transcribed_count": 0,
        "nonterminal_archive_other_count": 0,
        "nonterminal_transcript_complete_count": 0,
        "nonterminal_summary_complete_count": 0,
        "transport_unknown_archive_missing_count": 1,
        "transport_unknown_archive_present_count": 1,
        "transport_unknown_transcript_complete_count": 1,
        "transport_unknown_summary_complete_count": 0,
        "delivered_count": 1,
        "retry_count": 0,
        "dead_letter_count": 2,
        "last_error_code": "openai_transcription_rejected",
        "telegram_delivery_allowed": False,
    }


def _parity_status_payload() -> dict[str, Any]:
    return {
        "state": "collecting",
        "total_count": 4,
        "matched_count": 2,
        "pending_count": 2,
        "mismatch_count": 0,
        "required_account_count": 2,
        "covered_account_count": 1,
        "mismatch_codes": [],
        "cutover_ready": False,
        "private_content_exposed": False,
    }


async def _voice_status(_session: object, **_kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(payload=_voice_status_payload)


async def _parity_status(_session: object, **_kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(payload=_parity_status_payload)


async def _voice_archive_inventory(
    _session: object,
    **kwargs: Any,
) -> dict[str, object]:
    assert kwargs["workspace_key"] == "mark-personal"
    assert kwargs["account_ids"] and kwargs["project_ids"]
    return {
        "total": 3, "completed": 3, "incomplete": 0,
        "incomplete_recordings": [], "truncated": False,
        "private_content_exposed": False,
    }


async def _historical_debt_status(
    _session: object,
    **_kwargs: Any,
) -> dict[str, object]:
    return {
        "voice_count": 0,
        "parity_count": 0,
        "voice_records": [],
        "parity_records": [],
        "private_content_exposed": False,
        "provider_identifiers_exposed": False,
        "billing_identifiers_exposed": False,
        "mutation_allowed": False,
        "provider_call_allowed": False,
    }


async def _beta_katya_status(
    _session: object,
    **_kwargs: Any,
) -> dict[str, object]:
    return {
        "state": "configuration_incomplete",
        "gates": {
            "production": False,
            "connector": False,
            "privacy_mode_confirmed": False,
            "space_enabled": False,
            "space_ready": False,
            "delivery_enabled": False,
        },
        "configured": {
            "chat_binding": False,
            "subject_binding": False,
            "consent_digest": False,
        },
        "binding_state": "absent",
        "production_ready": False,
        "event_count": 0,
        "consent_count": 0,
        "fact_count": 0,
        "delivery_sent_count": 0,
        "delivery_unknown_count": 0,
        "private_identifiers_exposed": False,
        "private_payload_exposed": False,
    }


async def _beta_wedding_status(
    _session: object,
    **_kwargs: Any,
) -> dict[str, object]:
    return {
        "state": "awaiting_binding",
        "gates": {
            "production": True,
            "connector": True,
            "privacy_mode_confirmed": True,
            "space_enabled": False,
            "space_ready": False,
            "delivery_enabled": False,
        },
        "configured": {
            "chat_binding": False,
            "subject_binding": False,
            "activation_digest": False,
        },
        "binding_state": "absent",
        "production_ready": False,
        "event_count": 0,
        "fact_count": 0,
        "reply_sent_count": 0,
        "reply_unknown_count": 0,
        "private_identifiers_exposed": False,
        "private_payload_exposed": False,
    }


async def _become_intake_status(
    *_args: object,
    **_kwargs: object,
) -> dict[str, object]:
    return {
        "schema": "gate.become-controlled-intake@1",
        "receipt_count": 1,
        "registration_confirmed_count": 1,
        "owner_only_count": 1,
        "registration_ready": True,
        "consent_accepted_count": 0,
        "consent_ready": False,
        "relations_handoff_count": 0,
        "relations_handoff_ready": False,
        "relations_delivery_enabled": False,
        "relations_delivered_count": 0,
        "relations_delivery_ready": False,
        "relations_delivery_attempts": 0,
        "relations_consent_executed_count": 0,
        "relations_consent_executed_ready": False,
        "media_prompt_gate_ready": False,
        "media_prompt_count": 0,
        "media_prompt_sent_count": 0,
        "media_prompt_unknown_count": 0,
        "media_prompt_failed_count": 0,
        "media_prompt_ready": False,
        "media_prompt_reply_required": False,
        "media_prompt_reconciliation_required": False,
        "media_intake_gate_ready": False,
        "media_intake_ready": False,
        "media_intake_count": 0,
        "media_pending_download_count": 0,
        "voice_intake_count": 0,
        "video_intake_count": 0,
        "voice_correlation_count": 0,
        "voice_correlation_ready": False,
        "chain_slot_count": 0,
        "chain_slots_initialized_ready": False,
        "chain_execution_enabled": False,
        "chain_ready_count": 0,
        "chain_requested_count": 0,
        "chain_unknown_count": 0,
        "chain_failed_count": 0,
        "chain_last_failure_code": None,
        "chain_reconciliation_required": False,
        "relations_chain_completed_count": 0,
        "mayaki_chain_completed_count": 0,
        "oko_chain_completed_count": 0,
        "take_chain_completed_count": 0,
        "free_result_delivery_enabled": False,
        "controlled_test_payment_enabled": False,
        "raw_media_retention_days": 7,
        "raw_media_retained_count": 0,
        "raw_media_purged_count": 0,
        "raw_media_retained_bytes": 0,
        "confirmed_transcript_retention_days": 30,
        "confirmed_transcript_retained_count": 0,
        "confirmed_transcript_purged_count": 0,
        "voice_transcription_enabled": False,
        "voice_transcription_data_gate_approved": False,
        "voice_transcription_max_calls": 0,
        "voice_transcription_eligible_count": 0,
        "voice_transcription_prerequisites_ready": False,
        "voice_transcription_gate_ready": False,
        "voice_transcription_attempt_count": 0,
        "voice_transcription_call_boundary_count": 0,
        "voice_transcription_confirmed_count": 0,
        "voice_transcription_rejected_count": 0,
        "voice_transcription_unknown_count": 0,
        "voice_transcription_blocked_count": 0,
        "voice_transcription_settlement_pending_count": 0,
        "voice_transcription_ready": False,
        "voice_transcription_reconciliation_required": False,
        "external_effects": 0,
        "provider_calls": 0,
        "messages_or_publications": 0,
        "media_bytes": 0,
        "real_payments": 0,
        "private_content_exposed": False,
        "provider_identifiers_exposed": False,
        "telegram_identifiers_exposed": False,
    }


async def _become_recovery_status(
    *_args: object,
    **_kwargs: object,
) -> dict[str, object]:
    return {
        "chain_recovery_receipt_count": 1,
        "chain_recovery_prepared_count": 1,
        "chain_recovery_prepared_receipt_enabled": False,
        "chain_recovery_enabled": False,
        "chain_recovery_activation_max_posts": 0,
        "chain_recovery_attempt_version": 2,
        "chain_recovery_target_source_sha": (
            "2078d230852af1c7e3a309f00d716fa2fc664f68"
        ),
        "chain_recovery_source_failure_preserved": True,
        "chain_recovery_attempt_count": 1,
        "chain_recovery_activation_receipt_count": 1,
        "chain_recovery_attempt_digest": "1" * 64,
        "chain_recovery_prepared_digest": "2" * 64,
        "chain_recovery_attempt_state": "prepared",
        "chain_recovery_post_count": 0,
        "chain_recovery_reconciliation_required": False,
        "chain_recovery_mayaki_source_sha": (
            "2078d230852af1c7e3a309f00d716fa2fc664f68"
        ),
        "chain_recovery_oko_source_sha": (
            "2c304529d04be43726e677d2b864c4b5f8283be8"
        ),
        "chain_recovery_take_source_sha": (
            "4a81bf8e221929be8b8898ddd52a0cbdbbe2e9dc"
        ),
        "chain_recovery_take_receipt_digest": None,
        "chain_recovery_mayaki_state": "not_started",
        "chain_recovery_mayaki_post_count": 0,
        "chain_recovery_mayaki_request_digest": None,
        "chain_recovery_mayaki_receipt_digest": None,
        "chain_recovery_oko_state": "not_started",
        "chain_recovery_oko_post_count": 0,
        "chain_recovery_oko_request_digest": None,
        "chain_recovery_oko_receipt_digest": None,
        "chain_recovery_take_state": "not_started",
        "chain_recovery_take_post_count": 0,
        "chain_recovery_take_request_digest": None,
    }


async def _become_quest_status(
    *_args: object,
    **_kwargs: object,
) -> dict[str, object]:
    return {
        "quest_projection_enabled": False,
        "quest_activation_max_operations": 0,
        "quest_role_gate_enabled": False,
        "quest_approval_gate_enabled": False,
        "quest_count": 0,
        "quest_participant_count": 0,
        "quest_approval_count": 0,
        "quest_enrollment_count": 0,
        "quest_attempt_count": 0,
        "quest_reconciliation_required": False,
        "quest_external_effects": 0,
    }


async def _become_connectivity(
    *_args: object,
    **_kwargs: object,
) -> dict[str, object]:
    return {
        "mayaki_connectivity_proven": True,
        "mayaki_connectivity_error_code": None,
        "mayaki_service_name": "become-mayaki-controlled",
        "mayaki_private_hostname": (
            "become-mayaki-controlled.railway.internal"
        ),
        "mayaki_private_port": 3000,
        "mayaki_source_sha": (
            "2078d230852af1c7e3a309f00d716fa2fc664f68"
        ),
        "mayaki_health_external_effects": 0,
        "oko_connectivity_proven": True,
        "oko_connectivity_error_code": None,
        "oko_service_name": "become-oko-controlled",
        "oko_private_hostname": "become-oko-controlled.railway.internal",
        "oko_private_port": 3000,
        "oko_source_sha": "2c304529d04be43726e677d2b864c4b5f8283be8",
        "oko_health_external_effects": 0,
        "take_connectivity_proven": True,
        "take_connectivity_error_code": None,
        "take_service_name": "become-take-controlled",
        "take_private_hostname": "become-take-controlled.railway.internal",
        "take_private_port": 8000,
        "take_source_sha": "4a81bf8e221929be8b8898ddd52a0cbdbbe2e9dc",
        "take_health_external_effects": 0,
    }


class UnexpectedTelegramClient:
    """Fail if a read-only MCP test reaches the Telegram provider."""

    async def send_message(self, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("read-only MCP test attempted Telegram send")

    async def get_business_connection(self, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("read-only MCP test queried Telegram")


class FakeMcpResult:
    def __init__(self, scalar: int | None = None, rows: list[Any] | None = None) -> None:
        self._scalar = scalar
        self._rows = rows or []

    def scalar_one(self) -> int:
        if self._scalar is None:
            raise AssertionError("Expected scalar result")
        return self._scalar

    def all(self) -> list[Any]:
        return self._rows

    def one_or_none(self) -> Any | None:
        if len(self._rows) > 1:
            raise AssertionError("Expected at most one row")
        return self._rows[0] if self._rows else None


class FakeMcpSession:
    def __init__(
        self,
        scalar_results: list[Any] | None = None,
        row_result_batches: list[list[Any]] | None = None,
    ) -> None:
        self.scalar_results = scalar_results or [0] * 11
        self.row_result_batches = row_result_batches or []
        self.statements: list[Any] = []

    async def execute(self, statement: object) -> FakeMcpResult:
        self.statements.append(statement)
        if self.row_result_batches:
            return FakeMcpResult(rows=self.row_result_batches.pop(0))
        return FakeMcpResult(scalar=self.scalar_results.pop(0))

    async def scalar(self, statement: object) -> int:
        self.statements.append(statement)
        return self.scalar_results.pop(0)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def mcp_security_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("GATE_MCP_ENABLED", "true")
    monkeypatch.setenv("MCP_AUTH_MODE", "temporary_bearer")
    monkeypatch.setenv("MCP_READ_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("MCP_READ_WORKSPACE_ID", "mark-personal")
    monkeypatch.setenv("MCP_READ_ACCOUNT_IDS", ACCOUNT_ID)
    monkeypatch.setenv("MCP_READ_PROJECT_IDS", PROJECT_ID)
    get_settings.cache_clear()
    app.dependency_overrides[get_telegram_client] = lambda: UnexpectedTelegramClient()
    yield
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def mcp_context() -> Iterator[FakeMcpSession]:
    session = FakeMcpSession(
        [
            2,
            3,
            2,
            4,
            5,
            6,
            1,
            2,
            7,
            0,
            0,
            1,
            1,
            0,
            1,
            0,
            0,
            0,
            1,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            None,
            0,
            0,
        ]
    )

    async def override_session() -> AsyncIterator[FakeMcpSession]:
        yield session

    app.dependency_overrides[get_db_session] = override_session
    yield session


@pytest.fixture
def unanswered_context() -> Iterator[FakeMcpSession]:
    now = datetime(2026, 7, 12, 6, 30, tzinfo=UTC)
    task = SimpleNamespace(
        id=UUID("11111111-1111-1111-1111-111111111111"),
        status="needs_reply",
        priority=10,
        reason="inbound_human_message",
        account_id=UUID(ACCOUNT_ID),
        project_id=UUID(PROJECT_ID),
        created_at=now,
    )
    conversation = SimpleNamespace(
        id=UUID("44444444-4444-4444-4444-444444444444"),
        account_id=UUID(ACCOUNT_ID),
        project_id=UUID(PROJECT_ID),
        chat_id="8648171437",
        business_connection_id="bc-origin",
    )
    message = SimpleNamespace(
        id=UUID("55555555-5555-5555-5555-555555555555"),
        account_id=UUID(ACCOUNT_ID),
        project_id=UUID(PROJECT_ID),
        direction="inbound",
        source="telegram",
        chat_id="8648171437",
        sender_id="12345",
        recipient_id=None,
        text="Привет, хочу заниматься Око Возрождения",
        created_at=now,
        received_at=now,
        sent_at=None,
    )
    inbound_update = SimpleNamespace(
        payload={
            "business_message": {
                "from": {
                    "id": 12345,
                    "first_name": "Анна",
                    "username": "anna_example",
                },
                "chat": {"id": 8648171437},
            }
        }
    )
    outbound_message = SimpleNamespace(
        id=UUID("66666666-6666-6666-6666-666666666666"),
        account_id=UUID(ACCOUNT_ID),
        project_id=UUID(PROJECT_ID),
        direction="outbound",
        source="telegram",
        chat_id="8648171437",
        sender_id="7819816320",
        recipient_id="8648171437",
        text="Анна, привет!",
        created_at=now,
        received_at=None,
        sent_at=now,
    )
    outbound_update = SimpleNamespace(
        payload={
            "business_message": {
                "from": {"id": 7819816320, "first_name": "Марк"},
                "chat": {
                    "id": 8648171437,
                    "first_name": "Анна",
                    "username": "anna_example",
                },
            }
        }
    )
    account = SimpleNamespace(
        id=UUID(ACCOUNT_ID),
        alias="telegram_mark_ru",
        country_code="RU",
    )
    session = FakeMcpSession(
        row_result_batches=[
            [
                (
                    task,
                    conversation,
                    message,
                    inbound_update,
                    account,
                    1,
                    "Аня — бухгалтер",
                )
            ],
            [
                (
                    outbound_message,
                    outbound_update,
                    account,
                    task.id,
                    "Аня — бухгалтер",
                )
            ],
        ]
    )

    async def override_session() -> AsyncIterator[FakeMcpSession]:
        yield session

    app.dependency_overrides[get_db_session] = override_session
    yield session


@pytest.fixture
def reply_context() -> Iterator[FakeMcpSession]:
    now = datetime(2026, 7, 12, 6, 30, tzinfo=UTC)
    task = SimpleNamespace(
        id=UUID("11111111-1111-1111-1111-111111111111"),
        status="needs_reply",
    )
    conversation = SimpleNamespace(
        id=UUID("44444444-4444-4444-4444-444444444444"),
        account_id=UUID(ACCOUNT_ID),
        project_id=UUID(PROJECT_ID),
        chat_id="8648171437",
        business_connection_id="bc-origin",
    )
    conversation.last_inbound_at = now
    trigger = SimpleNamespace(
        id=UUID("55555555-5555-5555-5555-555555555555"),
        account_id=UUID(ACCOUNT_ID),
        project_id=UUID(PROJECT_ID),
        direction="inbound",
        source="telegram",
        chat_id="8648171437",
        sender_id="12345",
        recipient_id=None,
        text="Доброе, сделаю что-нибудь с этим",
        created_at=now,
        received_at=now,
        sent_at=None,
    )
    inbound_update = SimpleNamespace(
        payload={
            "business_message": {
                "from": {"id": 12345, "first_name": "Анна"},
                "chat": {"id": 8648171437},
            }
        }
    )
    account = SimpleNamespace(
        id=UUID(ACCOUNT_ID),
        alias="telegram_mark_ru",
        country_code="RU",
        telegram_user_id=999,
    )
    outbound = SimpleNamespace(
        id=UUID("66666666-6666-6666-6666-666666666666"),
        direction="outbound",
        source="telegram",
        chat_id="8648171437",
        sender_id="7819816320",
        recipient_id="8648171437",
        text="Привет, Анна",
        created_at=now,
        received_at=None,
        sent_at=now,
    )
    outbound_update = SimpleNamespace(payload={})
    session = FakeMcpSession(
        row_result_batches=[
            [
                (
                    task,
                    conversation,
                    trigger,
                    inbound_update,
                    account,
                    "Аня — бухгалтер",
                )
            ],
            [
                (outbound, outbound_update, "Аня — бухгалтер"),
                (trigger, inbound_update, "Аня — бухгалтер"),
            ],
        ]
    )

    async def override_session() -> AsyncIterator[FakeMcpSession]:
        yield session

    app.dependency_overrides[get_db_session] = override_session
    yield session


def test_counterparty_prefers_gate_identity_snapshot_over_telegram_profile() -> None:
    message = SimpleNamespace(
        direction="outbound",
        sender_id="owner",
        recipient_id="12345",
        chat_id="12345",
        payload={"_gate_counterparty": {"display_name": "Женя — зал"}},
    )
    telegram_update = SimpleNamespace(
        payload={
            "business_message": {
                "chat": {
                    "id": 12345,
                    "first_name": "Evgeniy",
                    "username": "profile_username",
                }
            }
        }
    )

    counterparty = _counterparty(
        message=message,
        telegram_update=telegram_update,
    )

    assert counterparty["label"] == "Женя — зал"
    assert counterparty["display_name"] == "Женя — зал"
    assert counterparty["username"] == "profile_username"


def test_counterparty_prefers_current_import_over_stale_message_snapshot() -> None:
    message = SimpleNamespace(
        direction="outbound",
        sender_id="owner",
        recipient_id="12345",
        chat_id="12345",
        payload={"_gate_counterparty": {"display_name": "Evgeniy Profile"}},
    )
    telegram_update = SimpleNamespace(
        payload={
            "business_message": {
                "chat": {
                    "id": 12345,
                    "first_name": "Evgeniy",
                    "username": "profile_username",
                }
            }
        }
    )

    counterparty = _counterparty(
        message=message,
        telegram_update=telegram_update,
        resolved_contact_name="Женя — зал",
    )

    assert counterparty["label"] == "Женя — зал"
    assert counterparty["display_name"] == "Женя — зал"
    assert counterparty["username"] == "profile_username"


def test_counterparty_prefers_imported_contact_name_over_telegram_profile() -> None:
    message = SimpleNamespace(
        direction="inbound",
        sender_id="12345",
        recipient_id=None,
        chat_id="12345",
        payload={},
    )
    telegram_update = SimpleNamespace(
        payload={
            "business_message": {
                "from": {
                    "id": 12345,
                    "first_name": "Anna Profile",
                    "username": "profile_username",
                }
            }
        }
    )

    counterparty = _counterparty(
        message=message,
        telegram_update=telegram_update,
        resolved_contact_name="Аня — бухгалтер",
    )

    assert counterparty["label"] == "Аня — бухгалтер"
    assert counterparty["display_name"] == "Аня — бухгалтер"
    assert counterparty["username"] == "profile_username"


def test_connection_health_reports_ready_account_without_exposing_connection_id() -> None:
    now = datetime(2026, 7, 13, 9, 0, tzinfo=UTC)
    account = SimpleNamespace(
        id=UUID(ACCOUNT_ID),
        alias="telegram_mark_ru",
        country_code="RU",
    )
    connection = SimpleNamespace(
        is_enabled=True,
        rights={"can_reply": True},
        last_update_at=now,
        last_error=None,
        business_connection_id="must-not-leak",
    )

    health = _serialize_connection_health(
        account=account,
        connection=connection,
    )

    assert health["state"] == "ready"
    assert health["can_reply"] is True
    assert "business_connection_id" not in health


async def _post(payload: dict[str, Any], headers: dict[str, str] | None = None):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/mcp",
            json=payload,
            headers=AUTH_HEADERS if headers is None else headers,
        )


@pytest.mark.anyio
async def test_mcp_is_disabled_by_default(
    mcp_context: FakeMcpSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    del mcp_context
    monkeypatch.setenv("GATE_MCP_ENABLED", "false")
    get_settings.cache_clear()
    response = await _post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert response.status_code == 404


@pytest.mark.anyio
async def test_mcp_rejects_missing_or_wrong_bearer(mcp_context: FakeMcpSession) -> None:
    del mcp_context
    payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    missing = await _post(payload, headers={})
    wrong = await _post(payload, headers={"Authorization": "Bearer wrong"})
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert wrong.status_code == 401


@pytest.mark.anyio
async def test_mcp_rejects_incomplete_access_scope(
    mcp_context: FakeMcpSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    del mcp_context
    monkeypatch.setenv("MCP_READ_PROJECT_IDS", "")
    get_settings.cache_clear()
    response = await _post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert response.status_code == 503


@pytest.mark.anyio
async def test_mcp_initialize_and_tools_list_are_authenticated(
    mcp_context: FakeMcpSession,
) -> None:
    del mcp_context
    initialize = await _post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    tools_response = await _post({"jsonrpc": "2.0", "id": "tools", "method": "tools/list"})
    assert initialize.status_code == 200
    assert initialize.json()["result"]["serverInfo"]["name"] == "gate"
    tools = tools_response.json()["result"]["tools"]
    assert [tool["name"] for tool in tools] == [
        "gate_get_status",
        "gate_list_unanswered",
        "gate_get_reply_context",
        "gate_get_owner_reply_readiness",
        "gate_save_reply_draft",
        "gate_prepare_reply_document",
        "gate_prepare_reply_media",
        "gate_preview_reply_media",
        "gate_send_approved_reply",
        "gate_send_approved_document",
        "gate_queue_approved_reply_sequence",
        "gate_stop_reply_sequence",
        "gate_alpha_list_installations",
        "gate_alpha_get_webhook_status",
        "gate_alpha_control_installation",
        "gate_alpha_run_model_preflight",
        "gate_alpha_list_shadow_reviews",
        "gate_alpha_get_test_group_presence",
        "gate_alpha_send_review",
        "gate_alpha_verify_review_replay",
        "gate_beta_export_space_checkpoint",
        "gate_beta_get_provider_probe",
    ]
    for tool in tools:
        assert tool["outputSchema"] == MCP_TOOL_OUTPUT_SCHEMAS[tool["name"]]
        Draft202012Validator.check_schema(tool["outputSchema"])
    for tool_name in (
        "gate_get_reply_context",
        "gate_get_owner_reply_readiness",
        "gate_save_reply_draft",
        "gate_prepare_reply_document",
        "gate_prepare_reply_media",
        "gate_preview_reply_media",
        "gate_send_approved_reply",
        "gate_send_approved_document",
        "gate_queue_approved_reply_sequence",
        "gate_stop_reply_sequence",
        "gate_alpha_get_webhook_status",
        "gate_alpha_control_installation",
        "gate_alpha_run_model_preflight",
        "gate_alpha_list_shadow_reviews",
        "gate_alpha_get_test_group_presence",
        "gate_alpha_send_review",
        "gate_alpha_verify_review_replay",
        "gate_beta_export_space_checkpoint",
        "gate_beta_get_provider_probe",
    ):
        _assert_valid_output(tool_name, {"error": "invalid_arguments"})
    media_tools = {tool["name"]: tool for tool in tools if tool["name"] in {
        "gate_prepare_reply_media", "gate_preview_reply_media"
    }}
    assert media_tools["gate_prepare_reply_media"]["annotations"]["readOnlyHint"] is False
    assert media_tools["gate_preview_reply_media"]["annotations"]["readOnlyHint"] is True
    tools = [tool for tool in tools if tool["name"] not in media_tools]
    assert tools[0]["annotations"]["readOnlyHint"] is True
    assert tools[1]["annotations"]["readOnlyHint"] is True
    assert tools[2]["annotations"]["readOnlyHint"] is True
    assert tools[3]["annotations"]["readOnlyHint"] is True
    assert tools[4]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }
    assert tools[5]["annotations"] == tools[4]["annotations"]
    assert tools[7]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert tools[6]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert tools[8]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    }
    assert tools[9]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools[10]["annotations"]["readOnlyHint"] is True
    assert tools[11]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert tools[12]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools[13]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert tools[14]["annotations"]["readOnlyHint"] is True
    assert tools[17]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools[18]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools[19]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert (
        MCP_TOOL_SCOPES["gate_beta_get_provider_probe"]
        == "gate:agents:manage"
    )


@pytest.mark.anyio
async def test_beta_provider_probe_cannot_create_unanchored_wedding_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = {
        "provider": "telegram_bot_api",
        "provider_calls": 2,
        "call_surface": {
            "read_methods": ["getWebhookInfo", "getMe"],
            "mutations_allowed": False,
        },
        "webhook": {
            "configured": True,
            "exact_match": True,
            "actual_origin_match": True,
            "url_host": "gate.example",
            "url_path": "/telegram/beta/webhook",
            "expected_path": "/telegram/beta/webhook",
            "allowed_updates": ["message", "my_chat_member", "callback_query"],
            "pending_update_count": 0,
            "max_connections": 40,
            "has_custom_certificate": False,
            "last_error": {
                "present": False,
                "date": None,
                "message": None,
            },
        },
        "identity": {
            "username_match": True,
            "can_join_groups": True,
            "can_read_all_group_messages": True,
            "ordinary_group_messages_available": True,
            "privacy_mode_enabled": False,
        },
        "provider_identifiers_exposed": False,
        "telegram_private_data_exposed": False,
        "secrets_exposed": False,
    }

    async def read_probe(**_kwargs: object) -> dict[str, object]:
        return probe

    class HttpClientContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_args: object) -> None:
            return None

    def unexpected_telegram_client(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("read-only provider probe constructed a Telegram client")

    class UnexpectedSession:
        def __getattr__(self, _name: str) -> object:
            raise AssertionError("read-only provider probe touched the database")

    monkeypatch.setattr(mcp_agent_reads, "get_beta_provider_probe", read_probe)
    monkeypatch.setattr(
        mcp_agent_reads,
        "build_telegram_http_client",
        lambda: HttpClientContext(),
    )
    monkeypatch.setattr(mcp_routes, "TelegramClient", unexpected_telegram_client)

    result = await mcp_routes._beta_get_provider_probe_tool_result(
        request_id="probe",
        arguments={"confirmed": True},
        principal=SimpleNamespace(
            access_scope=SimpleNamespace(workspace_id="mark-personal")
        ),
        session=UnexpectedSession(),  # type: ignore[arg-type]
        settings=SimpleNamespace(
            gate_env="production",
            gate_beta_connector_enabled=True,
        ),  # type: ignore[arg-type]
    )

    activation = result["result"]["structuredContent"]["activation"]
    assert activation == {
        "state": "binding_creation_disabled",
        "candidate_count": 0,
        "binding_created": False,
        "prompt_required": False,
        "prompt_delivery": "not_attempted",
        "private_identifiers_exposed": False,
        "private_payload_exposed": False,
        "consent_digest_exposed": False,
    }
    _assert_valid_output(
        "gate_beta_get_provider_probe",
        result["result"]["structuredContent"],
    )

    probe["webhook"]["allowed_updates"] = ["message", "my_chat_member"]
    missing_callback = await mcp_routes._beta_get_provider_probe_tool_result(
        request_id="probe-without-callback",
        arguments={"confirmed": True},
        principal=SimpleNamespace(
            access_scope=SimpleNamespace(workspace_id="mark-personal")
        ),
        session=UnexpectedSession(),  # type: ignore[arg-type]
        settings=SimpleNamespace(
            gate_env="production",
            gate_beta_connector_enabled=True,
        ),  # type: ignore[arg-type]
    )

    assert missing_callback["result"]["isError"] is True
    assert missing_callback["result"]["structuredContent"] == {
        "error": "beta_binding_provider_not_exact"
    }


@pytest.mark.anyio
async def test_mcp_status_is_scoped(
    mcp_context: FakeMcpSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "b" * 40)
    get_settings.cache_clear()
    calls_status = mcp_status.dropbox_call_operational_status

    async def calls_status_with_reasons(*args: Any, **kwargs: Any) -> Any:
        snapshot, _ = await calls_status(*args, **kwargs)
        return snapshot, {"telegram_voice_no_speech": 104, "unspecified": 1}

    monkeypatch.setattr(
        mcp_status, "dropbox_call_operational_status", calls_status_with_reasons,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.beta_katya_space_operational_status",
        _beta_katya_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.beta_wedding_space_operational_status",
        _beta_wedding_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.telegram_voice_operational_status",
        _voice_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.telegram_business_text_parity_status",
        _parity_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.historical_debt_diagnostics",
        _historical_debt_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.owner_voice_archive_inventory",
        _voice_archive_inventory,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.become_controlled_intake_status",
        _become_intake_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.become_i4_recovery_status",
        _become_recovery_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.become_quest_status",
        _become_quest_status,
    )
    monkeypatch.setattr(
        "app.api.mcp_status.probe_all_i4_connectivity",
        _become_connectivity,
    )
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "call-1",
            "method": "tools/call",
            "params": {"name": "gate_get_status", "arguments": {}},
        }
    )
    result = response.json()["result"]
    structured = result["structuredContent"]
    _assert_valid_output("gate_get_status", structured)
    _assert_main_legacy_output("gate_get_status", structured)
    status_text = result["content"][0]["text"]
    assert "Dropbox Calls by reason (all incomplete recordings):" in status_text
    assert "Локальная сессия MTProto:" in status_text
    assert "personal_telegram_ru_bridge" not in structured
    assert "source_sha" not in structured
    assert "- telegram_voice_no_speech: 104" in status_text
    assert "- unspecified: 1" in status_text
    assert len(structured["mcp"]["tools"]) == 18
    assert structured["mcp"]["tools"] == mcp_routes.MCP_LEGACY_STATUS_TOOL_NAMES
    assert set(structured["mcp"]["tools"]) < set(mcp_routes.MCP_TOOL_NAMES)
    assert structured["telegram_voice_archives"]["completed"] == 3
    assert structured["telegram_voice_archives"]["incomplete"] == 0
    assert structured["access"]["workspace_id"] == "mark-personal"
    assert structured["counts"]["accounts"] == 2
    assert structured["counts"]["unanswered"] == 1
    assert structured["mcp"]["auth"] == "temporary_bearer_enforced"
    assert structured["counts"]["answered_messages"] == 2
    assert structured["connection_health"] == []
    assert structured["contact_directory"] == []
    assert structured["alpha_canary"]["one_group_discovered"] is True
    assert structured["alpha_canary"]["one_active_exact_revision"] is False
    assert structured["alpha_canary"]["groups_within_capacity"] is True
    assert structured["alpha_canary"]["all_active_bindings_exact"] is False
    assert structured["alpha_canary"]["reviewed_model_release_ready"] is False
    assert structured["alpha_canary"]["delivery_enabled"] is False
    assert structured["alpha_canary"]["audit"] == {
        "canonical_messages": 1,
        "agent_turns": 0,
        "delivery_grants": 0,
        "send_attempts": 0,
    }
    model_shadow = structured["alpha_canary"]["model_shadow"]
    assert model_shadow["state"] == "configuration_incomplete"
    assert model_shadow["staged_deployments"] == 1
    assert model_shadow["provider_preflight_verified"] is False
    assert model_shadow["provider_preflight_successes"] == 0
    assert model_shadow["provider_preflight_failures"] == 0
    assert model_shadow["telegram_delivery_blocked"] is True
    assert model_shadow["model_delivery_grants"] == 0
    assert model_shadow["stuck_provider_preflights"] == 0
    assert model_shadow["last_provider_error_category"] == "none"
    assert model_shadow["promotion_dry_run"]["execution_mode"] == "dry_run"
    assert model_shadow["promotion_dry_run"]["mutation_allowed"] is False
    assert model_shadow["budget"] == {
        "monthly_microusd": 50_000_000,
        "reserved_microusd": 0,
        "remaining_microusd": 50_000_000,
    }
    assert structured["become_controlled_intake"]["receipt_count"] == 1
    assert structured["become_controlled_intake"]["registration_ready"] is True
    assert (
        structured["become_controlled_intake"]["mayaki_connectivity_proven"]
        is True
    )
    assert (
        structured["become_controlled_intake"]["chain_recovery_enabled"]
        is False
    )
    assert (
        structured["become_controlled_intake"][
            "chain_recovery_source_failure_preserved"
        ]
        is True
    )
    assert (
        structured["become_controlled_intake"]["quest_projection_enabled"]
        is False
    )
    assert (
        structured["become_controlled_intake"]["quest_activation_max_operations"]
        == 0
    )
    assert structured["become_controlled_intake"]["quest_count"] == 0
    assert structured["become_controlled_intake"]["private_content_exposed"] is False
    assert (
        structured["become_controlled_intake"]["provider_identifiers_exposed"]
        is False
    )
    assert (
        structured["become_controlled_intake"]["telegram_identifiers_exposed"]
        is False
    )
    assert structured["beta_katya_space"]["state"] == "configuration_incomplete"
    assert structured["beta_katya_space"]["private_identifiers_exposed"] is False
    assert structured["beta_katya_space"]["private_payload_exposed"] is False
    assert structured["beta_wedding_space"]["state"] == "awaiting_binding"
    assert structured["beta_wedding_space"]["private_identifiers_exposed"] is False
    assert structured["beta_wedding_space"]["private_payload_exposed"] is False
    assert structured["telegram_voice"] == _voice_status_payload()
    assert structured["telegram_business_text_parity"] == _parity_status_payload()
    assert structured["historical_debt"]["voice_count"] == 0
    assert structured["historical_debt"]["parity_count"] == 0
    assert structured["historical_debt"]["mutation_allowed"] is False
    assert "Contact directory:" in result["content"][0]["text"]
    assert "accepted_messages: 1" in result["content"][0]["text"]
    assert "Alpha model shadow:" in result["content"][0]["text"]
    assert "budget_remaining: $50.000000" in result["content"][0]["text"]
    assert "promotion_next: provider_preflight" in result["content"][0]["text"]
    assert "Telegram voice transcription:" in result["content"][0]["text"]
    assert "pending_count: 1" in result["content"][0]["text"]
    assert "active_processing_count: 0" in result["content"][0]["text"]
    assert "stale_processing_count: 0" in result["content"][0]["text"]
    assert "nonterminal_archive_pending_count: 1" in result["content"][0]["text"]
    assert "transport_unknown_archive_missing_count: 1" in result["content"][0]["text"]
    assert "transport_unknown_transcript_complete_count: 1" in result["content"][0]["text"]
    assert "Telegram Business text parity:" in result["content"][0]["text"]
    assert "cutover_ready: False" in result["content"][0]["text"]
    assert "budget_remaining: $0.996900" in result["content"][0]["text"]
    assert len(mcp_context.statements) == 33


@pytest.mark.anyio
async def test_mcp_list_unanswered_returns_only_query_scoped_items(
    unanswered_context: FakeMcpSession,
) -> None:
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "unanswered-1",
            "method": "tools/call",
            "params": {"name": "gate_list_unanswered", "arguments": {"limit": 5}},
        }
    )
    result = response.json()["result"]
    _assert_valid_output("gate_list_unanswered", result["structuredContent"])
    assert result["structuredContent"]["count"] == 1
    item = result["structuredContent"]["items"][0]
    assert item["account_id"] == ACCOUNT_ID
    assert item["project_id"] == PROJECT_ID
    assert item["account"] == {
        "id": ACCOUNT_ID,
        "alias": "telegram_mark_ru",
        "label": "RU",
    }
    assert item["message"]["direction"] == "inbound"
    assert item["pending_message_count"] == 1
    assert item["message"]["text_preview"] == "Привет, хочу заниматься Око Возрождения"
    assert item["counterparty"] == {
        "platform": "telegram",
        "platform_user_id": "12345",
        "display_name": "Аня — бухгалтер",
        "username": "anna_example",
        "label": "Аня — бухгалтер",
    }
    assert result["structuredContent"]["answered_count"] == 1
    answered = result["structuredContent"]["answered_items"][0]
    assert answered["task_id"] == str(
        UUID("11111111-1111-1111-1111-111111111111")
    )
    assert answered["task_ref"] == "11111111"
    assert answered["follow_up_available"] is True
    assert answered["message"]["direction"] == "outbound"
    assert answered["message"]["text_preview"] == "Анна, привет!"
    assert answered["counterparty"]["label"] == "Аня — бухгалтер"
    assert answered["account"]["label"] == "RU"
    unanswered_statement = str(unanswered_context.statements[0])
    answered_statement = str(unanswered_context.statements[1])
    assert "reply_tasks.account_id IN" in unanswered_statement
    assert "reply_tasks.project_id IN" in unanswered_statement
    assert "row_number()" in unanswered_statement
    assert "conversations.last_outbound_at" in unanswered_statement
    assert "messages.direction" in unanswered_statement
    assert "messages.direction" in answered_statement
    assert "messages.source IN" in answered_statement
    assert "person_identities.account_id = messages.account_id" in unanswered_statement
    assert "person_identities.account_id = messages.account_id" in answered_statement


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [None, "snapshot", "revision"])
@pytest.mark.parametrize("selector", ["11111111-1111-1111-1111-111111111111", "ru:chat:20202"])
async def test_mcp_reply_context_shows_account_and_chronological_history(
    reply_context: FakeMcpSession,
    monkeypatch: pytest.MonkeyPatch,
    changed: str | None,
    selector: str,
) -> None:
    task_id = UUID("11111111-1111-1111-1111-111111111111")
    snapshots = iter(("101", "102" if changed == "snapshot" else "101"))
    revisions = iter(("a" * 64, ("b" if changed == "revision" else "a") * 64))

    async def snapshot(*args, **kwargs):
        return next(snapshots)
    async def revision(*args, **kwargs):
        return next(revisions)
    async def events(*args, **kwargs):
        return [], False, True
    async def read_issue(*args, **kwargs):
        return None
    async def find_exact_task(*, session, scope, chat_id):
        assert session is reply_context
        assert scope.account_ids == {UUID(ACCOUNT_ID)}
        assert chat_id == "20202"
        return task_id
    # Chronology/schema unit test; real revision SQL is covered in PostgreSQL.
    monkeypatch.setattr("app.api.mcp_reply_context.find_ru_business_reply_task", find_exact_task)
    monkeypatch.setattr("app.infrastructure.mcp_inbox.dialog_read_issue", read_issue)
    monkeypatch.setattr("app.infrastructure.mcp_inbox.dialog_event_revision", revision)
    monkeypatch.setattr("app.infrastructure.mcp_inbox.dialog_snapshot", snapshot)
    monkeypatch.setattr("app.infrastructure.mcp_inbox.recent_dialog_events", events)
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "context-1",
            "method": "tools/call",
            "params": {
                "name": "gate_get_reply_context",
                "arguments": {
                    "task_id": selector,
                    "limit": 10,
                },
            },
        }
    )

    result = response.json()["result"]
    structured = result["structuredContent"]
    _assert_valid_output("gate_get_reply_context", structured)
    assert structured["task_id"] == str(task_id)
    assert structured["context_ready"] is (changed is None)
    assert structured["business_reply_window"] == "expired"
    assert "истекло 24-часовое окно ответа" in result["content"][0]["text"]
    assert structured["context_snapshot"] == ("101" if changed is None else None)
    assert structured["context_revision"] == ("a" * 64 if changed is None else None)
    assert structured["account"]["label"] == "RU"
    assert structured["counterparty"]["label"] == "Аня — бухгалтер"
    assert {
        item["counterparty"]["label"] for item in structured["messages"]
    } == {"Аня — бухгалтер"}
    assert [item["direction"] for item in structured["messages"]] == [
        "inbound",
        "outbound",
    ]
    assert "[RU]" in result["content"][0]["text"]
    assert len(reply_context.statements) == 3
    assert structured["reply_sequences"] == []
    series_query = str(reply_context.statements[2])
    assert "reply_drafts.account_id IN" in series_query
    assert "reply_drafts.project_id IN" in series_query
    assert "reply_drafts.reply_task_id =" in series_query
    assert "workspace_id" in str(reply_context.statements[2].compile().params)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments",
    [
        {"task_id": "ru:chat:-20202"},
        {"task_id": "ru:chat:020202"},
        {"task_id": "ru:chat:4503599627370496"},
        {"task_id": "ru:chat:20202", "cursor": "old-task-cursor"},
        {"task_id": "ru:chat:20202", "dialog_events_cursor": "old-events-cursor"},
    ],
)
async def test_mcp_reply_context_rejects_invalid_exact_chat_before_query(
    mcp_context: FakeMcpSession, arguments: dict[str, str]
) -> None:
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "invalid-chat",
            "method": "tools/call",
            "params": {"name": "gate_get_reply_context", "arguments": arguments},
        }
    )
    assert response.json()["result"]["structuredContent"] == {"error": "invalid_arguments"}
    assert mcp_context.statements == []


@pytest.mark.anyio
async def test_mcp_unknown_tool_returns_jsonrpc_error(mcp_context: FakeMcpSession) -> None:
    del mcp_context
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "bad-tool",
            "method": "tools/call",
            "params": {"name": "gate_send_draft", "arguments": {}},
        }
    )
    payload = response.json()
    assert payload["error"]["code"] == -32601
    assert payload["error"]["message"] == "Unknown tool: gate_send_draft"


@pytest.mark.anyio
async def test_temporary_read_bearer_cannot_save_drafts(mcp_context: FakeMcpSession) -> None:
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "write-blocked",
            "method": "tools/call",
            "params": {
                "name": "gate_save_reply_draft",
                "arguments": {
                    "task_id": "11111111-1111-1111-1111-111111111111",
                    "text": "Привет!",
                },
            },
        }
    )

    assert response.status_code == 403
    assert mcp_context.statements == []


@pytest.mark.anyio
async def test_temporary_read_bearer_cannot_send_messages(
    mcp_context: FakeMcpSession,
) -> None:
    response = await _post(
        {
            "jsonrpc": "2.0",
            "id": "send-blocked",
            "method": "tools/call",
            "params": {
                "name": "gate_send_approved_reply",
                "arguments": {
                    "draft_id": "44444444-4444-4444-4444-444444444444",
                    "confirmed": True,
                    "expected_account": "RU",
                    "expected_recipient_chat_id": "12345",
                },
            },
        }
    )

    assert response.status_code == 403
    assert mcp_context.statements == []


def test_owner_status_requires_a_complete_matching_source_revision() -> None:
    sha = "a1" * 20
    snapshot = {"commit": sha[:12]}
    for invalid in ("unknown", "", sha[:12], sha.upper(), sha + "\n", "b" * 40, "x" * 40):
        mcp_status._add_source_sha(snapshot, invalid)
        assert snapshot == {"commit": sha[:12]}
    mcp_status._add_source_sha(snapshot, sha)
    assert snapshot == {"commit": sha[:12], "source_sha": sha}
