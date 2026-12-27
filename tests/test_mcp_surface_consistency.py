"""Regression contract for every public projection of the Gate MCP surface."""

from __future__ import annotations

import ast
import inspect
import textwrap
from dataclasses import dataclass
from typing import Any, Literal

import pytest
from app.api import mcp_metadata_routes, mcp_routes, mcp_watch_voice_work
from app.api.mcp_schemas import MCP_TOOL_OUTPUT_SCHEMAS
from app.api.personal_command_mcp import PERSONAL_COMMAND_SCOPES
from app.api.personal_product_mcp import MCP_RESOURCE, PRODUCT_OWNER_SCOPE, PRODUCT_SCOPES
from app.core.config import Settings, get_settings
from app.personal_telegram.by_contract import BY_INPUTS
from app.personal_telegram.dialog_catalog import DIALOGS_TOOL
from app.personal_telegram.group_contract import GROUP_INPUTS
from app.personal_telegram.group_directory import GROUP_DIRECTORY_INPUTS
from app.personal_telegram.owner_media_contract import OWNER_MEDIA_INPUTS
from app.personal_telegram.ru_channels import CHANNEL_INPUTS
from app.personal_telegram.ru_group_attachment import ATTACHMENT_PART_TOOL, ATTACHMENT_TOOL
from app.personal_telegram.ru_history import HISTORY_TOOL, INBOX_TOOL
from app.personal_telegram.ru_text_contract import TEXT_INPUTS
from app.personal_telegram.rx_contract import RX_INPUTS
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from pydantic import SecretStr


@dataclass(frozen=True, slots=True)
class ToolContract:
    name: str
    scope: str
    metadata_bucket: Literal["read_only_tools", "write_tools", "send_tools"]
    descriptor_builder: str
    scope_is_read_only: bool = False


TOOL_CONTRACTS = (
    ToolContract(
        "gate_get_status",
        "gate:status:read",
        "read_only_tools",
        "_gate_status_tool",
        True,
    ),
    ToolContract(
        "gate_list_unanswered",
        "gate:inbox:read",
        "read_only_tools",
        "_gate_list_unanswered_tool",
        True,
    ),
    ToolContract(
        "gate_get_reply_context",
        "gate:inbox:read",
        "read_only_tools",
        "_gate_get_reply_context_tool",
        True,
    ),
    ToolContract(
        "gate_get_owner_reply_readiness",
        "gate:inbox:read",
        "read_only_tools",
        "_gate_owner_reply_readiness_tool",
        True,
    ),
    ToolContract(
        "gate_save_reply_draft",
        "gate:drafts:write",
        "write_tools",
        "_gate_save_reply_draft_tool",
    ),
    ToolContract(
        "gate_prepare_reply_document",
        "gate:drafts:write",
        "write_tools",
        "_gate_prepare_reply_document_tool",
    ),
    ToolContract(
        "gate_prepare_reply_media",
        "gate:drafts:write",
        "write_tools",
        "_gate_prepare_reply_media_tool",
    ),
    ToolContract(
        "gate_preview_reply_media",
        "gate:inbox:read",
        "read_only_tools",
        "_gate_preview_reply_media_tool",
        True,
    ),
    ToolContract(
        "gate_send_approved_reply",
        "gate:messages:send",
        "send_tools",
        "_gate_send_approved_reply_tool",
    ),
    ToolContract(
        "gate_send_approved_document",
        "gate:messages:send",
        "send_tools",
        "_gate_send_approved_document_tool",
    ),
    ToolContract(
        "gate_queue_approved_reply_sequence",
        "gate:messages:send",
        "send_tools",
        "_gate_queue_approved_reply_sequence_tool",
    ),
    ToolContract(
        "gate_stop_reply_sequence", "gate:messages:send", "send_tools",
        "_gate_stop_reply_sequence_tool",
    ),
    ToolContract(
        "gate_alpha_list_installations",
        "gate:status:read",
        "read_only_tools",
        "_gate_alpha_list_installations_tool",
        True,
    ),
    ToolContract(
        "gate_alpha_get_webhook_status",
        "gate:status:read",
        "read_only_tools",
        "_gate_alpha_get_webhook_status_tool",
        True,
    ),
    ToolContract(
        "gate_alpha_control_installation",
        "gate:agents:manage",
        "write_tools",
        "_gate_alpha_control_installation_tool",
    ),
    ToolContract(
        "gate_alpha_run_model_preflight",
        "gate:agents:manage",
        "write_tools",
        "_gate_alpha_run_model_preflight_tool",
    ),
    ToolContract(
        "gate_alpha_list_shadow_reviews",
        "gate:agents:manage",
        "read_only_tools",
        "_gate_alpha_list_shadow_reviews_tool",
    ),
    ToolContract(
        "gate_alpha_get_test_group_presence",
        "gate:agents:manage",
        "write_tools",
        "_gate_alpha_get_test_group_presence_tool",
    ),
    ToolContract(
        "gate_alpha_send_review",
        "gate:messages:send",
        "send_tools",
        "_gate_alpha_send_review_tool",
    ),
    # Replay proof is read-only: it never crosses the provider boundary.
    ToolContract(
        "gate_alpha_verify_review_replay",
        "gate:status:read",
        "read_only_tools",
        "_gate_alpha_verify_review_replay_tool",
        True,
    ),
    ToolContract(
        "gate_beta_export_space_checkpoint",
        "gate:agents:manage",
        "read_only_tools",
        "_gate_beta_export_space_checkpoint_tool",
    ),
    ToolContract(
        "gate_beta_get_provider_probe",
        "gate:agents:manage",
        "write_tools",
        "_gate_beta_get_provider_probe_tool",
    ),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_every_mcp_projection_matches_the_twenty_one_tool_contract() -> None:
    settings = Settings(
        _env_file=None,
        GATE_MCP_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://auth.gate.example",
        MCP_PUBLIC_RESOURCE_URL="https://gate.example/mcp",
        MCP_OAUTH_JWKS_URL="https://auth.gate.example/.well-known/jwks.json",
    )
    tools_response = await mcp_routes.mcp_endpoint(
        payload={"jsonrpc": "2.0", "id": "tools", "method": "tools/list"},
        authorization=None,
        settings=settings,
        session=None,  # type: ignore[arg-type] -- tools/list never opens a session
        telegram=None,  # type: ignore[arg-type] -- tools/list never sends
    )
    advertised_tools = tools_response["result"]["tools"]
    expected_names = [contract.name for contract in TOOL_CONTRACTS]
    expected_scopes = {contract.name: contract.scope for contract in TOOL_CONTRACTS}

    assert len(TOOL_CONTRACTS) == 22
    assert [tool["name"] for tool in advertised_tools] == expected_names
    assert mcp_routes.MCP_TOOL_NAMES == expected_names
    expected_legacy_core = [
        name
        for name in expected_names
        if name
        not in {
            "gate_stop_reply_sequence",
            "gate_get_owner_reply_readiness",
            "gate_prepare_reply_media",
            "gate_preview_reply_media",
        }
    ]
    assert len(expected_legacy_core) == 18
    assert mcp_routes.MCP_LEGACY_STATUS_TOOL_NAMES == expected_legacy_core
    # The opt-in tools are callable by name but absent from the default catalog.
    assert mcp_routes.MCP_TOOL_SCOPES == expected_scopes | {
        "gate_watch_voice_submit": "gate:agents:manage",
        "gate_owner_api_task": "gate:agents:manage",
        "gate_owner_bonus_sync": "gate:agents:manage",
        "gate_emoji_catalog": "gate:personal:owner",
        "gate_emoji_bind": "gate:personal:owner",
    }
    assert set(MCP_TOOL_OUTPUT_SCHEMAS) == set(expected_names)

    descriptors_by_name = {tool["name"]: tool for tool in advertised_tools}
    for contract in TOOL_CONTRACTS:
        descriptor = descriptors_by_name[contract.name]
        builder = getattr(mcp_routes, contract.descriptor_builder)
        assert builder(settings) == descriptor
        assert isinstance(descriptor.get("inputSchema"), dict)
        assert descriptor["outputSchema"] == MCP_TOOL_OUTPUT_SCHEMAS[contract.name]
        Draft202012Validator.check_schema(descriptor["inputSchema"])
        Draft202012Validator.check_schema(descriptor["outputSchema"])
        security = [{"type": "oauth2", "scopes": [contract.scope]}]
        assert descriptor["securitySchemes"] == security
        assert descriptor["_meta"]["securitySchemes"] == security

    endpoint_tree = ast.parse(textwrap.dedent(inspect.getsource(mcp_routes.mcp_endpoint)))
    direct = _handled_tool_names(endpoint_tree)
    registered = set(mcp_routes.CORE_TOOLS)
    assert registered == set(expected_names)
    assert direct.isdisjoint(registered)
    assert direct | registered == set(expected_names) | {
        "gate_watch_voice_submit", "gate_owner_api_task", "gate_owner_bonus_sync",
    }
    status = mcp_routes.STATUS_TOOLS["gate_get_status"].handler
    status_tree = ast.parse(textwrap.dedent(inspect.getsource(status)))
    assert _status_uses_legacy_core_tool_names(status_tree)

    metadata = mcp_metadata_routes._mcp_metadata(settings=settings)
    for bucket in ("read_only_tools", "write_tools", "send_tools"):
        assert metadata[bucket] == [
            contract.name for contract in TOOL_CONTRACTS if contract.metadata_bucket == bucket
        ]
    assert mcp_metadata_routes.MCP_RESOURCE_SCOPES == list(
        dict.fromkeys(contract.scope for contract in TOOL_CONTRACTS)
    )
    assert mcp_metadata_routes.MCP_READ_ONLY_SCOPES == list(
        dict.fromkeys(contract.scope for contract in TOOL_CONTRACTS if contract.scope_is_read_only)
    )


@pytest.mark.anyio
async def test_watch_submit_is_an_opt_in_oauth_write_tool() -> None:
    settings = Settings(
        _env_file=None,
        GATE_MCP_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://auth.gate.example",
        MCP_PUBLIC_RESOURCE_URL="https://gate.example/mcp",
        MCP_OAUTH_JWKS_URL="https://auth.gate.example/.well-known/jwks.json",
    ).model_copy(update={
        "gate_watch_voice_work_mcp_enabled": True,
        "gate_watch_voice_data_gate_approved": True,
        "gate_watch_voice_workspace_key": "mark-personal",
        "gate_workspace_id": "mark-personal",
        "dropbox_call_account_id": "owner-dropbox",
        "gate_watch_voice_work_owner_subject": SecretStr("owner-oauth"),
    })
    response = await mcp_routes.mcp_endpoint(
        payload={"jsonrpc": "2.0", "id": "tools", "method": "tools/list"},
        authorization=None,
        settings=settings,
        session=None,  # type: ignore[arg-type]
        telegram=None,  # type: ignore[arg-type]
    )
    name = "gate_watch_voice_submit"
    advertised = [tool for tool in response["result"]["tools"] if tool["name"] == name]
    assert advertised == mcp_watch_voice_work.work_submit_tool(settings)
    (descriptor,) = advertised
    assert descriptor["securitySchemes"] == [{"type": "oauth2", "scopes": ["gate:agents:manage"]}]
    assert descriptor["annotations"]["readOnlyHint"] is False
    Draft202012Validator.check_schema(descriptor["inputSchema"])
    Draft202012Validator.check_schema(descriptor["outputSchema"])

    metadata = mcp_metadata_routes._mcp_metadata(settings=settings)
    assert name in metadata["write_tools"]
    assert name not in metadata["read_only_tools"] and name not in metadata["send_tools"]


PERSONAL_FAMILIES = {
    "gate_personal_by_tools_enabled": set(BY_INPUTS),
    "gate_personal_group_tools_enabled": set(GROUP_INPUTS),
    "gate_personal_dialog_catalog_enabled": {DIALOGS_TOOL, *GROUP_DIRECTORY_INPUTS},
    "gate_personal_ru_history_enabled": {
        HISTORY_TOOL, INBOX_TOOL, ATTACHMENT_TOOL, ATTACHMENT_PART_TOOL, *CHANNEL_INPUTS,
    },
    "gate_personal_ru_text_enabled": set(TEXT_INPUTS),
    "gate_personal_owner_media_tools_enabled": set(OWNER_MEDIA_INPUTS),
}
PERSONAL_CARD_TOOLS = {
    "gate_saved_media_view_chunk", "gate_rx_media_view_chunk", "gate_owner_media_view_chunk",
}
PERSONAL_WRITE_TOOLS = {
    "gate_personal_by_prepare", "gate_personal_group_prepare", "gate_personal_ru_text_prepare",
    "gate_personal_ru_forward_prepare", "gate_personal_rx_prepare",
    "gate_personal_owner_media_prepare", "gate_personal_command_prepare",
    "gate_personal_ru_document_prepare", "gate_personal_ru_video_prepare",
    "gate_personal_command_execute", "gate_personal_command_cancel",
}
PERSONAL_SEND_TOOLS = {
    "gate_personal_send_hello_world", "gate_personal_by_execute", "gate_personal_group_execute",
    "gate_personal_ru_text_execute", "gate_personal_rx_execute",
    "gate_personal_owner_media_execute",
    "gate_personal_ru_document_execute", "gate_personal_ru_video_execute",
}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode, disabled",
    [
        ("ordinary", ()),
        ("ordinary-no-send", ()),
        ("temporary-bearer", ()),
        ("legacy-commands", ()),
        ("personal", ()),
        ("personal-and-legacy", ()),
        ("personal-without-bridge", ()),
        *[pytest.param("personal", (flag,), id=f"without-{flag}") for flag in PERSONAL_FAMILIES],
        ("personal", tuple(PERSONAL_FAMILIES)),
    ],
)
async def test_http_diagnostics_match_the_advertised_user_and_card_tools(
    mode: str, disabled: tuple[str, ...],
) -> None:
    personal = mode.startswith("personal")
    legacy = mode in {"legacy-commands", "personal-and-legacy"}
    bearer = mode == "temporary-bearer"
    product_enabled = personal and mode != "personal-without-bridge"
    settings = Settings(
        _env_file=None,
        GATE_MCP_ENABLED=True,
        GATE_ENV="production" if personal else "development",
        GATE_SEND_ENABLED=mode != "ordinary-no-send",
        MCP_AUTH_MODE="temporary_bearer" if bearer else "oauth",
        MCP_AUTHORIZATION_SERVER="https://auth.gate.example",
        MCP_PUBLIC_RESOURCE_URL=MCP_RESOURCE if personal else "https://gate.example/mcp",
        MCP_OAUTH_JWKS_URL="https://auth.gate.example/.well-known/jwks.json",
        MCP_READ_BEARER_TOKEN="synthetic-catalog-token",
        MCP_READ_WORKSPACE_ID="synthetic-workspace",
        MCP_READ_ACCOUNT_IDS="22222222-2222-2222-2222-222222222222",
        MCP_READ_PROJECT_IDS="33333333-3333-3333-3333-333333333333",
        GATE_PERSONAL_COMMAND_TOOLS_ENABLED=legacy,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("x" * 43 if product_enabled else ""),
    ).model_copy(update={flag: flag not in disabled for flag in PERSONAL_FAMILIES})
    app = FastAPI()
    app.include_router(mcp_metadata_routes.router)
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[mcp_routes.get_db_session] = object
    app.dependency_overrides[mcp_routes.get_telegram_client] = object

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://gate.example",
        headers={"Authorization": "Bearer synthetic-catalog-token"} if bearer else {},
    ) as client:
        response = await client.post("/mcp", json={"id": 1, "method": "tools/list"})
        assert response.status_code == 200
        advertised = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        debug_response = await client.get("/mcp/metadata")
        assert debug_response.status_code == 200
        debug = debug_response.json()
        discovery = []
        for path in (
            "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp",
        ):
            metadata_response = await client.get(path)
            assert metadata_response.status_code == 200
            discovery.append(metadata_response.json())

        if product_enabled and not disabled:
            for uri in (
                "ui://gate-m/saved-media.html",
                "ui://gate-m/rx-media.html",
                "ui://gate-m/owner-media.html",
                "ui://gate-m/owner-media-v2.html",
                "ui://gate-m/owner-media-v3.html",
                "ui://gate-m/owner-media-v4.html",
            ):
                result = await client.post(
                    "/mcp", json={"id": 2, "method": "resources/read", "params": {"uri": uri}},
                )
                (card,) = result.json()["result"]["contents"]
                assert card["uri"] == uri
                assert card["mimeType"] == "text/html;profile=mcp-app"

    expected_product = set()
    if product_enabled:
        expected_product.update(PRODUCT_SCOPES, RX_INPUTS, {"gate_saved_media_view_chunk"})
        for flag, names in PERSONAL_FAMILIES.items():
            if flag not in disabled:
                expected_product.update(names)
    expected_legacy = set(PERSONAL_COMMAND_SCOPES) if legacy else set()
    assert set(advertised) == set(mcp_routes.MCP_TOOL_NAMES) | expected_product | expected_legacy
    card_tools = {
        name for name, tool in advertised.items()
        if tool.get("_meta", {}).get("ui", {}).get("visibility") == ["app"]
    }
    assert card_tools == expected_product & PERSONAL_CARD_TOOLS
    personal_user_tools = (expected_product | expected_legacy) - card_tools
    expected_buckets = {
        bucket: {tool.name for tool in TOOL_CONTRACTS if tool.metadata_bucket == f"{bucket}_tools"}
        for bucket in ("read_only", "write", "send")
    }
    expected_buckets["write"].update(personal_user_tools & PERSONAL_WRITE_TOOLS)
    expected_buckets["send"].update(personal_user_tools & PERSONAL_SEND_TOOLS)
    expected_buckets["read_only"].update(
        personal_user_tools - PERSONAL_WRITE_TOOLS - PERSONAL_SEND_TOOLS,
    )
    expected_buckets["app_only"] = card_tools

    for name in expected_product:
        descriptor = advertised[name]
        assert descriptor["securitySchemes"] == [
            {"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]},
        ]
        assert descriptor["annotations"]["readOnlyHint"] == (name not in PERSONAL_SEND_TOOLS)
        if name in PERSONAL_WRITE_TOOLS:
            assert descriptor["annotations"]["idempotentHint"] is False
        Draft202012Validator.check_schema(descriptor["inputSchema"])
    for name in expected_legacy:
        assert advertised[name]["securitySchemes"] == [
            {"type": "oauth2", "scopes": [PERSONAL_COMMAND_SCOPES[name]]},
        ]
    assert ("securitySchemes" in advertised["gate_get_status"]) is not bearer

    expected_scopes = list(mcp_metadata_routes.MCP_RESOURCE_SCOPES)
    if legacy:
        expected_scopes += list(dict.fromkeys(PERSONAL_COMMAND_SCOPES.values()))
    if product_enabled:
        expected_scopes.append(PRODUCT_OWNER_SCOPE)
    assert debug["auth"]["scopes_supported"] == expected_scopes
    _assert_personal_diagnostics(debug["personal_commands"], personal_user_tools, product_enabled)
    # Sorting catches duplicates without requiring a diagnostic display order.
    for bucket, names in expected_buckets.items():
        assert sorted(debug["tools"].get(bucket, [])) == sorted(names), bucket
    for metadata in discovery:
        assert metadata["scopes_supported"] == expected_scopes
        assert metadata["mcp"]["send_tools_enabled"] == settings.gate_send_enabled
        for bucket, names in expected_buckets.items():
            assert sorted(metadata["mcp"].get(f"{bucket}_tools", [])) == sorted(names), bucket
        _assert_personal_diagnostics(
            metadata["mcp"]["personal_commands"], personal_user_tools, product_enabled,
        )


def _assert_personal_diagnostics(
    metadata: dict[str, Any], names: set[str], product_enabled: bool,
) -> None:
    assert metadata["enabled"] == bool(names)
    assert sorted(metadata["tools"]) == sorted(names)
    assert metadata["runtime_connected"] is (None if product_enabled else False)
    assert metadata["execute_semantics"] == (
        "durable_queue_with_automatic_worker" if product_enabled else "durable_queue_only"
    )


def _handled_tool_names(endpoint_tree: ast.AST) -> set[str]:
    handled: set[str] = set()
    for node in ast.walk(endpoint_tree):
        if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
            continue
        comparison = node.test
        if (
            not isinstance(comparison.left, ast.Name)
            or comparison.left.id != "tool_name"
            or len(comparison.ops) != 1
            or not isinstance(comparison.ops[0], ast.Eq)
            or len(comparison.comparators) != 1
        ):
            continue
        comparator = comparison.comparators[0]
        if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
            name = comparator.value
        elif isinstance(comparator, ast.Name) and comparator.id == "WATCH_WORK_TOOL_NAME":
            name = mcp_routes.WATCH_WORK_TOOL_NAME
        elif (
            isinstance(comparator, ast.Attribute)
            and isinstance(comparator.value, ast.Name)
            and comparator.value.id in {"owner_tasks", "owner_bonus"}
            and comparator.attr == "NAME"
        ):
            name = getattr(mcp_routes, comparator.value.id).NAME
        else:
            continue
        assert any(
            isinstance(descendant, ast.Return)
            for statement in node.body
            for descendant in ast.walk(statement)
        )
        handled.add(name)
    return handled


def _status_uses_legacy_core_tool_names(endpoint_tree: ast.AST) -> bool:
    for node in ast.walk(endpoint_tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "build_status_snapshot":
            continue
        for keyword in node.keywords:
            if (
                keyword.arg == "tool_names"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "MCP_LEGACY_STATUS_TOOL_NAMES"
            ):
                return True
    return False
