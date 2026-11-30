"""Owner-authenticated event methods on the installed Gate MCP endpoint."""

from typing import Any

import httpx

from app.api.mcp_results import jsonrpc_error, jsonrpc_result
from app.api.personal_command_mcp import personal_oauth_error
from app.api.personal_product_mcp import (
    BRIDGE_HEADER,
    BRIDGE_ORIGIN,
    PRODUCT_OWNER_SCOPE,
    product_available,
)
from app.core.config import Settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.ru_event_store import EVENT_BRIDGE_PATH

EVENT_METHODS = frozenset({"events/list", "events/subscribe", "events/unsubscribe"})


def events_available(settings: Settings) -> bool:
    return settings.gate_personal_ru_events_enabled and product_available(settings)


async def event_mcp_call(
    settings: Settings,
    request_id: Any,
    method: str,
    params: Any,
    authorization: str | None,
) -> dict[str, Any]:
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization,
            settings=settings,
            required_scope=PRODUCT_OWNER_SCOPE,
        )
    except McpOAuthError as exc:
        return personal_oauth_error(request_id, exc.error, PRODUCT_OWNER_SCOPE, settings)
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        return jsonrpc_error(request_id=request_id, code=-32003, message="Permission denied")
    try:
        async with httpx.AsyncClient(timeout=27, follow_redirects=False, trust_env=False) as http:
            response = await http.post(
                BRIDGE_ORIGIN + EVENT_BRIDGE_PATH,
                headers={
                    "Authorization": authorization,
                    BRIDGE_HEADER: settings.gate_personal_product_bridge_token.get_secret_value(),
                },
                json={"method": method, "params": params},
            )
            response.raise_for_status()
            value = response.json()
    except (httpx.HTTPError, ValueError):
        value = None
    if isinstance(value, dict):
        if isinstance(value.get("result"), dict):
            return jsonrpc_result(request_id=request_id, result=value["result"])
        match value.get("error"):
            case "ru_event_invalid_arguments":
                return jsonrpc_error(request_id=request_id, code=-32602, message="Invalid params")
            case "ru_event_scope_denied" | "ru_event_target_not_granted":
                return jsonrpc_error(
                    request_id=request_id, code=-32003, message="Permission denied"
                )
            case "ru_event_callback_failed":
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32015,
                        "message": "Callback endpoint verification failed",
                        "data": {"reason": value.get("reason", "callback_unavailable")},
                    },
                }
    return jsonrpc_error(request_id=request_id, code=-32000, message="RU events unavailable")
