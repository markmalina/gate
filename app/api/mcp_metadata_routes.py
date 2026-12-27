"""MCP protected-resource metadata and provider-neutral OAuth discovery."""

from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api import acceptance_entry
from app.api.communication_feed_mcp import (
    router as communication_feed_router,
)
from app.api.mcp_routes import MCP_TOOL_SCOPES, mcp_tool_catalog
from app.api.personal_command_mcp import PERSONAL_COMMAND_SCOPES
from app.api.personal_product_mcp import (
    DIALOG_EXECUTE_RESULTS,
    PRODUCT_OWNER_SCOPE,
    PRODUCT_READ_SCOPES,
    SEND_TOOL,
    product_available,
)
from app.core.config import Settings, get_settings
from app.personal_telegram.by_contract import BY_PREPARE
from app.personal_telegram.group_contract import GROUP_PREPARE
from app.personal_telegram.owner_media_contract import OWNER_MEDIA_PREPARE
from app.personal_telegram.ru_text_contract import (
    DOCUMENT_PREPARE,
    FORWARD_PREPARE,
    TEXT_PREPARE,
    VIDEO_PREPARE,
)
from app.personal_telegram.rx_contract import RX_PREPARE

router = APIRouter()
router.include_router(communication_feed_router)
settings_dependency = Depends(get_settings)

JsonObject = dict[str, Any]

MCP_RESOURCE_SCOPES = [
    "gate:status:read",
    "gate:inbox:read",
    "gate:drafts:write",
    "gate:messages:send",
    "gate:agents:manage",
]

MCP_READ_ONLY_SCOPES = [
    "gate:status:read",
    "gate:inbox:read",
]

# Personal prepare commands create drafts but have readOnlyHint for MCP clients.
_DRAFT_PREPARATION_TOOLS = {
    BY_PREPARE, GROUP_PREPARE, OWNER_MEDIA_PREPARE, RX_PREPARE, TEXT_PREPARE, FORWARD_PREPARE,
    DOCUMENT_PREPARE,
    VIDEO_PREPARE,
}


@router.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_metadata(
    request: Request,
    settings: Settings = settings_dependency,
) -> JsonObject:
    """Return OAuth protected-resource metadata for the Gate MCP resource."""

    resource = _mcp_resource(request=request, settings=settings)
    return {
        "resource": resource,
        "authorization_servers": _authorization_servers(settings),
        "scopes_supported": _resource_scopes(settings),
        "bearer_methods_supported": ["header"],
        "resource_documentation": f"{_resource_origin(resource)}/docs",
        "mcp": _mcp_metadata(settings=settings),
    }


@router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource_mcp_metadata(
    request: Request,
    settings: Settings = settings_dependency,
) -> JsonObject:
    """Return the canonical metadata document used by ChatGPT OAuth discovery."""

    resource = _mcp_resource(request=request, settings=settings)
    return {
        "resource": resource,
        "authorization_servers": _authorization_servers(settings),
        "scopes_supported": _resource_scopes(settings),
        "bearer_methods_supported": ["header"],
        "mcp": _mcp_metadata(settings=settings),
    }


@router.get("/mcp/metadata")
async def mcp_metadata(
    request: Request,
    settings: Settings = settings_dependency,
) -> JsonObject:
    """Return a human/debug-friendly MCP metadata snapshot."""

    resource = _mcp_resource(request=request, settings=settings)
    tools, personal_commands = _tool_diagnostics(settings)
    return {
        "service": "gate",
        "resource": resource,
        "commit": _commit(settings),
        "reply_formats": _reply_formats(settings),
        "auth": {
            "type": "temporary_bearer_or_oauth2.1",
            "mode": settings.mcp_auth_mode,
            "enabled": settings.gate_mcp_enabled,
            "enforced": settings.gate_mcp_enabled,
            "status": _auth_status(settings),
            "protected_resource_metadata": (
                f"{_resource_origin(resource)}/.well-known/oauth-protected-resource/mcp"
            ),
            "authorization_servers": _authorization_servers(settings),
            "scopes_supported": _resource_scopes(settings),
            "current_read_only_scopes": MCP_READ_ONLY_SCOPES
            + (
                ["gate:personal:jobs:read"]
                if settings.gate_personal_command_tools_enabled or product_available(settings)
                else []
            )
            + (PRODUCT_READ_SCOPES if product_available(settings) else []),
        },
        "tools": {**tools, "send_requires_explicit_confirmation": True},
        "personal_commands": personal_commands,
    }


def _mcp_metadata(*, settings: Settings) -> JsonObject:
    tools, personal_commands = _tool_diagnostics(settings)
    return {
        "service": "gate",
        "endpoint": "/mcp",
        "protocol_version": "2025-06-18",
        "commit": _commit(settings),
        "reply_formats": _reply_formats(settings),
        "enabled": settings.gate_mcp_enabled,
        "auth_mode": settings.mcp_auth_mode,
        "auth_enforced": settings.gate_mcp_enabled,
        "auth_status": _auth_status(settings),
        **{f"{bucket}_tools": names for bucket, names in tools.items()},
        "write_tools_enabled": True,
        "send_tools_enabled": settings.gate_send_enabled,
        "send_requires_explicit_confirmation": True,
        "personal_commands": personal_commands,
    }


def _resource_scopes(settings: Settings) -> list[str]:
    personal = list(dict.fromkeys(PERSONAL_COMMAND_SCOPES.values()))
    stage_scopes = personal if settings.gate_personal_command_tools_enabled else []
    product_scopes = [PRODUCT_OWNER_SCOPE] if product_available(settings) else []
    return list(dict.fromkeys(MCP_RESOURCE_SCOPES + stage_scopes + product_scopes))


def _tool_diagnostics(settings: Settings) -> tuple[dict[str, list[str]], JsonObject]:
    tools: dict[str, list[str]] = {"read_only": [], "write": [], "send": [], "app_only": []}
    personal_tools: list[str] = []
    for descriptor in mcp_tool_catalog(settings):
        name = descriptor["name"]
        if descriptor.get("_meta", {}).get("ui", {}).get("visibility") == ["app"]:
            tools["app_only"].append(name)
            continue
        scope = MCP_TOOL_SCOPES.get(name)
        # The Business preview has its own multi-scope authorization path.
        if scope is None and name != acceptance_entry.NAME:
            personal_tools.append(name)
        if scope == "gate:messages:send" or name == SEND_TOOL or name in DIALOG_EXECUTE_RESULTS:
            tools["send"].append(name)
        elif (
            name in _DRAFT_PREPARATION_TOOLS
            # Preserve the diagnostic category of the gated provider probe.
            or name == "gate_beta_get_provider_probe"
            or not descriptor["annotations"]["readOnlyHint"]
        ):
            tools["write"].append(name)
        else:
            tools["read_only"].append(name)

    product_enabled = product_available(settings)
    return tools, {
        "enabled": bool(personal_tools),
        "tools": personal_tools,
        "runtime_connected": None if product_enabled else False,
        "execute_semantics": (
            "durable_queue_with_automatic_worker" if product_enabled else "durable_queue_only"
        ),
    }


def _reply_formats(settings: Settings) -> JsonObject:
    return {
        "text_modes": ["plain", "markdown", "rich"],
        "legacy_omission": "literal",
        "media": {
            "schema_version": "gate.rich.v2",
            "modes": ["photo", "album", "rich_photo", "rich_slideshow", "rich_collage"],
            "upload": "structured_base64",
            "preview": "actual_images",
            "max_file_bytes": 8388608,
            "max_package_bytes": 25165824,
            "max_items": 10,
            "retention_hours": 24,
        },
        "rich": {
            "schema_version": "gate.rich.v1",
            "converter_version": "gate.telegram-rich.v1",
            "runtime_enabled": settings.gate_rich_send_enabled,
            "explicit_opt_in": True,
            "single_message_only": True,
            "series_supported": False,
            "captions_supported": False,
            "provider_capability": "requires_live_business_user_support",
            "visual_capability": "requires_client_verification",
        },
    }

def _auth_status(settings: Settings) -> str:
    if not settings.gate_mcp_enabled:
        return "disabled_by_default"
    if settings.mcp_auth_mode == "oauth":
        if all(
            (
                settings.mcp_authorization_server,
                settings.mcp_public_resource_url,
                settings.mcp_oauth_jwks_url,
            )
        ):
            return "oauth_token_validation_configured"
        return "oauth_configuration_incomplete"
    return "temporary_bearer_enforced"


def _authorization_servers(settings: Settings) -> list[str]:
    issuer = settings.mcp_authorization_server.strip()
    return [issuer] if issuer else []


def _mcp_resource(*, request: Request, settings: Settings) -> str:
    configured = settings.mcp_public_resource_url.strip().rstrip("/")
    if configured:
        return configured
    return f"{_public_origin(request)}/mcp"


def _resource_origin(resource: str) -> str:
    return resource.removesuffix("/mcp")


def _commit(settings: Settings) -> str:
    return settings.deployment_sha[:12] if settings.deployment_sha != "unknown" else "unknown"


def _public_origin(request: Request) -> str:
    forwarded_proto = request.headers.get("x-forwarded-proto")
    forwarded_host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if forwarded_proto and forwarded_host:
        return f"{forwarded_proto}://{forwarded_host}".rstrip("/")
    return str(request.base_url).rstrip("/")
