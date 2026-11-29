"""Owner-facing Gate M tools for the one approved Saved Messages operation."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import httpx

from app.api.mcp_results import tool_error_result, tool_result
from app.api.personal_command_mcp import ERROR_SCHEMA, OPERATION_SCHEMA, personal_oauth_error
from app.core.config import Settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID

BRIDGE_PATH = "/gate-m/personal/hello-world"
BRIDGE_URL = f"https://gate-ru-enrollment-staging.up.railway.app{BRIDGE_PATH}"
BRIDGE_HEADER = "X-Gate-Personal-Bridge"
MCP_RESOURCE = "https://gate-production-bab1.up.railway.app/mcp"
SEND_TOOL = "gate_personal_send_hello_world"
RESULT_TOOL = "gate_personal_hello_world_result"
PRODUCT_OPERATION_SCHEMA = {
    **OPERATION_SCHEMA,
    "properties": {**OPERATION_SCHEMA["properties"], "runtime_connected": {"type": "boolean"}},
}
PRODUCT_SCOPES = {
    SEND_TOOL: "gate:personal:send_text",
    RESULT_TOOL: "gate:personal:jobs:read",
}


def valid_bridge_token(token: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is not None


def product_available(settings: Settings) -> bool:
    return (
        settings.gate_env == "production"
        and settings.gate_mcp_enabled
        and settings.mcp_auth_mode == "oauth"
        and settings.mcp_public_resource_url.rstrip("/") == MCP_RESOURCE
        and valid_bridge_token(settings.gate_personal_product_bridge_token.get_secret_value())
    )


def product_tools(settings: Settings) -> list[dict[str, Any]]:
    if not product_available(settings):
        return []
    return [
        {
            "name": name,
            "description": (
                "Queue exactly one literal Hello World to your own Telegram RU Saved Messages "
                "after your explicit instruction. Repeating this tool returns the same operation. "
                "Use gate_personal_hello_world_result for read-back evidence."
                if name == SEND_TOOL
                else "Look up Hello World in your own Telegram RU Saved Messages. "
                "Returns the Telegram ID and sent time once verified. This tool never sends."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "outputSchema": {"oneOf": [PRODUCT_OPERATION_SCHEMA, ERROR_SCHEMA]},
            "securitySchemes": [{"type": "oauth2", "scopes": [scope]}],
            "annotations": {
                "readOnlyHint": name == RESULT_TOOL,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }
        for name, scope in PRODUCT_SCOPES.items()
    ]


def _failure(request_id: Any, code: str) -> dict[str, Any]:
    return tool_error_result(
        request_id=request_id,
        code=code,
        message=code,
        details={"sent": False, "runtime_connected": False},
    )


async def product_call(
    settings: Settings, request_id: Any, name: str, arguments: Any, authorization: str | None
) -> dict[str, Any]:
    if not product_available(settings):
        return _failure(request_id, "personal_product_disabled")
    if arguments != {}:
        return _failure(request_id, "invalid_arguments")
    scope = PRODUCT_SCOPES[name]
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization, settings=settings, required_scope=scope
        )
    except McpOAuthError as exc:
        return personal_oauth_error(request_id, exc.error, scope, settings)
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        return _failure(request_id, "ru_scope_denied")
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                BRIDGE_URL,
                headers={
                    "Authorization": authorization,
                    BRIDGE_HEADER: settings.gate_personal_product_bridge_token.get_secret_value(),
                },
                json={"tool": name},
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        return _failure(request_id, "personal_worker_unavailable")
    if not isinstance(payload, dict):
        return _failure(request_id, "personal_worker_unavailable")
    if "error" in payload:
        code = payload["error"]
        if not isinstance(code, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code) is None:
            code = "personal_worker_unavailable"
        return _failure(request_id, code)
    operation_ref = payload.get("operation_ref")
    if (
        not isinstance(operation_ref, str)
        or re.fullmatch(r"operation_[0-9a-f]{32}", operation_ref) is None
    ):
        return _failure(request_id, "personal_worker_unavailable")
    allowed = OPERATION_SCHEMA["properties"]
    if set(payload) - allowed.keys() or not set(OPERATION_SCHEMA["required"]) <= payload.keys():
        return _failure(request_id, "personal_worker_unavailable")
    state = payload["state"]
    if (
        not isinstance(state, str)
        or state not in allowed["state"]["enum"]
        or type(payload["sent"]) is not bool
        or type(payload["runtime_connected"]) is not bool
    ):
        return _failure(request_id, "personal_worker_unavailable")
    if payload["sent"]:
        message_id = payload.get("telegram_message_id")
        timestamp = payload.get("telegram_sent_at")
        if (
            state != "succeeded"
            or type(message_id) is not int
            or message_id <= 0
            or payload.get("receipt_ref") != f"telegram_{message_id}"
            or payload.get("account") != "RU"
            or payload.get("dialog") != "saved_messages"
            or payload.get("telegram_acknowledged") is not True
            or not isinstance(timestamp, str)
        ):
            return _failure(request_id, "personal_worker_unavailable")
        try:
            if datetime.fromisoformat(timestamp).utcoffset() is None:
                return _failure(request_id, "personal_worker_unavailable")
        except ValueError:
            return _failure(request_id, "personal_worker_unavailable")
    return tool_result(payload, "RU Saved Messages: " + state, request_id)
