# ruff: noqa
"""MCP protected-resource metadata and provider-neutral OAuth discovery."""

from typing import Any

from fastapi import APIRouter, Depends, Request

from app.api.communication_feed_mcp import (
    FEED_REPLY_CONTEXT_OUTPUT_SCHEMA,
    router as communication_feed_router,
)
from app.api.mcp_schemas import MCP_TOOL_OUTPUT_SCHEMAS
from app.api.mcp_watch_voice_work import TOOL_NAME as WATCH_WORK_TOOL_NAME, work_submit_available
from app.api.personal_command_mcp import PERSONAL_COMMAND_SCOPES
from app.personal_telegram.by_contract import BY_INPUTS
from app.personal_telegram.dialog_catalog import DIALOGS_TOOL
from app.personal_telegram.ru_channels import CHANNEL_INPUTS
from app.personal_telegram.ru_history import HISTORY_TOOL, INBOX_TOOL
from app.personal_telegram.ru_text_contract import TEXT_INPUTS
from app.personal_telegram.group_contract import GROUP_INPUTS
from app.personal_telegram.group_directory import GROUP_DIRECTORY_INPUTS
from app.personal_telegram.owner_media_contract import OWNER_MEDIA_CHUNK, OWNER_MEDIA_INPUTS
from app.personal_telegram.rx_contract import RX_CHUNK, RX_INPUTS
from app.api.personal_product_mcp import (
    PRODUCT_OWNER_SCOPE,
    PRODUCT_READ_SCOPES,
    PRODUCT_READ_TOOLS,
    PRODUCT_SCOPES,
    RESULT_TOOL,
    SEND_TOOL,
    product_available,
)
from app.core.config import Settings, get_settings

MCP_TOOL_OUTPUT_SCHEMAS["gate_get_reply_context"] = FEED_REPLY_CONTEXT_OUTPUT_SCHEMA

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
            "current_read_only_scopes": MCP_READ_ONLY_SCOPES + (
                ["gate:personal:jobs:read"]
                if settings.gate_personal_command_tools_enabled or product_available(settings) else []
            ) + (PRODUCT_READ_SCOPES if product_available(settings) else []),
        },
        "tools": {
            "read_only": [
                *([RESULT_TOOL, *PRODUCT_READ_TOOLS] if product_available(settings) else []),
                "gate_get_status",
                "gate_list_unanswered",
                "gate_get_reply_context",
                "gate_get_owner_reply_readiness",
                "gate_preview_reply_media",
                "gate_alpha_list_installations",
                "gate_alpha_get_webhook_status",
                "gate_alpha_list_shadow_reviews",
                "gate_alpha_verify_review_replay",
                "gate_beta_export_space_checkpoint",
            ],
            "write": [
                *([WATCH_WORK_TOOL_NAME] if work_submit_available(settings) else []),
                "gate_save_reply_draft",
                "gate_prepare_reply_document",
                "gate_prepare_reply_media",
                "gate_alpha_control_installation",
                "gate_alpha_run_model_preflight",
                "gate_alpha_get_test_group_presence",
                "gate_beta_get_provider_probe",
            ],
            "send": [
                *([SEND_TOOL] if product_available(settings) else []),
                "gate_send_approved_reply",
                "gate_send_approved_document",
                "gate_queue_approved_reply_sequence",
                "gate_alpha_send_review",
            ],
            "send_requires_explicit_confirmation": True,
        },
        "personal_commands": _personal_commands(settings),
    }


def _mcp_metadata(*, settings: Settings) -> JsonObject:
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
        "read_only_tools": [
            *([RESULT_TOOL, *PRODUCT_READ_TOOLS] if product_available(settings) else []),
            "gate_get_status",
            "gate_list_unanswered",
            "gate_get_reply_context",
            "gate_get_owner_reply_readiness",
            "gate_preview_reply_media",
            "gate_alpha_list_installations",
            "gate_alpha_get_webhook_status",
            "gate_alpha_list_shadow_reviews",
            "gate_alpha_verify_review_replay",
            "gate_beta_export_space_checkpoint",
        ],
        "write_tools_enabled": True,
        "write_tools": [
            *([WATCH_WORK_TOOL_NAME] if work_submit_available(settings) else []),
            "gate_save_reply_draft",
            "gate_prepare_reply_document",
            "gate_prepare_reply_media",
            "gate_alpha_control_installation",
            "gate_alpha_run_model_preflight",
            "gate_alpha_get_test_group_presence",
            "gate_beta_get_provider_probe",
        ],
        "send_tools_enabled": settings.gate_send_enabled,
        "send_tools": [
            *([SEND_TOOL] if product_available(settings) else []),
            "gate_send_approved_reply",
            "gate_send_approved_document",
            "gate_queue_approved_reply_sequence",
            "gate_alpha_send_review",
        ],
        "send_requires_explicit_confirmation": True,
        "personal_commands": _personal_commands(settings),
    }


def _resource_scopes(settings: Settings) -> list[str]:
    personal = list(dict.fromkeys(PERSONAL_COMMAND_SCOPES.values()))
    stage_scopes = personal if settings.gate_personal_command_tools_enabled else []
    product_scopes = [PRODUCT_OWNER_SCOPE] if product_available(settings) else []
    return list(dict.fromkeys(MCP_RESOURCE_SCOPES + stage_scopes + product_scopes))


def _personal_commands(settings: Settings) -> JsonObject:
    if product_available(settings):
        return {
            "enabled": True,
            "tools": [
                *PRODUCT_SCOPES, *(name for name in RX_INPUTS if name != RX_CHUNK),
                *(BY_INPUTS if settings.gate_personal_by_tools_enabled else ()),
                *(GROUP_INPUTS if settings.gate_personal_group_tools_enabled else ()),
                *([DIALOGS_TOOL] if settings.gate_personal_dialog_catalog_enabled else []),
                *(GROUP_DIRECTORY_INPUTS if settings.gate_personal_dialog_catalog_enabled else ()),
                *(
                    (HISTORY_TOOL, INBOX_TOOL, *CHANNEL_INPUTS)
                    if settings.gate_personal_ru_history_enabled else ()
                ),
                *(TEXT_INPUTS if settings.gate_personal_ru_text_enabled else ()),
                *(
                    (name for name in OWNER_MEDIA_INPUTS if name != OWNER_MEDIA_CHUNK)
                    if settings.gate_personal_owner_media_tools_enabled else ()
                ),
            ],
            "runtime_connected": None,
            "execute_semantics": "durable_queue_with_automatic_worker",
        }
    return {
        "enabled": settings.gate_personal_command_tools_enabled,
        "tools": list(PERSONAL_COMMAND_SCOPES)
        if settings.gate_personal_command_tools_enabled else [],
        "runtime_connected": False,
        "execute_semantics": "durable_queue_only",
    }


def _reply_formats(settings: Settings) -> JsonObject:
    return {
        "text_modes": ["plain", "markdown", "rich"],
        "legacy_omission": "literal",
        "media": {"schema_version": "gate.rich.v2", "modes": ["photo", "album", "rich_photo", "rich_slideshow", "rich_collage"], "upload": "structured_base64", "preview": "actual_images", "max_file_bytes": 8388608, "max_package_bytes": 25165824, "max_items": 10, "retention_hours": 24},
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
