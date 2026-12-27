"""Existing RU product bridge contract, independent of HTTP and MCP adapters."""

import re

from app.personal_telegram.saved_messages_history import HISTORY_SCOPES
from app.personal_telegram.saved_messages_read import READ_TOOL, SAVED_READ_SCOPE, SEARCH_TOOL

BRIDGE_PATH = "/gate-m/personal/hello-world"
SAVED_BRIDGE_PATH = "/gate-m/personal/saved-messages"
BRIDGE_HEADER = "X-Gate-Personal-Bridge"
MCP_RESOURCE = "https://gate-production-bab1.up.railway.app/mcp"
PRODUCT_OWNER_SCOPE = "gate:personal:owner"
SEND_TOOL = "gate_personal_send_hello_world"
RESULT_TOOL = "gate_personal_hello_world_result"
PRODUCT_SCOPES = {
    SEND_TOOL: "gate:personal:send_text",
    RESULT_TOOL: "gate:personal:jobs:read",
    SEARCH_TOOL: SAVED_READ_SCOPE,
    READ_TOOL: SAVED_READ_SCOPE,
    **HISTORY_SCOPES,
}


def valid_bridge_token(token: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is not None
