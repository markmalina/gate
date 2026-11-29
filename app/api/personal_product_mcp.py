"""Owner-facing Gate M tools for the enrolled RU Saved Messages dialog."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import httpx
from pydantic import ValidationError

from app.api.mcp_results import tool_error_result, tool_result
from app.api.personal_command_mcp import ERROR_SCHEMA, OPERATION_SCHEMA, personal_oauth_error
from app.core.config import Settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.saved_messages_read import (
    READ_INPUTS,
    READ_TOOL,
    SAVED_READ_SCOPE,
    SEARCH_TOOL,
    SavedReadResult,
)

BRIDGE_PATH = "/gate-m/personal/hello-world"
SAVED_BRIDGE_PATH = "/gate-m/personal/saved-messages"
BRIDGE_ORIGIN = "https://gate-ru-enrollment-staging.up.railway.app"
BRIDGE_URL = f"{BRIDGE_ORIGIN}{BRIDGE_PATH}"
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
    SEARCH_TOOL: SAVED_READ_SCOPE,
    READ_TOOL: SAVED_READ_SCOPE,
}
READ_TOOL_DESCRIPTIONS = {
    SEARCH_TOOL: (
        "Search for text in your own Telegram RU Saved Messages. "
        "Returns up to 20 matches with Telegram IDs and times, newest first."
    ),
    READ_TOOL: (
        "Read a Telegram message by ID in your own RU Saved Messages. "
        "Set radius (0 to 3) to include up to that many messages on each side. "
        "Saved copies include ID and time."
    ),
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
    tools = [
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
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_SCOPES[name]]}],
            "annotations": {
                "readOnlyHint": name == RESULT_TOOL,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }
        for name in (SEND_TOOL, RESULT_TOOL)
    ]
    read_schema = SavedReadResult.model_json_schema()
    definitions = read_schema.pop("$defs")
    for name, model in READ_INPUTS.items():
        tools.append({
            "name": name,
            "description": READ_TOOL_DESCRIPTIONS[name],
            "inputSchema": model.model_json_schema(),
            "outputSchema": {
                "type": "object",
                "$defs": definitions,
                "oneOf": [read_schema, ERROR_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [SAVED_READ_SCOPE]}],
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        })
    return tools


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
    model = READ_INPUTS.get(name)
    try:
        query = model.model_validate(arguments) if model is not None else None
    except ValidationError:
        return _failure(request_id, "invalid_arguments")
    if query is None and arguments != {}:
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
        url = BRIDGE_URL
        body: dict[str, Any] = {"tool": name}
        if query is not None:
            url = BRIDGE_ORIGIN + SAVED_BRIDGE_PATH
            body["arguments"] = query.model_dump()
        timeout = 15 if query is not None else 12
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": authorization,
                    BRIDGE_HEADER: settings.gate_personal_product_bridge_token.get_secret_value(),
                },
                json=body,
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
    if query is not None:
        try:
            result = SavedReadResult.model_validate(payload)
            result.validate_for(query)
        except (ValidationError, CommandRuntimeError):
            return _failure(request_id, "saved_messages_response_invalid")
        return tool_result(
            result.model_dump(mode="json"), f"RU Saved Messages: {len(result.messages)}", request_id
        )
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
