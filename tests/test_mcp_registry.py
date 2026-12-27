"""One status handler, unchanged authorization and isolated descriptors."""

from dataclasses import FrozenInstanceError, replace
from unittest.mock import AsyncMock

import pytest
from app.api import mcp_metadata_routes, mcp_routes
from app.api.mcp_registry import include_scopes, registry
from app.core.config import Settings
from app.core.mcp_oauth import McpOAuthError
from app.core.mcp_security import AccessScope, Principal


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        GATE_MCP_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://fixture.invalid",
        MCP_PUBLIC_RESOURCE_URL="https://fixture.invalid/mcp",
        MCP_OAUTH_JWKS_URL="https://fixture.invalid/jwks",
    )


@pytest.fixture
def status():
    return mcp_routes.STATUS_TOOLS["gate_get_status"]


def test_reject_invalid_registration(status):
    with pytest.raises(ValueError, match="Duplicate"):
        registry(status, status)
    with pytest.raises(ValueError, match="Duplicate"):
        include_scopes({status.name: "unrelated"}, registry(status))
    for handler in (None, lambda _: None):
        with pytest.raises(ValueError, match="handler"):
            replace(status, handler=handler)
    for scopes in ((), ("",), ("scope", "other")):
        with pytest.raises(ValueError, match="scope"):
            replace(status, scopes=scopes)


def test_nested_metadata_cannot_mutate_registration(status, settings):
    with pytest.raises(FrozenInstanceError):
        status.version = 2
    with pytest.raises(TypeError):
        mcp_routes.STATUS_TOOLS[status.name] = status
    with pytest.raises(TypeError):
        status.input_schema["properties"]["untrusted"] = {}
    first = mcp_routes._gate_status_tool(settings)
    second = mcp_routes.mcp_tool_catalog(settings)[0]
    assert first == second
    first["annotations"].clear()
    first["inputSchema"]["properties"]["untrusted"] = {}
    first["outputSchema"]["properties"].clear()
    first["securitySchemes"][0]["scopes"].clear()
    assert mcp_routes._gate_status_tool(settings) == second


def test_synthetic_family_projection_in_diagnostics(status, settings, monkeypatch):
    # This fixture is never present in app startup registration.
    fixture = replace(status, name="fixture_read", resource_uri="ui://fixture/card")
    monkeypatch.setattr(mcp_routes, "STATUS_TOOLS", registry(status, fixture))
    monkeypatch.setitem(mcp_routes.MCP_TOOL_SCOPES, fixture.name, fixture.scopes[0])
    catalog = mcp_routes.mcp_tool_catalog(settings)
    assert [row["name"] for row in catalog[:2]] == [status.name, fixture.name]
    assert catalog[1]["_meta"]["ui"]["resourceUri"] == fixture.resource_uri
    assert catalog[1]["_meta"]["securitySchemes"] == catalog[0]["securitySchemes"]
    metadata = mcp_metadata_routes._mcp_metadata(settings=settings)
    assert metadata["read_only_tools"][:2] == [status.name, fixture.name]
    assert fixture.name not in mcp_routes.MCP_LEGACY_STATUS_TOOL_NAMES


@pytest.mark.anyio
@pytest.mark.parametrize("authorized,enabled", [(False, True), (True, False), (True, True)])
async def test_hidden_direct_call_checks_scope_then_dispatches_once(
    settings,
    status,
    monkeypatch,
    authorized,
    enabled,
):
    principal = Principal(
        "fixture",
        "oauth2",
        frozenset(status.scopes),
        AccessScope("fixture", frozenset(), frozenset()),
    )
    session = object()
    auth = AsyncMock(return_value=principal)
    if not authorized:
        auth.side_effect = McpOAuthError(error="invalid_token", description="fixture")
    monkeypatch.setattr(mcp_routes, "_require_mcp_principal", auth)
    snapshot = AsyncMock(return_value=({"ok": True}, {}))
    monkeypatch.setattr(mcp_routes, "build_status_snapshot", snapshot)
    monkeypatch.setattr(mcp_routes, "format_status_text", lambda *_: "fixture")
    hidden = replace(status, visibility=lambda _: False, enabled=lambda _: enabled)
    monkeypatch.setattr(mcp_routes, "STATUS_TOOLS", registry(hidden))
    assert all(tool["name"] != status.name for tool in mcp_routes.mcp_tool_catalog(settings))
    response = await mcp_routes.mcp_endpoint(
        payload={
            "jsonrpc": "2.0",
            "method": "tools/call",
            "id": 9,
            "params": {"name": status.name},
        },
        authorization="Bearer fixture",
        settings=settings,
        session=session,
        telegram=None,
    )
    auth.assert_awaited_once_with(
        authorization="Bearer fixture",
        settings=settings,
        required_scope="gate:status:read",
        session=session,
    )
    assert response["id"] == 9
    if not authorized:
        snapshot.assert_not_awaited()
        assert response["result"]["isError"]
    elif not enabled:
        snapshot.assert_not_awaited()
        assert response["error"]["code"] == -32601
    else:
        snapshot.assert_awaited_once_with(
            settings=settings,
            session=session,
            principal=principal,
            protocol_version=mcp_routes.MCP_PROTOCOL_VERSION,
            tool_names=mcp_routes.MCP_LEGACY_STATUS_TOOL_NAMES,
            include_call_receipts=False,
        )
        assert response["result"]["structuredContent"] == {"ok": True}


def test_core_families_register_once_in_stable_order(settings):
    specs = mcp_routes.CORE_TOOLS
    assert len(specs) == 22
    assert list(specs) == mcp_routes.MCP_TOOL_NAMES
    assert len(mcp_routes.MCP_LEGACY_STATUS_TOOL_NAMES) == 18
    assert len(mcp_routes.AGENT_TOOLS) == 10
    for name, spec in specs.items():
        assert spec.scopes == (mcp_routes.MCP_TOOL_SCOPES[name],)
        descriptor = mcp_routes._registered_tool(settings, spec)
        assert descriptor["securitySchemes"][0]["scopes"] == list(spec.scopes)
        if name in mcp_routes.AGENT_TOOLS:
            assert getattr(mcp_routes, f"_{name}_tool")(settings) == descriptor


@pytest.mark.anyio
@pytest.mark.parametrize("name", tuple(mcp_routes.AGENT_TOOLS))
@pytest.mark.parametrize("authorized", (False, True))
async def test_agent_dispatch_is_scoped_and_single(settings, name, authorized, monkeypatch):
    spec = mcp_routes.AGENT_TOOLS[name]
    handler = AsyncMock(return_value={"id": 9, "result": {"ok": True}})
    # Intercept the service call before any possible provider action.
    service = name.removeprefix("gate_").replace("run_model_preflight", "model_preflight")
    monkeypatch.setattr(mcp_routes, f"_{service}_tool_result", handler)
    principal = Principal(
        "fixture", "oauth2", frozenset(spec.scopes),
        AccessScope("fixture", frozenset(), frozenset())
    )
    auth = AsyncMock(return_value=principal)
    if not authorized:
        auth.side_effect = McpOAuthError(error="invalid_token", description="fixture")
    monkeypatch.setattr(mcp_routes, "_require_mcp_principal", auth)
    session = object()
    request = object()
    response = await mcp_routes.mcp_endpoint(
        payload={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                 "params": {"name": name, "arguments": {"opaque": "fixture"}}},
        request=request,
        authorization="Bearer fixture",
        settings=settings,
        session=session,
        telegram=None,
    )
    auth.assert_awaited_once_with(
        authorization="Bearer fixture", settings=settings, required_scope=spec.scopes[0],
        session=session,
    )
    if not authorized:
        handler.assert_not_awaited()
        assert response["result"]["isError"]
        return
    handler.assert_awaited_once()
    actual = handler.await_args.kwargs
    assert actual["principal"] is principal and actual["session"] is session
    if name != "gate_alpha_list_installations":
        assert actual["arguments"] == {"opaque": "fixture"}
    if name == "gate_alpha_send_review":
        assert actual["request"] is request
    assert response == handler.return_value
