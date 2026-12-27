"""Owner-facing Gate M tools for the enrolled RU Saved Messages dialog."""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.api.mcp_results import tool_error_result, tool_result
from app.api.personal_command_mcp import ERROR_SCHEMA, OPERATION_SCHEMA, personal_oauth_error
from app.core.config import Settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.by_contract import (
    BY_BRIDGE_PATH,
    BY_EXECUTE,
    BY_INPUTS,
    BY_PREPARE,
    BY_READ,
    BY_RESULT,
)
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import DIALOGS_PATH, DIALOGS_TOOL, DialogPage, DialogQuery
from app.personal_telegram.group_contract import (
    GROUP_BRIDGE_PATH,
    GROUP_EXECUTE,
    GROUP_INPUTS,
    GROUP_PREPARE,
    GROUP_READ,
    GROUP_RESULT,
)
from app.personal_telegram.group_directory import (
    COMMON_GROUPS_TOOL,
    GROUP_DIRECTORY_INPUTS,
    GROUP_DIRECTORY_PATH,
    MEMBERS_TOOL,
    GroupDirectoryPage,
    GroupLookup,
)
from app.personal_telegram.owner_media_contract import (
    OWNER_MEDIA_CHUNK,
    OWNER_MEDIA_EXECUTE,
    OWNER_MEDIA_FIND,
    OWNER_MEDIA_INPUTS,
    OWNER_MEDIA_OPEN,
    OWNER_MEDIA_PATH,
    OWNER_MEDIA_PREPARE,
    OWNER_MEDIA_RESULT,
)
from app.personal_telegram.product_contract import (
    BRIDGE_HEADER as BRIDGE_HEADER,
)
from app.personal_telegram.product_contract import (
    BRIDGE_PATH as BRIDGE_PATH,
)
from app.personal_telegram.product_contract import (
    MCP_RESOURCE as MCP_RESOURCE,
)
from app.personal_telegram.product_contract import (
    PRODUCT_OWNER_SCOPE as PRODUCT_OWNER_SCOPE,
)
from app.personal_telegram.product_contract import (
    PRODUCT_SCOPES as PRODUCT_SCOPES,
)
from app.personal_telegram.product_contract import (
    RESULT_TOOL as RESULT_TOOL,
)
from app.personal_telegram.product_contract import (
    SAVED_BRIDGE_PATH as SAVED_BRIDGE_PATH,
)
from app.personal_telegram.product_contract import (
    SEND_TOOL as SEND_TOOL,
)
from app.personal_telegram.product_contract import (
    valid_bridge_token as valid_bridge_token,
)
from app.personal_telegram.ru_channels import (
    CHANNEL_INPUTS,
    CHANNEL_POSTS_TOOL,
    CHANNEL_SUMMARY_TOOL,
    ChannelPage,
)
from app.personal_telegram.ru_formatting import format_error
from app.personal_telegram.ru_group_attachment import (
    ATTACHMENT_FAILURE_MESSAGES,
    ATTACHMENT_PART_TOOL,
    ATTACHMENT_PATH,
    ATTACHMENT_REF_HEADER,
    ATTACHMENT_TOOL,
    GroupAttachmentMetadata,
    GroupAttachmentPart,
    GroupAttachmentPartData,
    GroupAttachmentQuery,
)
from app.personal_telegram.ru_history import (
    HISTORY_ENTITIES_HEADER,
    HISTORY_PATH,
    HISTORY_STOP_HEADER,
    HISTORY_TOOL,
    INBOX_TOOL,
    HistoryQuery,
    InboxPage,
    InboxQuery,
    McpHistoryPage,
)
from app.personal_telegram.ru_text_contract import (
    DOCUMENT_EXECUTE,
    DOCUMENT_PREPARE,
    DOCUMENT_RESULT,
    FORWARD_PREPARE,
    TEXT_EXECUTE,
    TEXT_INPUTS,
    TEXT_PATH,
    TEXT_PREPARE,
    TEXT_RESULT,
    VIDEO_EXECUTE,
    VIDEO_EXECUTE_TIMEOUT,
    VIDEO_INPUTS,
    VIDEO_PREPARE,
    VIDEO_RESULT,
)
from app.personal_telegram.rx_contract import (
    RX_BRIDGE_PATH,
    RX_CHUNK,
    RX_EXECUTE,
    RX_HISTORY,
    RX_INPUTS,
    RX_OPEN,
    RX_PREPARE,
    RX_RESULT,
    RxInput,
    valid_work_file_host,
)
from app.personal_telegram.saved_messages_history import (
    GET_TOOL,
    HISTORY_INPUTS,
    HISTORY_SCOPES,
    LIST_TOOL,
    MEDIA_BLOCK,
    MEDIA_TOOL,
    SAVED_MEDIA_SCOPE,
    SavedGet,
    SavedHistoryResult,
    SavedList,
    SavedMediaPart,
    SavedMediaRequest,
    SavedMediaResult,
)
from app.personal_telegram.saved_messages_read import (
    READ_INPUTS,
    READ_TOOL,
    SAVED_READ_SCOPE,
    SEARCH_TOOL,
    SavedRead,
    SavedReadResult,
    SavedSearch,
)

BRIDGE_ORIGIN = "https://gate-ru-enrollment-staging.up.railway.app"
BRIDGE_URL = f"{BRIDGE_ORIGIN}{BRIDGE_PATH}"
SAVED_MEDIA_PATH = "/mcp/personal/saved-media"
SAVED_MEDIA_UI_URI = "ui://gate-m/saved-media.html"
RX_MEDIA_UI_URI = "ui://gate-m/rx-media.html"
OWNER_MEDIA_UI_LEGACY_URIS = (
    "ui://gate-m/owner-media.html",
    "ui://gate-m/owner-media-v2.html",
    "ui://gate-m/owner-media-v3.html",
    "ui://gate-m/owner-media-v4.html",
    "ui://gate-m/owner-media-v5.html",
)
OWNER_MEDIA_UI_URI = "ui://gate-m/owner-media-v6.html"
SAVED_MEDIA_UI_MIME = "text/html;profile=mcp-app"
SAVED_MEDIA_CHUNK_TOOL = "gate_saved_media_view_chunk"
READ_RATE_LIMIT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["error", "sent", "retry_after"],
    "properties": {
        "error": {"enum": [
            "dialog_catalog_rate_limited", "group_directory_rate_limited", "history_rate_limited",
            "group_attachment_rate_limited",
        ]},
        "sent": {"const": False},
        "retry_after": {"type": "integer", "minimum": 1},
    },
}
PRODUCT_READ_SCOPES = list(dict.fromkeys([SAVED_READ_SCOPE, *HISTORY_SCOPES.values()]))
PRODUCT_OPERATION_SCHEMA = {
    **OPERATION_SCHEMA,
    "properties": {**OPERATION_SCHEMA["properties"], "runtime_connected": {"type": "boolean"}},
}
PRODUCT_READ_TOOLS: dict[
    str, type[SavedRead] | type[SavedSearch] | type[SavedList] | type[SavedGet]
    | type[SavedMediaRequest]
] = {**READ_INPUTS, **HISTORY_INPUTS}
DIALOG_EXECUTE_RESULTS = {
    TEXT_EXECUTE: TEXT_RESULT,
    DOCUMENT_EXECUTE: DOCUMENT_RESULT,
    VIDEO_EXECUTE: VIDEO_RESULT,
    RX_EXECUTE: RX_RESULT,
    BY_EXECUTE: BY_RESULT,
    GROUP_EXECUTE: GROUP_RESULT,
    OWNER_MEDIA_EXECUTE: OWNER_MEDIA_RESULT,
}
DIALOG_RESULT_TOOLS = frozenset(DIALOG_EXECUTE_RESULTS.values())
# These bare RU errors originate before dispatch. Generic worker errors can
# also come from a timeout or failed journal write after dispatch.
PRE_DISPATCH_ERRORS = frozenset({
    "ru_scope_denied", "ru_binding_not_found", "ru_text_approval_invalid",
    "rx_reference_invalid_or_expired", "rx_approval_invalid", "rx_approval_payload_changed",
    "by_approval_payload_changed", "group_approval_payload_changed", "owner_media_approval_changed",
    "by_peer_not_configured", "group_peer_not_configured", "rx_peer_not_configured",
    "by_peer_mismatch", "group_peer_mismatch", "owner_media_peer_mismatch",
    "rx_operator_unavailable", "rx_untrusted_work_file", "rx_work_file_host_unconfigured",
    "rx_work_file_unavailable", "rx_work_file_size_limit", "rx_work_file_empty",
    "rx_work_file_name_invalid", "ru_text_rate_limited", "rx_rate_limited",
    "rx_acceptance_expired", "rx_acceptance_limit", "ru_text_reconciliation_required",
    "rx_delivery_reconciliation_required",
    "ru_document_files_changed",
})
EXECUTE_RECEIPT_GUIDANCE = (
    " Keep operation_id from prepare. If the outcome is uncertain, report «Исход уточняется» "
    "and use {result_tool} with that same operation_id. Do not prepare or execute again."
)
READ_TOOL_DESCRIPTIONS = {
    LIST_TOOL: (
        "List the newest messages in your RU Saved Messages, including forwarded text. "
        "Use next_cursor for older messages. Media is listed without downloading."
    ),
    GET_TOOL: (
        "Read one saved message by exact Telegram ID with its text, caption, "
        "and available audio or video reference."
    ),
    MEDIA_TOOL: (
        "Open the original audio or video of a saved message selected by the owner. "
        "Use the attachment reference from the current list or message read."
    ),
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
    tools: list[dict[str, Any]] = [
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
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": name == RESULT_TOOL,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }
        for name in (SEND_TOOL, RESULT_TOOL)
    ]
    for name, model in PRODUCT_READ_TOOLS.items():
        if name in READ_INPUTS:
            schema = SavedReadResult.model_json_schema()
        elif name == MEDIA_TOOL:
            schema = SavedMediaResult.model_json_schema()
            del schema["properties"]["data"]
        else:
            schema = SavedHistoryResult.model_json_schema()
        definitions = schema.pop("$defs")
        tools.append({
            "name": name,
            "description": READ_TOOL_DESCRIPTIONS[name],
            "inputSchema": model.model_json_schema(),
            "outputSchema": {
                "type": "object",
                "$defs": definitions,
                "oneOf": [schema, ERROR_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        })
        if name == MEDIA_TOOL:
            tools[-1]["_meta"] = {"ui": {"resourceUri": SAVED_MEDIA_UI_URI}}
    tools.append({
        "name": SAVED_MEDIA_CHUNK_TOOL,
        "description": "Read one original-media block for the RU Saved Messages viewer.",
        "inputSchema": SavedMediaPart.model_json_schema(),
        "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    })
    tools.extend(rx_tools())
    if settings.gate_personal_by_tools_enabled:
        tools.extend(by_tools())
    if settings.gate_personal_group_tools_enabled:
        tools.extend(group_tools())
    if settings.gate_personal_dialog_catalog_enabled:
        output = DialogPage.model_json_schema()
        definitions = output.pop("$defs")
        tools.append({
            "name": DIALOGS_TOOL,
            "description": (
                "Find or list personal Telegram RU dialogs by name, kind and folder. "
                "Supports Saved Messages, people, bots, groups, supergroups and channels. "
                "If several candidates match, ask which one. Select an exact candidate "
                "with its peer_ref. For 'more' or 'ещё', pass the last next_cursor. "
                "Set continue_scan=true on first page for resume_cursor at the scan limit. "
                "Pass resume_cursor as cursor for the next window. "
                "For a direct owner request to view their dialog names, set owner_view=true "
                "on the initial list, search or exact selection. It returns names, available "
                "usernames and the latest Telegram activity metadata for people, bots and "
                "groups. For recent outbound bot dialogs, a latest outgoing message confirms "
                "its timestamp. For other candidates, check bounded outgoing history only "
                "where their activity could change the result. Issue these reads sequentially. "
                "Telegram may have pinned or archived dialogs. Report partial coverage "
                "when the checked range is incomplete. Empty pages may have a next_cursor. "
                "This call reads dialog metadata and never opens messages."
            ),
            "inputSchema": DialogQuery.model_json_schema(),
            "outputSchema": {
                "type": "object", "$defs": definitions,
                "oneOf": [output, ERROR_SCHEMA, READ_RATE_LIMIT_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            },
        })
        tools.extend(group_directory_tools())
    if settings.gate_personal_ru_history_enabled:
        output = McpHistoryPage.model_json_schema()
        definitions = output.pop("$defs")
        tools.append({
            "name": HISTORY_TOOL,
            "description": (
                "Read bounded history or one exact message in selected Telegram RU dialogs. "
                "Pass one peer_ref, two or three explicitly selected peer_refs, one "
                "message_ref, one Telegram group message_link with owner_view=true, "
                "or the last next_cursor. Use cursor alone for more. "
                "Set continue_scan=true on first page for resume_cursor at the scan limit. "
                "Pass resume_cursor as cursor for the next window. "
                "With limited or unverified text_coverage, absence is inconclusive. "
                "Dates require a UTC offset. The start is inclusive and the end exclusive. "
                "Filter a single dialog by an author_ref from a previous result if needed. "
                "For a direct owner request to read messages in a selected person, bot or "
                "group dialog, set owner_view=true for the initial query or exact message. "
                "Catalog selection does not enable owner_view for history. Identify the "
                "source as Telegram RU MTProto. Null text is not an empty history. "
                "Check captions and report restrictions. Protected, temporary and "
                "forwarded content stays redacted. For owner group "
                "cards, link opens the exact message in the signed-in Telegram client. "
                "Show it as an Open in Telegram action in the owner's private session. "
                "The link does not grant download permission. Owner view also "
                "enables bounded text search in the selected dialog when visible. "
                "Report full coverage only for the selected "
                "range with complete coverage. A count_limit means the requested number was "
                "returned, with part of the range still unchecked. Use a next_cursor for more. "
                "An empty continuation page does not erase earlier matches. "
                "Report scan_limit and unverified as limits on coverage. For an exact lookup, "
                "report only the selected message. For visible outgoing text, message_ref "
                "returns supported native entities in UTF-16 units. Never marks read or sends."
            ),
            "inputSchema": HistoryQuery.model_json_schema(),
            "outputSchema": {
                "type": "object", "$defs": definitions,
                "oneOf": [output, ERROR_SCHEMA, READ_RATE_LIMIT_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            },
        })
        tools.append({
            "name": ATTACHMENT_TOOL,
            "description": (
                "Find an original attachment in one exact Telegram RU message. "
                "In a private person-to-person chat, select an incoming document with "
                "a history message_ref or a dialog peer_ref and message_id. "
                "For a group, a Telegram message link or marked peer_id is also supported. "
                "Uses current dialog access and Telegram content restrictions. "
                "Returns metadata and a download reference for the owner-authenticated "
                "HTTP range endpoint. Does not read attachment bytes or send messages."
            ),
            "inputSchema": GroupAttachmentQuery.model_json_schema(),
            "outputSchema": {
                "oneOf": [GroupAttachmentMetadata.model_json_schema(), ERROR_SCHEMA,
                          READ_RATE_LIMIT_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            },
        })
        tools.append({
            "name": ATTACHMENT_PART_TOOL,
            "description": (
                "Read one 128 KiB block (or the final shorter block) of a selected original "
                "Telegram RU attachment or incoming private document. Use attachment_ref from "
                "gate_personal_ru_group_attachment. Start at offset zero and advance "
                "by the decoded byte count until size. Exposes original bytes as base64 "
                "with their offset, total size and version. Access and content protection "
                "are checked for every block. Does not send Telegram messages."
            ),
            "inputSchema": GroupAttachmentPart.model_json_schema(),
            "outputSchema": {
                "oneOf": [GroupAttachmentPartData.model_json_schema(), ERROR_SCHEMA,
                          READ_RATE_LIMIT_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            },
        })
        output = InboxPage.model_json_schema()
        definitions = output.pop("$defs")
        tools.append({
            "name": INBOX_TOOL,
            "description": (
                "Show what is new ('что нового?', 'что пришло с утра?') in personal Telegram RU. "
                "Use the exact peer_ref for one selected dialog or peer_refs for two or three. "
                "Ask which dialogs to check if there is no explicit or previously agreed choice. "
                "Show each returned source, time and allowed text, caption or Telegram link. "
                "State the actual period and source coverage, including unavailable sources. "
                "Default period is from local midnight to the request time, Europe/Moscow "
                "unless the owner names another IANA timezone. For a specific period, pass "
                "offset-aware from and until timestamps. Output is newest first. "
                "For 'покажи ещё', use next_cursor from the last inbox page. "
                "Set continue_scan=true on first page for resume_cursor at the scan limit. "
                "Pass resume_cursor as cursor for the next window. "
                "For 'что пришло после этого', pass the same selected dialogs with "
                "after_message_ref of the chosen incoming item to open a fresh snapshot. "
                "Report an empty inbox only when coverage is complete and state is empty. "
                "This is a read-only query and does not mark messages read."
            ),
            "inputSchema": InboxQuery.model_json_schema(),
            "outputSchema": {
                "type": "object", "$defs": definitions,
                "oneOf": [output, ERROR_SCHEMA, READ_RATE_LIMIT_SCHEMA],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            },
        })
        tools.extend(channel_tools())
    if settings.gate_personal_ru_text_enabled:
        ru_tools = owner_text_tools({
            name: TEXT_INPUTS[name]
            for name in (TEXT_PREPARE, FORWARD_PREPARE, TEXT_EXECUTE, TEXT_RESULT)
        }, {
            TEXT_PREPARE: (
                "Prepare Telegram RU MTProto text for one exact peer_ref (person, group or "
                "supergroup). Ask if ambiguous. Use text_format plain (default), markdown "
                "(**bold**, *italic*, [link](https://example.org/)), entities (text and UTF-16 "
                "entities) or rich_text (rich_text blocks with runs, no text field). Never "
                "silently flatten. Optional reply_to or topic_ref is a message_ref. Reuse "
                "request_key for one intent. Show RU, destination, topic, exact text, styles "
                "and link targets for owner approval. For owner-only basic group tests set "
                "require_owner_pair=true. Verify success via gate_personal_ru_messages with "
                "message_ref and owner_view=true."
            ),
            FORWARD_PREPARE: (
                "Prepare a native forward of one to ten selected text messages from one RU "
                "dialog. Pass exact message_refs in the requested order and a selected "
                "destination peer_ref. Reuse request_key for the same intent. Show the "
                "selected source messages and exact destination for owner approval. Use "
                "gate_personal_ru_text_execute and gate_personal_ru_text_result for this draft."
            ),
            TEXT_EXECUTE: (
                "Send an approved RU text, reply or forward draft once. Pass the approval for "
                "the owner-approved draft."
            ),
            TEXT_RESULT: (
                "Read the durable RU text, reply or forward receipt without sending anything. "
                "For unknown delivery, reconcile only by previously recorded Telegram IDs."
            ),
        }, prepare={TEXT_PREPARE, FORWARD_PREPARE}, execute=TEXT_EXECUTE)
        document_tools = owner_text_tools(
            {
                name: TEXT_INPUTS[name]
                for name in (DOCUMENT_PREPARE, DOCUMENT_EXECUTE, DOCUMENT_RESULT)
            },
            {
                DOCUMENT_PREPARE: (
                    "Prepare 1–10 attached Work files as separate documents in the exact bot "
                    "dialog selected by peer_ref from the personal RU catalog. Use an optional "
                    "caption per file (empty string for no caption). Show account, bot, original "
                    "names, sizes and captions. Obtain explicit owner approval before execute."
                ),
                DOCUMENT_EXECUTE: (
                    "Send the approved RU document batch using the same ordered Work files. "
                    "Use the same approval for a reported retryable rejection. Already delivered "
                    "items are skipped. Do not retry an uncertain item."
                ),
                DOCUMENT_RESULT: (
                    "Read per-document Telegram delivery. Reconcile uncertain delivery from "
                    "the selected chat. Set check_bot_replies to also read recent bot responses. "
                    "Pass next_cursor as reply_cursor to continue a truncated page. "
                    "An unlinked response does not confirm processing of any particular file."
                ),
            },
            prepare=DOCUMENT_PREPARE, execute=DOCUMENT_EXECUTE,
        )
        video_tools = owner_text_tools(
            VIDEO_INPUTS,
            {
                VIDEO_PREPARE: (
                    "Prepare one attached Work MP4 as a playable Telegram video from personal "
                    "RU to a person selected by exact peer_ref. Use the same request_key for "
                    "the same intent. Show the sending account, recipient, file name, size, "
                    "duration and exact caption. Obtain explicit owner approval before execute."
                ),
                VIDEO_EXECUTE: (
                    "Send the approved native RU video once. Supply the same MP4 with the "
                    "approval from prepare. Do not retry an uncertain delivery."
                ),
                VIDEO_RESULT: (
                    "Read the native RU video delivery receipt, including the verified Telegram "
                    "message ID. Reconcile an unknown result against the same dialog history."
                ),
            },
            prepare=VIDEO_PREPARE, execute=VIDEO_EXECUTE,
        )
        for tool in document_tools + video_tools:
            if tool["name"] in {DOCUMENT_PREPARE, DOCUMENT_EXECUTE, VIDEO_PREPARE, VIDEO_EXECUTE}:
                work_file_tool(tool)
        tools.extend(ru_tools + document_tools + video_tools)
    if settings.gate_personal_owner_media_tools_enabled:
        tools.extend(owner_media_tools())
    return tools


def by_tools() -> list[dict[str, Any]]:
    descriptions = {
        BY_PREPARE: (
            "Prepare a text from your personal RU Telegram account to your configured BY account. "
            "Use its exact numeric peer ID. Show the draft and obtain consent before executing."
        ),
        BY_EXECUTE: "Send the approved RU to BY text using the exact draft and approval token.",
        BY_READ: (
            "Read an exact message or check for a reply after an ID in your BY dialog. "
            "On partial, keep after_id and pass next_cursor or restart if restart_after_id is set. "
            "With neither ID, list or search a fixed history snapshot and use the returned "
            "cursor with the same filters for the next page."
        ),
        BY_RESULT: "Read the existing RU to BY operation receipt without sending a message.",
    }
    return owner_text_tools(BY_INPUTS, descriptions, prepare=BY_PREPARE, execute=BY_EXECUTE)


def group_tools() -> list[dict[str, Any]]:
    descriptions = {
        GROUP_PREPARE: (
            "Prepare a message from your personal RU account to the configured private group. "
            "Use its exact numeric group ID and optionally an exact reply message ID. "
            "Show the draft and obtain consent before executing."
        ),
        GROUP_EXECUTE: (
            "Send the approved RU text or reply in the configured private group. "
            "Use the exact draft and approval token."
        ),
        GROUP_READ: (
            "Read an exact message or check for a BY reply after an ID in the private group. "
            "On partial, keep after_id and pass next_cursor or restart if restart_after_id is set. "
            "With neither ID, list or search a fixed history snapshot and use the returned "
            "cursor with the same filters for the next page."
        ),
        GROUP_RESULT: "Read the existing RU group operation receipt without sending a message.",
    }
    return owner_text_tools(
        GROUP_INPUTS, descriptions, prepare=GROUP_PREPARE, execute=GROUP_EXECUTE,
    )


def owner_text_tools[T: RxInput](
    models: dict[str, type[T]], descriptions: dict[str, str], *,
    prepare: str | set[str], execute: str,
) -> list[dict[str, Any]]:
    prepare_names = {prepare} if isinstance(prepare, str) else prepare
    return [
        {
            "name": name,
            "description": descriptions[name] + (
                EXECUTE_RECEIPT_GUIDANCE.format(result_tool=DIALOG_EXECUTE_RESULTS[name])
                if name == execute else ""
            ),
            "inputSchema": model.model_json_schema(),
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": name != execute,
                "destructiveHint": False,
                "idempotentHint": name not in prepare_names,
                "openWorldHint": name == execute,
            },
        }
        for name, model in models.items()
    ]


def work_file_tool(tool: dict[str, Any]) -> None:
    tool["_meta"] = {"openai/fileParams": ["files"]}
    fields = tool["inputSchema"]["$defs"]["WorkFile"]["properties"]
    for field in ("file_name", "mime_type"):
        fields[field] = {"type": "string"}


def rx_tools() -> list[dict[str, Any]]:
    descriptions = {
        RX_HISTORY: (
            "Read the personal RU dialog with @ErexoBot. Set message_id for an exact message, "
            "search for matches, cursor for the next page, or after_id to check for a reply. "
            "On partial, keep after_id and pass next_cursor or restart if restart_after_id is set. "
            "To check for a changed message, set message_id and edited_after (epoch seconds)."
        ),
        RX_OPEN: "Open or download the selected original from the RU dialog with @ErexoBot.",
        RX_CHUNK: "Read an original-file block for the selected RX file viewer.",
        RX_PREPARE: (
            "Prepare a message between the owner's RU account and @ErexoBot or a visible RX "
            "button press. Present the draft to the owner and obtain approval before executing."
        ),
        RX_EXECUTE: (
            "Execute the unchanged RX draft approved by the owner. Use the approval from "
            "prepare and the identical payload and files."
            + EXECUTE_RECEIPT_GUIDANCE.format(result_tool=RX_RESULT)
        ),
        RX_RESULT: "Read the durable receipt for an RX operation. This tool does not send.",
    }
    tools: list[dict[str, Any]] = []
    for name, model in RX_INPUTS.items():
        metadata: dict[str, Any] = {}
        if name in {RX_PREPARE, RX_EXECUTE}:
            metadata["openai/fileParams"] = ["files"]
        if name == RX_OPEN:
            metadata["ui"] = {"resourceUri": RX_MEDIA_UI_URI}
        if name == RX_CHUNK:
            metadata["ui"] = {"visibility": ["app"]}
        schema = model.model_json_schema()
        if name in {RX_PREPARE, RX_EXECUTE}:
            # Optional Apps SDK metadata fields are omitted instead of being null.
            fields = schema["$defs"]["WorkFile"]["properties"]
            for field in ("file_name", "mime_type"):
                fields[field] = {"type": "string"}
        tools.append({
            "name": name, "description": descriptions[name],
            "inputSchema": schema,
            "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": name != RX_EXECUTE, "destructiveHint": False,
                "idempotentHint": name != RX_PREPARE,
                "openWorldHint": name in {RX_EXECUTE, RX_PREPARE},
            },
            "_meta": metadata,
        })
    return tools


def owner_media_tools() -> list[dict[str, Any]]:
    descriptions = {
        OWNER_MEDIA_PREPARE: (
            "Prepare attached Work files for your exact configured BY user or private group. "
            "The preview includes the destination and fingerprints. Show it for approval."
        ),
        OWNER_MEDIA_EXECUTE: "Send the exact approved attachment draft through your RU account.",
        OWNER_MEDIA_RESULT: "Get the durable receipt of an owner media operation without sending.",
        OWNER_MEDIA_FIND: "Find attachment metadata by exact message ID in one configured dialog.",
        OWNER_MEDIA_OPEN: "Open the verified original attachment in Work for viewing or download.",
        OWNER_MEDIA_CHUNK: "Read one original attachment block for the owner media viewer.",
    }
    tools = owner_text_tools(
        OWNER_MEDIA_INPUTS, descriptions, prepare=OWNER_MEDIA_PREPARE, execute=OWNER_MEDIA_EXECUTE,
    )
    for tool in tools:
        name = tool["name"]
        if name in {OWNER_MEDIA_PREPARE, OWNER_MEDIA_EXECUTE}:
            work_file_tool(tool)
        if name == OWNER_MEDIA_OPEN:
            tool["_meta"] = {"ui": {"resourceUri": OWNER_MEDIA_UI_URI}}
        if name == OWNER_MEDIA_CHUNK:
            tool["_meta"] = {"ui": {"visibility": ["app"]}}
    return tools


def saved_media_ui(rx: bool = False, *, owner: bool = False) -> dict[str, str]:
    if owner:
        return {
            "uri": OWNER_MEDIA_UI_URI, "name": "Owner dialog original file",
            "mimeType": SAVED_MEDIA_UI_MIME,
        }
    return {
        "uri": RX_MEDIA_UI_URI if rx else SAVED_MEDIA_UI_URI,
        "name": "RX original file" if rx else "RU Saved Messages media player",
        "mimeType": SAVED_MEDIA_UI_MIME,
    }


def saved_media_html(rx: bool = False, *, owner: bool = False) -> str:
    html = Path(__file__).with_name("saved_media_viewer.html").read_text(encoding="utf-8")
    if owner:
        return (
            html.replace(SAVED_MEDIA_CHUNK_TOOL, OWNER_MEDIA_CHUNK)
            .replace("offset, length}", "offset, peer_id: file.peer_id}")
            .replace(
                "block.structuredContent.size !== file.size",
                "block.structuredContent.size !== file.size "
                "|| block.structuredContent.peer_id !== file.peer_id",
            )
            .replace("const rxMode = false", "const rxMode = true")
            .replace("const ownerMode = false", "const ownerMode = true")
            .replace("RU Saved Messages media", "Owner dialog original file")
        )
    if rx:
        return (
            html.replace(SAVED_MEDIA_CHUNK_TOOL, RX_CHUNK)
            .replace("offset, length}", "offset}")
            .replace("const rxMode = false", "const rxMode = true")
            .replace("RU Saved Messages media", "RX original file")
        )
    return html


def _failure(request_id: Any, code: str, *, message: str | None = None) -> dict[str, Any]:
    return tool_error_result(
        request_id=request_id,
        code=code,
        message=message or code,
        details={"sent": False, "runtime_connected": False},
    )


async def product_call(
    settings: Settings, request_id: Any, name: str, arguments: Any, authorization: str | None
) -> dict[str, Any]:
    if not product_available(settings):
        return _failure(request_id, "personal_product_disabled")
    model = PRODUCT_READ_TOOLS.get(name)
    try:
        query = model.model_validate(arguments) if model is not None else None
    except ValidationError:
        return _failure(request_id, "invalid_arguments")
    if query is None and arguments != {}:
        return _failure(request_id, "invalid_arguments")
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization,
            settings=settings,
            required_scope=PRODUCT_OWNER_SCOPE,
            alternative_scope=PRODUCT_SCOPES[name],
        )
    except McpOAuthError as exc:
        return personal_oauth_error(request_id, exc.error, PRODUCT_OWNER_SCOPE, settings)
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        return _failure(request_id, "ru_scope_denied")
    try:
        payload = await _bridge_call(settings, name, authorization, query)
    except (httpx.HTTPError, ValueError):
        return _failure(request_id, "personal_worker_unavailable")
    if not isinstance(payload, dict):
        return _failure(request_id, "personal_worker_unavailable")
    if "error" in payload:
        code = payload["error"]
        if not isinstance(code, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code) is None:
            code = "personal_worker_unavailable"
        return _failure(request_id, code)
    if isinstance(query, (SavedList, SavedGet, SavedMediaRequest)):
        try:
            return _history_result(request_id, query, payload)
        except (ValidationError, CommandRuntimeError):
            return _failure(request_id, "saved_messages_response_invalid")
    if query is not None:
        try:
            result = SavedReadResult.model_validate(payload)
            result.validate_for(query)
        except (ValidationError, CommandRuntimeError):
            return _failure(request_id, "saved_messages_response_invalid")
        summary = f"RU Saved Messages: {len(result.messages)}"
        if isinstance(query, SavedSearch):
            # Telegram filters before its limit. Never report hidden-hit counts.
            summary += ". Показаны доступные результаты Telegram. Полнота поиска не подтверждена."
        return tool_result(result.model_dump(mode="json"), summary, request_id)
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


async def _bridge_call(
    settings: Settings, name: str, authorization: str,
    query: SavedRead | SavedSearch | SavedList | SavedGet | SavedMediaRequest | None,
) -> Any:
    url = BRIDGE_URL
    body: dict[str, Any] = {"tool": name}
    if query is not None:
        url = BRIDGE_ORIGIN + SAVED_BRIDGE_PATH
        body["arguments"] = query.model_dump()
    async with httpx.AsyncClient(
        timeout=15 if query is not None else 12, follow_redirects=False, trust_env=False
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
        return response.json()


def _history_result(
    request_id: Any, query: SavedList | SavedGet | SavedMediaRequest, payload: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(query, SavedMediaRequest):
        history = SavedHistoryResult.model_validate(payload)
        history.validate_for(query)
        return tool_result(
            history.model_dump(mode="json"), f"RU Saved Messages: {len(history.messages)}",
            request_id,
        )
    media = SavedMediaResult.model_validate(payload)
    data = media.validate_for(query)
    mime_type = media.attachment.mime_type
    url = (
        f"{MCP_RESOURCE.removesuffix('/mcp')}{SAVED_MEDIA_PATH}"
        f"/{query.message_id}/{query.attachment_ref}"
    )
    response = tool_result(
        media.model_dump(mode="json", exclude={"data"}), "Selected RU Saved Messages attachment",
        request_id,
    )
    response["result"]["_meta"] = {
        "media": {
            "message_id": query.message_id,
            "attachment_ref": query.attachment_ref,
            "size": media.attachment.size,
            "mime_type": mime_type,
            "filename": _media_filename(media),
        },
    }
    audience = {"audience": ["user"]}
    if data is None:
        block: dict[str, Any] = {
            "type": "resource_link", "uri": url, "name": _media_filename(media),
            "mimeType": mime_type, "size": media.attachment.size, "annotations": audience,
        }
    elif mime_type.startswith("audio/"):
        block = {
            "type": "audio",
            "mimeType": mime_type,
            "data": base64.b64encode(data).decode("ascii"),
            "annotations": audience,
        }
    else:
        block = {
            "type": "resource",
            "resource": {
                "uri": url, "mimeType": mime_type, "blob": base64.b64encode(data).decode("ascii")
            },
            "annotations": audience,
        }
    response["result"]["content"].append(block)
    return response


def _media_filename(media: SavedMediaResult) -> str:
    suffix = {
        "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a",
        "audio/wav": "wav", "audio/flac": "flac", "video/mp4": "mp4",
        "video/webm": "webm", "video/quicktime": "mov",
    }.get(media.attachment.mime_type, "bin")
    return f"telegram-saved-{media.message_id}.{suffix}"


def _media_range(value: str | None, size: int) -> tuple[int, int]:
    if value is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=(\d{0,19})-(\d{0,19})", value, re.ASCII)
    if match is not None:
        first, last = match.groups()
        if first:
            start, end = int(first), min(int(last), size - 1) if last else size - 1
            if 0 <= start <= end:
                return start, end
        elif last and int(last) > 0:
            return max(size - int(last), 0), size - 1
    raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})


async def _media_read(
    settings: Settings, authorization: str, query: SavedMediaRequest
) -> tuple[SavedMediaResult, bytes | None]:
    try:
        payload = await _bridge_call(settings, MEDIA_TOOL, authorization, query)
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, str):
                if error in {"ru_scope_denied", "client_scope_denied", "saved_media_protected"}:
                    raise HTTPException(403)
                if error == "saved_media_reference_expired":
                    raise HTTPException(410)
                if error in {
                    "saved_history_message_not_found", "saved_media_unavailable",
                    "saved_media_reference_invalid",
                }:
                    raise HTTPException(404)
                raise HTTPException(502)
        result = SavedMediaResult.model_validate(payload)
        return result, result.validate_for(query)
    except (httpx.HTTPError, ValueError, CommandRuntimeError) as exc:
        raise HTTPException(502) from exc


async def saved_media_chunk_call(
    settings: Settings, request_id: Any, arguments: Any, authorization: str | None
) -> dict[str, Any]:
    if not product_available(settings):
        return _failure(request_id, "personal_product_disabled")
    try:
        query = SavedMediaPart.model_validate(arguments)
    except ValidationError:
        return _failure(request_id, "invalid_arguments")
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization,
            settings=settings,
            required_scope=PRODUCT_OWNER_SCOPE,
            alternative_scope=SAVED_MEDIA_SCOPE,
        )
    except McpOAuthError as exc:
        return personal_oauth_error(request_id, exc.error, PRODUCT_OWNER_SCOPE, settings)
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        return _failure(request_id, "ru_scope_denied")
    try:
        result, data = await _media_read(settings, authorization, query)
    except HTTPException as exc:
        code = {
            403: "saved_media_access_denied", 404: "saved_media_unavailable",
            410: "saved_media_reference_expired",
        }.get(exc.status_code, "personal_worker_unavailable")
        return _failure(request_id, code)
    if data is None:
        return _failure(request_id, "saved_media_unavailable")
    response = tool_result(
        {"offset": query.offset, "size": result.attachment.size},
        "Original media block",
        request_id,
    )
    response["result"]["_meta"] = {"base64": base64.b64encode(data).decode("ascii")}
    return response


async def download_saved_media(
    settings: Settings, *, message_id: int, attachment_ref: str,
    authorization: str | None, byte_range: str | None,
) -> StreamingResponse:
    if not product_available(settings):
        raise HTTPException(404)
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization,
            settings=settings,
            required_scope=PRODUCT_OWNER_SCOPE,
            alternative_scope=SAVED_MEDIA_SCOPE,
        )
    except McpOAuthError as exc:
        raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"}) from exc
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        raise HTTPException(403)
    try:
        query = SavedMediaRequest(message_id=message_id, attachment_ref=attachment_ref)
    except ValidationError as exc:
        raise HTTPException(404) from exc
    media, inline = await _media_read(settings, authorization, query)
    size = media.attachment.size
    start, end = _media_range(byte_range, size)
    if inline is not None:
        first = inline[start:end + 1]
    else:
        part = SavedMediaPart(
            message_id=message_id, attachment_ref=attachment_ref, offset=start,
            length=min(MEDIA_BLOCK, end - start + 1),
        )
        first_media, data = await _media_read(settings, authorization, part)
        if data is None or first_media.attachment != media.attachment:
            raise HTTPException(502)
        first = data
    first_block = first
    access = authorization

    async def blocks() -> AsyncIterator[bytes]:
        yield first_block
        offset = start + len(first_block)
        while offset <= end:
            part = SavedMediaPart(
                message_id=message_id, attachment_ref=attachment_ref, offset=offset,
                length=min(MEDIA_BLOCK, end - offset + 1),
            )
            current, data = await _media_read(settings, access, part)
            if data is None or current.attachment != media.attachment:
                raise RuntimeError("saved media changed during download")
            yield data
            offset += len(data)

    disposition = (
        "attachment" if media.attachment.mime_type == "application/octet-stream" else "inline"
    )
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'{disposition}; filename="{_media_filename(media)}"',
        "Content-Length": str(end - start + 1),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    if byte_range is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        blocks(), status_code=206 if byte_range is not None else 200,
        media_type=media.attachment.mime_type, headers=headers,
    )


async def _dialog_bridge_response(
    client: httpx.AsyncClient, settings: Settings, authorization: str,
    path: str, name: str, query: RxInput, *, exclude_unset: bool = False,
) -> httpx.Response:
    response = await client.post(
        BRIDGE_ORIGIN + path,
        headers={
            "Authorization": authorization,
            BRIDGE_HEADER: settings.gate_personal_product_bridge_token.get_secret_value(),
            **({HISTORY_ENTITIES_HEADER: "1"} if name == HISTORY_TOOL else {}),
        },
        json={
            "tool": name,
            "arguments": query.model_dump(mode="json", exclude_unset=exclude_unset),
        },
    )
    response.raise_for_status()
    return response


def group_directory_tools() -> list[dict[str, Any]]:
    output = GroupDirectoryPage.model_json_schema()
    definitions = output.pop("$defs")
    descriptions = {
        MEMBERS_TOOL: "Read members of an exact RU group or supergroup from the dialog catalog.",
        COMMON_GROUPS_TOOL: "Read groups the personal RU account shares with a selected person.",
    }
    return [{
        "name": name,
        "description": (
            descriptions[name] + " Use the catalog peer_ref on the first page; use next_cursor "
            "on later pages. Telegram may limit coverage. Only enrolled labels are visible. "
            "This tool reads metadata and cannot send Telegram messages."
        ),
        "inputSchema": GroupLookup.model_json_schema(),
        "outputSchema": {
            "type": "object", "$defs": definitions,
            "oneOf": [output, ERROR_SCHEMA, READ_RATE_LIMIT_SCHEMA],
        },
        "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": False,
        },
    } for name in GROUP_DIRECTORY_INPUTS]


def channel_tools() -> list[dict[str, Any]]:
    output = ChannelPage.model_json_schema()
    definitions = output.pop("$defs")
    descriptions = {
        CHANNEL_POSTS_TOOL: (
            "Read the latest posts for one to three explicitly selected RU broadcast "
            "subscriptions. Get the peer_refs from the dialog catalog. Results are grouped "
            "by channel."
        ),
        CHANNEL_SUMMARY_TOOL: (
            "Get sources for a summary of one selected RU channel. Pass its catalog peer_ref "
            "and an inclusive from and exclusive until with UTC offsets. Compose the summary "
            "only from sources with text_status available. State the requested period, observed "
            "coverage and post count. Cite each finding with its post link or message ID. "
            "For hidden text, report text_status and available metadata, and use the official "
            "Telegram link when present. Do not infer content from metadata."
        ),
    }
    return [{
        "name": name,
        "description": (
            descriptions[name] + " Pass only next_cursor as cursor to continue. "
            "This tool never sends or marks posts read."
        ),
        "inputSchema": model.model_json_schema(),
        "outputSchema": {
            "type": "object", "$defs": definitions,
            "oneOf": [output, ERROR_SCHEMA, READ_RATE_LIMIT_SCHEMA],
        },
        "securitySchemes": [{"type": "oauth2", "scopes": [PRODUCT_OWNER_SCOPE]}],
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": False,
        },
    } for name, model in CHANNEL_INPUTS.items()]


def _dialog_outcome_pending(
    request_id: Any, result_tool: str, query: RxInput,
) -> dict[str, Any]:
    arguments = query.model_dump(mode="json", include={"operation_id", "peer_id"})
    return tool_result(
        {"state": "unknown", "error": "ru_receipt_unconfirmed", "result_tool": result_tool,
         "result_arguments": arguments},
        "Исход уточняется. Прочитайте квитанцию той же операции через "
        f"{result_tool} с исходным operation_id. Не повторяйте отправку и не создавайте черновик.",
        request_id,
    )


def _dialog_rejected_before_dispatch(exc: httpx.HTTPError | ValueError | RecursionError) -> bool:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return True
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    # These are emitted by the RU bridge before handing off to the worker.
    details = {
        403: {"Forbidden"}, 404: {"Not Found"}, 413: {"MCP request is too large"},
        422: {"Unprocessable Entity", "Invalid JSON-RPC body"},
    }.get(exc.response.status_code)
    if details is None:
        return False
    try:
        body = exc.response.json()
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(body, dict) and set(body) == {"detail"}
        and isinstance(body["detail"], str) and body["detail"] in details
    )


_RU_SOURCE = "Telegram RU, полное соединение (MTProto)."
_OWNER_READ_HINT = (
    " По прямому запросу владельца укажите owner_view=true отдельно при чтении "
    "истории, поиске или открытии сообщения. Если в схеме нет owner_view, "
    "сообщите, что эта версия подключения не поддерживает режим владельца."
)


def _ru_history_note(query: HistoryQuery, page: McpHistoryPage) -> str:
    """Describe only the returned projection, never copy content into the summary."""
    if not page.items:
        return ""
    # Exact reads have no applied filters. A continuation inherits the original filters.
    owner = query.owner_view or page.applied.get("owner_view") is True
    hidden = [item for item in page.items if not (item.text or item.caption)]
    if not hidden:
        return ""
    note = (
        " На странице только метаданные."
        if len(hidden) == len(page.items) else " Для части сообщений текст не выдан."
    )
    if any(item.protected for item in hidden):
        note += " Содержимое защищённых или временных сообщений скрыто."
    if any(item.forwarded_from for item in hidden):
        note += " Текст пересланных сообщений скрыт."
    ordinary = [i for i in hidden if not i.protected and not i.forwarded_from]
    if not owner and any(
        i.chat.kind in {"person", "bot", "group", "supergroup"} and i.kind != "service"
        for i in ordinary
    ):
        note += " Режим владельца не выбран." + _OWNER_READ_HINT
    elif any(i.kind == "text" for i in ordinary):
        note += " Источник не предоставил текст в доступном режиме."
    if any(i.kind not in {"text", "service"} for i in ordinary):
        note += " Подпись к вложению не получена. Доступ к файлу проверяется отдельно."
    if any(i.kind == "service" for i in ordinary):
        note += " Служебные события выдаются без текста."
    return note


def _ru_history_result(
    request_id: Any, query: HistoryQuery, page: McpHistoryPage, stop: str | None,
) -> dict[str, Any]:
    note = _ru_history_note(query, page)
    page.expose_visibility(query.text is not None)
    if query.is_exact():
        summary = "Точное сообщение найдено." if page.items else "Сообщение не получено."
        if query.owner_view and page.items and page.items[0].link:
            summary += " Откройте точное сообщение в Telegram."
        return tool_result(
            page.model_dump(mode="json"), f"{_RU_SOURCE} {summary}{note}", request_id,
        )

    size = len(page.items)
    first_page_reached_count = query.cursor is None and size == query.count
    if page.coverage == "complete":
        if stop == "count_limit":
            page.coverage = "count_limit"
        elif stop != "complete" and size and (query.cursor or first_page_reached_count):
            # A legacy bridge used "complete" both for exhaustion and for count.
            # An empty continuation cannot reach count, since its cursor was issued below it.
            page.coverage = "unverified"

    if page.coverage == "complete" and page.state == "empty":
        summary = (
            "В оставшейся части диапазона совпадений нет. Проверка диапазона завершена."
            if query.cursor else "В выбранном диапазоне совпадений нет."
        )
    elif page.coverage == "count_limit":
        count = page.applied.get("count")
        summary = "Выдано запрошенное число сообщений."
        if type(count) is int:
            summary = f"Выдано запрошенное число сообщений — {count}."
            if count > size:
                summary += f" На этой странице — {size}."
    else:
        details = {
            "complete": "Выбранный диапазон проверен полностью.",
            "more": "Доступно продолжение по курсору.",
            "scan_limit": "Достигнут технический предел проверки истории.",
            "unverified": "Полнота проверки выбранного диапазона не подтверждена.",
        }
        prefix = (
            f"Выдано запрошенное число сообщений — {size}."
            if page.coverage == "unverified" and first_page_reached_count
            else f"Сообщений на странице истории RU — {size}."
        )
        summary = f"{prefix} {details[page.coverage]}"
    if page.visibility_note():
        if page.coverage == "complete":
            summary = f"Совпадений на последней странице — {size}."
        note += page.visibility_note()
    if page.resume_cursor:
        note += " Передайте resume_cursor в cursor для продолжения."
    return tool_result(
        page.model_dump(mode="json"), f"{_RU_SOURCE} {summary}{note}", request_id,
    )


async def dialog_product_call(
    settings: Settings, request_id: Any, name: str, arguments: Any, authorization: str | None,
) -> dict[str, Any]:
    is_by = name in BY_INPUTS
    is_group = name in GROUP_INPUTS
    is_owner_media = name in OWNER_MEDIA_INPUTS
    is_catalog = name == DIALOGS_TOOL
    is_directory = name in GROUP_DIRECTORY_INPUTS
    is_channel = name in CHANNEL_INPUTS
    is_history = name in {HISTORY_TOOL, INBOX_TOOL} or is_channel
    is_attachment = name == ATTACHMENT_TOOL
    interactive_read = is_catalog or is_directory or is_history or is_attachment
    is_ru_text = name in TEXT_INPUTS
    if (
        not product_available(settings)
        or (is_by and not settings.gate_personal_by_tools_enabled)
        or (is_group and not settings.gate_personal_group_tools_enabled)
        or (is_owner_media and not settings.gate_personal_owner_media_tools_enabled)
        or ((is_catalog or is_directory) and not settings.gate_personal_dialog_catalog_enabled)
        or ((is_history or is_attachment) and not settings.gate_personal_ru_history_enabled)
        or (is_ru_text and not settings.gate_personal_ru_text_enabled)
    ):
        return _failure(request_id, "personal_product_disabled")
    models: Mapping[str, type[RxInput]]
    if is_catalog:
        models, path, receipt_prefix, dialog = {DIALOGS_TOOL: DialogQuery}, DIALOGS_PATH, "", "RU"
    elif is_directory:
        models, path = GROUP_DIRECTORY_INPUTS, GROUP_DIRECTORY_PATH
        receipt_prefix, dialog = "", "RU"
    elif is_history:
        models = {HISTORY_TOOL: HistoryQuery, INBOX_TOOL: InboxQuery, **CHANNEL_INPUTS}
        path, receipt_prefix, dialog = HISTORY_PATH, "", "RU"
    elif is_attachment:
        models, path = {ATTACHMENT_TOOL: GroupAttachmentQuery}, HISTORY_PATH
        receipt_prefix, dialog = "", "RU"
    elif is_ru_text:
        models, path, receipt_prefix, dialog = TEXT_INPUTS, TEXT_PATH, "ru_text_", "RU"
    elif is_owner_media:
        models, path = OWNER_MEDIA_INPUTS, OWNER_MEDIA_PATH
        receipt_prefix, dialog = "media_", "RU owner media"
    elif is_group:
        models, path, receipt_prefix, dialog = GROUP_INPUTS, GROUP_BRIDGE_PATH, "group_", "RU group"
    elif is_by:
        models, path, receipt_prefix, dialog = BY_INPUTS, BY_BRIDGE_PATH, "by_", "RU ↔ BY"
    else:
        models, path, receipt_prefix, dialog = RX_INPUTS, RX_BRIDGE_PATH, "rx_", "RU ↔ RX"
    try:
        query: RxInput = models[name].model_validate(arguments)
    except ValidationError as exc:
        if name == TEXT_PREPARE and (reason := format_error(exc)):
            return tool_error_result(
                request_id=request_id, code="ru_text_format_invalid", message=reason,
                details={"sent": False, "reason": reason},
            )
        return _failure(request_id, "invalid_arguments")
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization, settings=settings, required_scope=PRODUCT_OWNER_SCOPE,
        )
    except McpOAuthError as exc:
        return personal_oauth_error(request_id, exc.error, PRODUCT_OWNER_SCOPE, settings)
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        return _failure(request_id, "ru_scope_denied")
    execute_result = DIALOG_EXECUTE_RESULTS.get(name)
    result_tool = name if name in DIALOG_RESULT_TOOLS else execute_result
    try:
        timeout = VIDEO_EXECUTE_TIMEOUT + 2 if name == VIDEO_EXECUTE else 27
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False,
        ) as client:
            response = await _dialog_bridge_response(
                client, settings, authorization, path, name, query,
                exclude_unset=is_catalog or is_history or is_attachment or name == TEXT_PREPARE,
            )
            payload = response.json()
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        if interactive_read:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}:
                return _failure(
                    request_id, "ru_bridge_access_denied",
                    message=(
                        "Gate не подтвердил доступ к RU Worker. Повторите после проверки доступа."
                    ),
                )
            return _failure(
                request_id, "ru_read_unavailable",
                message="RU Worker не ответил на чтение. Попытка завершена. Повторите позже.",
            )
        if result_tool and not (execute_result and _dialog_rejected_before_dispatch(exc)):
            return _dialog_outcome_pending(request_id, result_tool, query)
        return _failure(request_id, "rx_worker_unavailable")
    if not isinstance(payload, dict):
        if result_tool:
            return _dialog_outcome_pending(request_id, result_tool, query)
        return _failure(request_id, "rx_worker_unavailable")
    if is_attachment:
        code = payload.get("error")
        if isinstance(code, str) and code in ATTACHMENT_FAILURE_MESSAGES:
            return _failure(request_id, code, message=ATTACHMENT_FAILURE_MESSAGES[code])
        if payload.get("error") == "group_attachment_rate_limited":
            wait = payload.get("retry_after")
            if type(wait) is int and wait > 0:
                return tool_error_result(
                    request_id=request_id, code="group_attachment_rate_limited",
                    message=f"Чтение Telegram приостановлено. Повторить можно через {wait} сек.",
                    details={"sent": False, "retry_after": wait},
                )
        if "error" not in payload:
            try:
                media = GroupAttachmentMetadata.model_validate({
                    **payload,
                    "download_url": MCP_RESOURCE.removesuffix("/mcp") + ATTACHMENT_PATH,
                    "download_ref_header": ATTACHMENT_REF_HEADER,
                })
            except ValidationError:
                return _failure(request_id, "group_attachment_response_invalid")
            return tool_result(
                media.model_dump(mode="json"), "Доступен оригинал вложения Telegram RU.",
                request_id,
            )
    if is_catalog:
        if payload.get("error") == "dialog_catalog_rate_limited":
            wait = payload.get("retry_after")
            if type(wait) is int and wait > 0:
                return tool_error_result(
                    request_id=request_id, code="dialog_catalog_rate_limited",
                    message=f"Чтение Telegram приостановлено. Повторить можно через {wait} сек.",
                    details={"sent": False, "retry_after": wait},
                )
        if "error" not in payload:
            try:
                page = DialogPage.model_validate(payload)
            except ValidationError:
                return _failure(request_id, "dialog_catalog_response_invalid")
            text = (
                "Цель RU выбрана." if page.state == "selected"
                else f"Каталог RU: {len(page.items)}. Охват: {page.coverage}."
            )
            if page.scanned_total is not None:
                text += f" Просмотрено — {page.scanned_total}."
                if not page.items and page.coverage != "complete":
                    text += " В просмотренной части совпадений пока нет."
                if page.resume_cursor:
                    text += " Передайте resume_cursor в cursor для продолжения."
                elif page.next_cursor:
                    text += " Продолжите поиск с next_cursor."
            return tool_result(page.model_dump(mode="json"), f"{_RU_SOURCE} {text}", request_id)
    if is_directory:
        if payload.get("error") == "group_directory_rate_limited":
            wait = payload.get("retry_after")
            if type(wait) is int and wait > 0:
                return tool_error_result(
                    request_id=request_id, code="group_directory_rate_limited",
                    message=f"Чтение Telegram приостановлено. Повторить можно через {wait} сек.",
                    details={"sent": False, "retry_after": wait},
                )
        if "error" not in payload:
            try:
                directory_page = GroupDirectoryPage.model_validate(payload)
            except ValidationError:
                return _failure(request_id, "group_directory_response_invalid")
            states = {
                "ok": f"Найдено на странице: {len(directory_page.items)}.",
                "empty": "Список пуст.",
                "participants_hidden": "Telegram скрыл список участников.",
                "access_denied": "У RU нет доступа к запрошенному списку.",
                "group_migrated": "Группа перенесена. Выберите возвращённую супергруппу.",
            }
            return tool_result(
                directory_page.model_dump(mode="json"),
                f"{states[directory_page.state]} Охват: {directory_page.coverage}.",
                request_id,
            )
    if is_history:
        if name == HISTORY_TOOL and isinstance(query, HistoryQuery):
            code = payload.get("error")
            if code == "history_search_requires_control_dialog":
                message = f"{_RU_SOURCE} Поиск по тексту ограничен в выбранном диалоге."
                if not query.owner_view and not query.cursor:
                    message += _OWNER_READ_HINT
                return _failure(request_id, code, message=message)
            if code == "history_dialog_unavailable":
                return _failure(
                    request_id, code, message=f"{_RU_SOURCE} Доступ к диалогу не подтверждён.",
                )
            if code == "history_message_not_found":
                return _failure(request_id, code, message="Telegram не вернул выбранное сообщение.")
        if payload.get("error") == "history_rate_limited":
            wait = payload.get("retry_after")
            if type(wait) is int and wait > 0:
                return tool_error_result(
                    request_id=request_id, code="history_rate_limited",
                    message=f"Чтение Telegram приостановлено. Повторить можно через {wait} сек.",
                    details={"sent": False, "retry_after": wait},
                )
        if "error" not in payload:
            if name == INBOX_TOOL:
                try:
                    inbox = InboxPage.model_validate(payload)
                except ValidationError:
                    return _failure(request_id, "inbox_response_invalid")
                summary = {
                    "ok": (
                        f"Входящие RU — {len(inbox.items)}." if inbox.items
                        else "Просмотр выбранного периода завершён."
                    ),
                    "empty": "Входящих в проверенном периоде нет.",
                    "partial": (
                        f"Просмотрена часть выбранной истории RU. Записей — {len(inbox.items)}."
                    ),
                    "no_access": "Нет доступа к выбранным диалогам RU.",
                }
                if inbox.resume_cursor:
                    summary[inbox.state] += " Передайте resume_cursor в cursor для продолжения."
                return tool_result(inbox.model_dump(mode="json"), summary[inbox.state], request_id)
            if is_channel:
                try:
                    channel_page = ChannelPage.model_validate(payload)
                except ValidationError:
                    return _failure(request_id, "channel_response_invalid")
                return tool_result(
                    channel_page.model_dump(mode="json"),
                    f"Постов в просмотренной выборке RU: {channel_page.post_count}.",
                    request_id,
                )
            assert isinstance(query, HistoryQuery)
            try:
                history_page = McpHistoryPage.model_validate(payload)
            except ValidationError:
                return _failure(request_id, "history_response_invalid")
            return _ru_history_result(
                request_id, query, history_page, response.headers.get(HISTORY_STOP_HEADER),
            )
    if (
        is_ru_text and name not in DIALOG_RESULT_TOOLS
        and "operation_id" not in payload and "state" not in payload
        and payload.get("error") == "ru_text_rate_limited"
    ):
        wait = payload.get("retry_at") or payload.get("retry_after")
        if (type(wait) is int and wait > 0) or (
            isinstance(wait, str)
            and re.fullmatch(r"\d{4}-\d\d-\d\dT[0-9:.]{8,15}\+00:00", wait, re.ASCII)
        ):
            field = "retry_after" if type(wait) is int else "retry_at"
            return tool_error_result(
                request_id=request_id, code="ru_text_rate_limited",
                message=(
                    "Отправка приостановлена. Тот же запрос можно повторить "
                    f"после паузы ({wait})."
                ),
                details={"sent": False, field: wait},
            )
    operation_id = payload.get("operation_id")
    receipt = (
        (result_tool is not None or is_ru_text)
        and isinstance(operation_id, str)
        and re.fullmatch(receipt_prefix + r"[0-9a-f]{32}", operation_id) is not None
        and operation_id == getattr(query, "operation_id", operation_id)
        and (
            payload.get("state") in ("succeeded", "rejected", "unknown", "running")
            or (is_ru_text and payload.get("state") in ("prepared", "expired"))
        )
    )
    if result_tool and not receipt:
        code = payload.get("error")
        if (
            execute_result and "state" not in payload and "operation_id" not in payload
            and isinstance(code, str) and code in PRE_DISPATCH_ERRORS
        ):
            return _failure(request_id, code)
        return _dialog_outcome_pending(request_id, result_tool, query)
    if is_ru_text and result_tool and payload.get("state") == "succeeded":
        delivered = payload.get("telegram_message_ids")
        if (
            payload.get("error") is not None or not isinstance(delivered, list) or not delivered
            or any(type(message_id) is not int or message_id <= 0 for message_id in delivered)
        ):
            return _dialog_outcome_pending(request_id, result_tool, query)
    if "error" in payload and not receipt:
        code = payload["error"]
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code):
            code = "rx_worker_unavailable"
        if (interactive_read or is_ru_text) and code == "ru_session_login_required":
            return _failure(
                request_id, code,
                message="Личная сессия Telegram RU требует восстановления. "
                        "Повторите после восстановления сессии.",
            )
        if (
            (interactive_read or name in {
                TEXT_PREPARE, FORWARD_PREPARE, DOCUMENT_PREPARE, VIDEO_PREPARE,
            })
            and code in {"session_owner_unavailable", "telegram_connection_unavailable"}
        ):
            return _failure(
                request_id, code,
                message="Рабочая сессия Telegram RU занята или временно недоступна. "
                        "Повторите тот же запрос через несколько секунд.",
            )
        host = payload.get("work_file_host")
        if (
            name in {RX_PREPARE, OWNER_MEDIA_PREPARE, DOCUMENT_PREPARE, VIDEO_PREPARE}
            and code in {"rx_work_file_host_unconfigured", "rx_untrusted_work_file"}
            and isinstance(host, str)
            and valid_work_file_host(host)
        ):
            return tool_error_result(
                request_id=request_id,
                code=code,
                message=code,
                details={"sent": False, "work_file_host": host},
            )
        return _failure(request_id, code)
    if name in {RX_CHUNK, OWNER_MEDIA_CHUNK}:
        data = payload.pop("base64", None)
        if not isinstance(data, str):
            return _failure(request_id, "rx_attachment_unavailable")
        result = tool_result(payload, "Original Telegram file block", request_id)
        result["result"]["_meta"] = {"base64": data}
        return result
    payload.pop("verification", None)
    receipt_summary = f"{dialog}: {payload.get('state', 'ok')}"
    pending = receipt and payload.get("state") in ("unknown", "running")
    if receipt and is_ru_text and payload.get("action") == "forward":
        if payload["state"] == "prepared":
            receipt_summary = "Черновик нативной пересылки из Telegram RU готов."
        else:
            delivered = payload.get("telegram_message_ids")
            items = payload.get("items")
            if (
                not isinstance(delivered, list) or not isinstance(items, list)
                or (payload["state"] == "succeeded" and len(delivered) != len(items))
            ):
                if result_tool:
                    return _dialog_outcome_pending(request_id, result_tool, query)
                return _failure(request_id, "ru_forward_receipt_invalid")
            receipt_summary = f"Пересылка RU. Подтверждено {len(delivered)} из {len(items)}."
    if receipt and payload.get("action") in ("documents", "video"):
        video = payload["action"] == "video"
        delivered = payload.get("telegram_message_ids")
        items = payload.get("items")
        if (
            not isinstance(delivered, list) or not isinstance(items, list) or not items
            or (video and len(items) != 1)
            or (payload["state"] == "succeeded" and len(delivered) != len(items))
        ):
            if result_tool:
                return _dialog_outcome_pending(request_id, result_tool, query)
            return _failure(request_id, "ru_document_receipt_invalid")
        if video:
            receipt_summary = (
                "Черновик отправки видео из Telegram RU готов." if payload["state"] == "prepared"
                else f"Видео RU. Telegram подтвердил {len(delivered)} из 1."
            )
        elif payload["state"] == "prepared":
            receipt_summary = "Черновик отправки документов из Telegram RU готов."
        else:
            receipt_summary = f"Документы RU. Telegram подтвердил {len(delivered)} из {len(items)}."
    if pending:
        if payload.get("transfer_state") == "accepted":
            receipt_summary += " Telegram вернул ID. Сверка сообщения не завершена."
        receipt_summary += " Исход уточняется. Повторная отправка остановлена."
    result = tool_result(payload, receipt_summary, request_id)
    if name in {RX_OPEN, OWNER_MEDIA_OPEN}:
        result["result"]["_meta"] = {"media": payload}
    return result
