"""Scoped Gate MCP endpoint for inbox, drafts and explicit reply sending."""

from dataclasses import replace
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import (
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

import app.owner_tasks as owner_tasks
from app.api import acceptance_entry, emoji_tools, mtproto_mcp, owner_bonus
from app.api import mcp_reply_specs as reply_specs
from app.api import owner_tasks as owner_routes
from app.api.acceptance_scope import TrialScopeCheck
from app.api.deps import get_db_session
from app.api.emoji_catalog import for_markdown, is_owner
from app.api.health_routes import _get_worker_health_registry
from app.api.mcp_agent_reads import (
    _alpha_get_test_group_presence_tool_result,
    _alpha_get_webhook_status_tool_result,
    _alpha_list_installations_tool_result,
    _alpha_list_shadow_reviews_tool_result,
    _alpha_verify_review_replay_tool_result,
    _beta_export_space_checkpoint_tool_result,
    _beta_get_provider_probe_tool_result,
)
from app.api.mcp_dialog_errors import _dialog_context_error_result
from app.api.mcp_media import PREPARE_INPUT_SCHEMA as PREPARE_INPUT_SCHEMA
from app.api.mcp_media import PREVIEW_INPUT_SCHEMA as PREVIEW_INPUT_SCHEMA
from app.api.mcp_media import media_tool_result
from app.api.mcp_registry import ToolCall, ToolSpec, include_scopes, registry
from app.api.mcp_reply_context import (
    RU_BUSINESS_CHAT_SELECTOR_PATTERN as RU_BUSINESS_CHAT_SELECTOR_PATTERN,
)
from app.api.mcp_reply_context import (
    _format_reply_context_text as _format_reply_context_text,
)
from app.api.mcp_reply_context import (
    _get_reply_context_tool_result,
)
from app.api.mcp_reply_specs import READ_ONLY_TOOL_ANNOTATIONS
from app.api.mcp_results import JSONRPC_VERSION as JSONRPC_VERSION
from app.api.mcp_results import MCP_PROTOCOL_VERSION, read_mcp_payload
from app.api.mcp_results import bounded_limit as _bounded_limit
from app.api.mcp_results import jsonrpc_error as _jsonrpc_error
from app.api.mcp_results import jsonrpc_result as _jsonrpc_result
from app.api.mcp_results import tool_error_result as _tool_error_result
from app.api.mcp_results import tool_result as _tool_result
from app.api.mcp_schemas import MCP_TOOL_OUTPUT_SCHEMAS
from app.api.mcp_status import build_status_snapshot, format_status_text
from app.api.mcp_watch_voice_work import (
    SCOPE as WATCH_WORK_SCOPE,
)
from app.api.mcp_watch_voice_work import (
    TOOL_NAME as WATCH_WORK_TOOL_NAME,
)
from app.api.mcp_watch_voice_work import (
    submit_work_transcript,
    work_submit_tool,
)
from app.api.personal_command_mcp import (
    PERSONAL_COMMAND_SCOPES,
    personal_command_call,
    personal_command_tools,
)
from app.api.personal_event_mcp import EVENT_METHODS, event_mcp_call, events_available
from app.api.personal_product_mcp import (
    OWNER_MEDIA_UI_LEGACY_URIS,
    OWNER_MEDIA_UI_URI,
    PRODUCT_SCOPES,
    RX_MEDIA_UI_URI,
    SAVED_MEDIA_CHUNK_TOOL,
    SAVED_MEDIA_PATH,
    SAVED_MEDIA_UI_URI,
    dialog_product_call,
    download_saved_media,
    product_available,
    product_call,
    product_tools,
    saved_media_chunk_call,
    saved_media_html,
    saved_media_ui,
)
from app.api.personal_sender_mcp import sender_call, sender_tools
from app.api.routes import get_telegram_client
from app.api.ru_group_attachment import group_attachment_part_call
from app.application.alpha_group import AlphaInstallationState
from app.application.alpha_lifecycle import AlphaLifecycleError, AlphaLifecycleService
from app.application.alpha_owner_control import (
    AlphaOwnerAction,
    AlphaOwnerControlError,
    ControlAlphaInstallationCommand,
    alpha_installation_payload,
    control_alpha_installation,
)
from app.application.dialog_snapshots import (
    CONTEXT_CHANGED_REPLY_TEXT,
)
from app.application.dialog_snapshots import (
    REVISION_PATTERN as REVISION_PATTERN,
)
from app.application.dialog_snapshots import (
    SNAPSHOT_PATTERN as SNAPSHOT_PATTERN,
)
from app.application.document_formats import DOCUMENT_MIME_TYPES as DOCUMENT_MIME_TYPES
from app.application.inbox_projection import counterparty as _legacy_counterparty
from app.application.mcp_status import (
    serialize_connection_health as _legacy_serialize_connection_health,
)
from app.application.owner_reply_readiness import (
    OWNER_REPLY_READINESS_INPUT_SCHEMA as OWNER_REPLY_READINESS_INPUT_SCHEMA,
)
from app.application.owner_reply_readiness import (
    OWNER_REPLY_READINESS_SCOPE as OWNER_REPLY_READINESS_SCOPE,
)
from app.application.owner_reply_readiness import (
    OWNER_REPLY_READINESS_TOOL_NAME,
    OwnerReplyReadinessError,
    build_owner_reply_readiness,
)
from app.application.reply_documents import (
    PrepareReplyDocumentCommand,
    PrepareReplyDocumentService,
)
from app.application.reply_drafts import (
    ReplyDraftError,
    SaveReplyDraftCommand,
    SaveReplyDraftService,
)
from app.application.reply_sends import (
    ReplySendError,
    SendApprovedReplyCommand,
    SendApprovedReplyService,
)
from app.application.reply_sequences import (
    MAX_SEQUENCE_DRAFTS as MAX_SEQUENCE_DRAFTS,
)
from app.application.reply_sequences import (
    MIN_SEQUENCE_DRAFTS as MIN_SEQUENCE_DRAFTS,
)
from app.application.reply_sequences import (
    QueueApprovedReplySequenceCommand,
    QueueApprovedReplySequenceService,
    ReplySequenceError,
)
from app.application.telegram_emoji import HINT as _legacy_HINT
from app.application.telegram_rich import rich_content_schema as rich_content_schema
from app.core.config import Settings, get_settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.core.mcp_security import (
    AccessScope,
    Principal,
    bearer_token_matches,
    build_mcp_read_principal,
)
from app.infrastructure.alpha_lifecycle import SqlAlphaLifecycleRepository
from app.infrastructure.alpha_model_preflight import (
    AlphaModelPreflightError,
    run_alpha_model_preflight,
)
from app.infrastructure.alpha_owner_test_runtime import (
    AlphaOwnerTestRuntimeError,
    send_owner_test_review,
)
from app.infrastructure.mcp_inbox import (
    build_unanswered_list,
)
from app.infrastructure.mcp_inbox import (
    get_reply_context as get_reply_context,
)
from app.infrastructure.reply_documents import SqlReplyDocumentWriter
from app.infrastructure.reply_drafts import SqlReplyDraftWriter
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.infrastructure.reply_sequences import SqlReplySequenceWriter
from app.models.domain import (
    Account,
    Message,
    Project,
    ReplyDraft,
    ReplyTask,
    SendAttemptStatus,
)
from app.personal_telegram.by_contract import BY_INPUTS
from app.personal_telegram.by_reader_contract import BY_READER_INPUTS
from app.personal_telegram.dialog_catalog import DIALOGS_TOOL
from app.personal_telegram.group_contract import GROUP_INPUTS
from app.personal_telegram.group_directory import GROUP_DIRECTORY_INPUTS
from app.personal_telegram.owner_media_contract import OWNER_MEDIA_INPUTS
from app.personal_telegram.ru_channels import CHANNEL_INPUTS
from app.personal_telegram.ru_group_attachment import ATTACHMENT_PART_TOOL, ATTACHMENT_TOOL
from app.personal_telegram.ru_history import HISTORY_TOOL, INBOX_TOOL
from app.personal_telegram.ru_text_contract import TEXT_INPUTS
from app.personal_telegram.rx_contract import RX_INPUTS
from app.personal_telegram.sender_contract import SENDER_INPUTS
from app.services.telegram import TelegramClient

EMOJI_HINT = _legacy_HINT
_counterparty = _legacy_counterparty
_serialize_connection_health = _legacy_serialize_connection_health
router = APIRouter()
settings_dependency = Depends(get_settings)
db_session_dependency = Depends(get_db_session)
telegram_client_dependency = Depends(get_telegram_client)

JsonObject = dict[str, Any]

async def _status_result(call: ToolCall) -> JsonObject:
    arguments = call.arguments
    if "include_call_receipts" in arguments and (
        type(arguments["include_call_receipts"]) is not bool
        or set(arguments) != {"include_call_receipts"}
    ):
        return _jsonrpc_error(
            request_id=call.request_id, code=-32602, message="Invalid params"
        )
    snapshot, calls_reasons = await build_status_snapshot(
        session=call.session,
        settings=call.settings,
        principal=call.principal,
        protocol_version=MCP_PROTOCOL_VERSION,
        tool_names=MCP_LEGACY_STATUS_TOOL_NAMES,
        include_call_receipts=arguments.get("include_call_receipts") is True,
    )
    text = format_status_text(snapshot, calls_reasons)
    if call.trial_scope_hint is not None:
        text += f"\n- owner_trial_scope: {call.trial_scope_hint}"
    return _tool_result(snapshot, text, call.request_id)


STATUS_TOOLS = registry(
    ToolSpec(
        name="gate_get_status",
        version=1,
        title="Get Gate status",
        description="Return a scoped read-only Gate status snapshot.",
        input_schema={
            "type": "object",
            "properties": {"include_call_receipts": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
        output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_get_status"],
        visibility=lambda settings: True,
        enabled=lambda settings: True,
        scopes=("gate:status:read",),
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
        resource_uri=None,
        handler=_status_result,
    )
)


async def _call_list_unanswered(call: ToolCall) -> JsonObject:
    inbox = await build_unanswered_list(
        session=call.session,
        scope=call.principal.access_scope,
        limit=_bounded_limit(call.arguments.get("limit"), default=10, maximum=50),
    )
    return _tool_result(inbox, _format_unanswered_text(inbox), call.request_id)


async def _call_get_reply_context(call: ToolCall) -> JsonObject:
    return await _get_reply_context_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        settings=call.settings,
    )


async def _call_get_owner_reply_readiness(call: ToolCall) -> JsonObject:
    return await _owner_reply_readiness_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        request=call.request,
    )


async def _call_save_reply_draft(call: ToolCall) -> JsonObject:
    return await _save_reply_draft_tool_result(
        owner_catalog=is_owner(call.settings, call.principal),
        telegram=call.telegram,
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
    )


async def _call_prepare_reply_document(call: ToolCall) -> JsonObject:
    return await _prepare_reply_document_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        settings=call.settings,
    )


async def _call_prepare_reply_media(call: ToolCall) -> JsonObject:
    return await media_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        prepare=True,
    )


async def _call_preview_reply_media(call: ToolCall) -> JsonObject:
    return await media_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        prepare=False,
    )


async def _call_send_approved_reply(call: ToolCall) -> JsonObject:
    return await _send_approved_reply_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        telegram=call.telegram,
        settings=call.settings,
    )


async def _call_send_approved_document(call: ToolCall) -> JsonObject:
    return await _send_approved_document_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
        telegram=call.telegram,
        settings=call.settings,
    )


async def _call_queue_approved_reply_sequence(call: ToolCall) -> JsonObject:
    return await _queue_approved_reply_sequence_tool_result(
        request_id=call.request_id,
        arguments=call.arguments,
        principal=call.principal,
        session=call.session,
    )


async def _call_stop_reply_sequence(call: ToolCall) -> JsonObject:
    return await _stop_sequence_result(
        call.request_id, call.principal, call.arguments, call.session
    )


INBOX_TOOLS = reply_specs.inbox(
    list_unanswered=_call_list_unanswered, get_reply_context=_call_get_reply_context
)
READINESS_TOOLS = reply_specs.readiness(get_owner_reply_readiness=_call_get_owner_reply_readiness)
DRAFT_TOOLS = reply_specs.draft(save_reply_draft=_call_save_reply_draft)
DOCUMENT_TOOLS = reply_specs.document(prepare_reply_document=_call_prepare_reply_document)
MEDIA_TOOLS = reply_specs.media(
    prepare_reply_media=_call_prepare_reply_media, preview_reply_media=_call_preview_reply_media
)
DELIVERY_TOOLS = reply_specs.delivery(
    send_approved_reply=_call_send_approved_reply,
    send_approved_document=_call_send_approved_document,
    queue_approved_reply_sequence=_call_queue_approved_reply_sequence,
    stop_reply_sequence=_call_stop_reply_sequence,
)

REPLY_TOOLS = registry(
    *(
        spec
        for family in (
            INBOX_TOOLS,
            READINESS_TOOLS,
            DRAFT_TOOLS,
            DOCUMENT_TOOLS,
            MEDIA_TOOLS,
            DELIVERY_TOOLS,
        )
        for spec in family.values()
    )
)
MCP_TOOL_NAMES = [
    *STATUS_TOOLS,
    *REPLY_TOOLS,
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
# Preserve the closed status schema used by previously registered clients.
# This is a supported core subset; tools/list is the exhaustive current catalog.
MCP_LEGACY_STATUS_TOOL_NAMES = [
    name for name in MCP_TOOL_NAMES
    if (name not in STATUS_TOOLS or name == "gate_get_status")
    and name not in {
        "gate_stop_reply_sequence", OWNER_REPLY_READINESS_TOOL_NAME,
        "gate_prepare_reply_media", "gate_preview_reply_media",
    }
]
MCP_AUTH_MODE_TEMPORARY_BEARER = "temporary_bearer"
MCP_AUTH_MODE_OAUTH = "oauth"
MCP_TOOL_SCOPES = include_scopes({
    owner_tasks.NAME: owner_tasks.SCOPE,
    owner_bonus.NAME: owner_tasks.SCOPE,
    **dict.fromkeys(emoji_tools.TOOLS, emoji_tools.OWNER_SCOPE),
    WATCH_WORK_TOOL_NAME: WATCH_WORK_SCOPE,
    "gate_alpha_list_installations": "gate:status:read",
    "gate_alpha_get_webhook_status": "gate:status:read",
    "gate_alpha_control_installation": "gate:agents:manage",
    "gate_alpha_run_model_preflight": "gate:agents:manage",
    "gate_alpha_list_shadow_reviews": "gate:agents:manage",
    "gate_alpha_get_test_group_presence": "gate:agents:manage",
    "gate_alpha_send_review": "gate:messages:send",
    "gate_alpha_verify_review_replay": "gate:status:read",
    "gate_beta_export_space_checkpoint": "gate:agents:manage",
    "gate_beta_get_provider_probe": "gate:agents:manage",
}, registry(*STATUS_TOOLS.values(), *REPLY_TOOLS.values()))


# 24 MiB of image bytes expand to 32 MiB as base64. The remaining space
# covers captions, item metadata and the JSON-RPC envelope.
_MAX_MCP_BODY_BYTES = 34 * 1024 * 1024


async def _read_mcp_request(request: Request) -> JsonObject:
    return await read_mcp_payload(request, limit=_MAX_MCP_BODY_BYTES)


# The main app has its own MCP POST chain. Mount this GET independently.
saved_media_router = APIRouter()


@saved_media_router.get(
    SAVED_MEDIA_PATH + "/{message_id}/{attachment_ref}", include_in_schema=False
)
async def mcp_saved_media_download(
    message_id: int,
    attachment_ref: str,
    request: Request,
    settings: Settings = settings_dependency,
) -> Response:
    return await download_saved_media(
        settings,
        message_id=message_id,
        attachment_ref=attachment_ref,
        authorization=request.headers.get("Authorization"),
        byte_range=request.headers.get("Range"),
    )


router.include_router(saved_media_router)


@router.post("/mcp", name="mcp_endpoint")
async def _http_endpoint(
    request: Request,
    payload: Annotated[JsonObject, Depends(_read_mcp_request)],
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    settings: Settings = settings_dependency,
    session: AsyncSession = db_session_dependency,
    telegram: TelegramClient = telegram_client_dependency,
) -> JsonObject:
    """Require the ASGI request on HTTP, including when delegating to another family."""
    return await mcp_endpoint(
        payload=payload,
        request=request,
        authorization=authorization,
        settings=settings,
        session=session,
        telegram=telegram,
    )


async def mcp_endpoint(
    payload: Annotated[JsonObject, Depends(_read_mcp_request)],
    request: Request | None = None,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    settings: Settings = settings_dependency,
    session: AsyncSession = db_session_dependency,
    telegram: TelegramClient = telegram_client_dependency,
) -> JsonObject:
    """Handle contained reads and the provider-neutral ChatGPT OAuth contract."""

    _require_mcp_ready(settings)
    request_id = payload.get("id")
    method = payload.get("method")
    oauth_discovery = settings.mcp_auth_mode == MCP_AUTH_MODE_OAUTH
    if method == "initialize":
        if not oauth_discovery:
            await _require_mcp_principal(
                authorization=authorization,
                settings=settings,
                required_scope="gate:status:read",
            )
        return _jsonrpc_result(
            request_id=request_id,
            result={
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "serverInfo": {
                    "name": "gate",
                    "version": _commit(settings),
                },
                "capabilities": {
                    "tools": {},
                    **({"resources": {}} if product_available(settings) else {}),
                    **({"events": {}} if events_available(settings) else {}),
                },
            },
        )
    if isinstance(method, str) and method in EVENT_METHODS and events_available(settings):
        return await event_mcp_call(
            settings, request_id, method, payload.get("params"), authorization,
        )
    if method == "tools/list":
        if not oauth_discovery:
            await _require_mcp_principal(
                authorization=authorization,
                settings=settings,
                required_scope="gate:status:read",
            )
        return _jsonrpc_result(
            request_id=request_id,
            result={"tools": mcp_tool_catalog(settings)},
        )
    if method == "resources/list" and product_available(settings):
        resources = [saved_media_ui(), saved_media_ui(rx=True)]
        if settings.gate_personal_owner_media_tools_enabled:
            resources.append(saved_media_ui(owner=True))
        return _jsonrpc_result(request_id=request_id, result={"resources": resources})
    if method == "resources/read" and product_available(settings):
        params = payload.get("params")
        uris = [SAVED_MEDIA_UI_URI, RX_MEDIA_UI_URI]
        owner_uris = (OWNER_MEDIA_UI_URI, *OWNER_MEDIA_UI_LEGACY_URIS)
        if settings.gate_personal_owner_media_tools_enabled:
            uris.extend(owner_uris)
        uri = params.get("uri") if isinstance(params, dict) else None
        if uri not in uris:
            return _jsonrpc_error(request_id=request_id, code=-32002, message="Resource not found")
        rx = uri == RX_MEDIA_UI_URI
        owner = uri in owner_uris
        resource = saved_media_ui(rx=rx, owner=owner)
        content: dict[str, Any] = {
            "uri": uri,
            "mimeType": resource["mimeType"],
            "text": saved_media_html(rx=rx, owner=owner),
        }
        if owner:
            content["_meta"] = {"openai/widgetCSP": {"redirect_domains": [
                "https://chatgpt.com", "https://files.oaiusercontent.com",
            ]}}
        return _jsonrpc_result(
            request_id=request_id,
            result={"contents": [content]},
        )
    if method == "tools/call":
        params = payload.get("params")
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id=request_id, code=-32602, message="Invalid params")
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        if tool_name == acceptance_entry.NAME and acceptance_entry.configured(settings):
            return await acceptance_entry.call(
                request,
                request_id,
                settings,
                authorization,
                arguments,
                _resolve_workspace_principal,
            )
        if isinstance(tool_name, str) and tool_name in mtproto_mcp.TOOLS:
            return await mtproto_mcp.call(
                settings, request_id, tool_name, arguments, authorization, telegram, session,
            )
        if tool_name == ATTACHMENT_PART_TOOL:
            return await group_attachment_part_call(settings, request_id, arguments, authorization)
        if tool_name == SAVED_MEDIA_CHUNK_TOOL:
            return await saved_media_chunk_call(settings, request_id, arguments, authorization)
        if isinstance(tool_name, str) and (
            tool_name in SENDER_INPUTS or tool_name in BY_READER_INPUTS
        ):
            return await sender_call(settings, request_id, tool_name, arguments, authorization)
        if isinstance(tool_name, str) and (
            tool_name in RX_INPUTS or tool_name in BY_INPUTS or tool_name in GROUP_INPUTS
            or tool_name in OWNER_MEDIA_INPUTS
            or tool_name in {DIALOGS_TOOL, HISTORY_TOOL, INBOX_TOOL, ATTACHMENT_TOOL}
            or tool_name in TEXT_INPUTS
            or tool_name in GROUP_DIRECTORY_INPUTS or tool_name in CHANNEL_INPUTS
        ):
            return await dialog_product_call(
                settings, request_id, tool_name, arguments, authorization
            )
        if isinstance(tool_name, str) and tool_name in PRODUCT_SCOPES:
            return await product_call(settings, request_id, tool_name, arguments, authorization)
        if isinstance(tool_name, str) and tool_name in PERSONAL_COMMAND_SCOPES:
            return await personal_command_call(
                request=request,
                request_id=request_id,
                tool_name=tool_name,
                arguments=arguments,
                authorization=authorization,
                settings=settings,
            )
        if not isinstance(arguments, dict):
            arguments = {}
        if tool_name not in MCP_TOOL_SCOPES:
            return _jsonrpc_error(
                request_id=request_id,
                code=-32601,
                message=f"Unknown tool: {tool_name}",
            )
        check = (
            TrialScopeCheck()
            if tool_name == "gate_get_status" and acceptance_entry.configured(settings)
            else None
        )
        try:
            principal = await _require_mcp_principal(
                authorization=authorization,
                settings=settings,
                required_scope=MCP_TOOL_SCOPES[tool_name],
                session=session,
                **({"trial_check": check} if check is not None else {}),
            )
        except McpOAuthError as exc:
            return _oauth_required_tool_result(
                request_id=request_id,
                settings=settings,
                scope=MCP_TOOL_SCOPES[tool_name],
                error=exc.error,
                description=exc.description,
            )
        if tool_name in emoji_tools.TOOLS:
            return await emoji_tools.call(
                tool_name, request_id, arguments, principal, settings, session, telegram,
            )
        if tool_name == owner_bonus.NAME:
            return await owner_routes.sync(request_id, arguments, principal, settings, session)
        if tool_name == owner_tasks.NAME:
            return await owner_routes.work(
                request_id, arguments, principal, settings, session, telegram
            )
        spec = STATUS_TOOLS.get(tool_name) or REPLY_TOOLS.get(tool_name)
        if spec is not None:
            if not spec.enabled(settings):
                return _jsonrpc_error(
                    request_id=request_id, code=-32601, message=f"Unknown tool: {tool_name}"
                )
            return await spec.handler(ToolCall(
                request_id, arguments, principal, settings, session, request, telegram,
                trial_scope_hint=check.reason if check is not None else None,
            ))
        if tool_name == "gate_alpha_list_installations":
            return await _alpha_list_installations_tool_result(
                request_id=request_id,
                principal=principal,
                session=session,
            )
        if tool_name == "gate_alpha_get_webhook_status":
            return await _alpha_get_webhook_status_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
                settings=settings,
            )
        if tool_name == "gate_alpha_list_shadow_reviews":
            return await _alpha_list_shadow_reviews_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
            )
        if tool_name == "gate_alpha_get_test_group_presence":
            return await _alpha_get_test_group_presence_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
                settings=settings,
            )
        if tool_name == "gate_alpha_send_review":
            return await _alpha_send_review_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
                settings=settings,
                request=request,
            )
        if tool_name == "gate_alpha_verify_review_replay":
            return await _alpha_verify_review_replay_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
            )
        if tool_name == "gate_beta_export_space_checkpoint":
            return await _beta_export_space_checkpoint_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
            )
        if tool_name == "gate_beta_get_provider_probe":
            return await _beta_get_provider_probe_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
                settings=settings,
            )
        if tool_name == "gate_alpha_control_installation":
            return await _alpha_control_installation_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
            )
        if tool_name == "gate_alpha_run_model_preflight":
            return await _alpha_model_preflight_tool_result(
                request_id=request_id,
                arguments=arguments,
                principal=principal,
                session=session,
                settings=settings,
            )
        if tool_name == WATCH_WORK_TOOL_NAME:
            return await submit_work_transcript(
                request_id=request_id, arguments=arguments, principal=principal,
                session=session, settings=settings,
                publish_wake=getattr(request.app.state, "watch_update_wake", None)
                if request is not None else None,
            )
    if method == "notifications/initialized":
        if not oauth_discovery:
            await _require_mcp_principal(
                authorization=authorization,
                settings=settings,
                required_scope="gate:status:read",
            )
        return {"ok": True}
    return _jsonrpc_error(
        request_id=request_id,
        code=-32601,
        message=f"Method not found: {method}",
    )


def _require_mcp_ready(settings: Settings) -> None:
    if not settings.gate_mcp_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if settings.mcp_auth_mode not in {
        MCP_AUTH_MODE_TEMPORARY_BEARER,
        MCP_AUTH_MODE_OAUTH,
    }:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unsupported MCP authentication mode",
        )
    if settings.mcp_auth_mode == MCP_AUTH_MODE_OAUTH and not all(
        (
            settings.mcp_authorization_server,
            settings.mcp_public_resource_url,
            settings.mcp_oauth_jwks_url,
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MCP OAuth validation is not configured",
        )


async def _require_mcp_principal(
    *,
    authorization: str | None,
    settings: Settings,
    required_scope: str,
    session: AsyncSession | None = None,
    trial_check: TrialScopeCheck | None = None,
) -> Principal:
    if settings.mcp_auth_mode == MCP_AUTH_MODE_OAUTH:
        principal = await authenticate_mcp_oauth(
            authorization=authorization,
            settings=settings,
            required_scope=required_scope,
        )
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="MCP workspace access resolver requires a database session",
            )
        effective = await _resolve_workspace_principal(session=session, principal=principal)
        if trial_check is not None:
            trial_check.observe(settings, principal, effective)
        return effective
    if settings.mcp_auth_mode != MCP_AUTH_MODE_TEMPORARY_BEARER:
        raise HTTPException(status_code=503, detail="Unsupported MCP authentication mode")
    if not bearer_token_matches(authorization, settings.mcp_read_bearer_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="MCP bearer authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        principal = build_mcp_read_principal(
            workspace_id=settings.mcp_read_workspace_id,
            account_grants=settings.mcp_read_account_ids,
            project_grants=settings.mcp_read_project_ids,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MCP access scope is not configured",
        ) from exc
    if required_scope not in principal.scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="MCP bearer token does not grant the required scope",
        )
    return principal


async def _resolve_workspace_principal(
    *,
    session: AsyncSession,
    principal: Principal,
) -> Principal:
    """Resolve workspace grants within every signed OAuth restriction."""

    scope = principal.access_scope
    account_query = select(Account.id).where(
        Account.owner == scope.workspace_id,
        Account.is_active.is_(True),
        Account.read_enabled.is_(True),
    )
    if scope.account_ids_restricted:
        account_query = account_query.where(Account.id.in_(scope.account_ids))
    account_result = await session.execute(account_query)
    account_ids = frozenset(account_result.scalars())
    if not account_ids:
        raise McpOAuthError(
            error="insufficient_scope",
            description="The Gate workspace has no active readable accounts",
        )

    project_grants = union_all(
        select(Account.linked_project_id.label("project_id")).where(
            Account.id.in_(account_ids),
            Account.linked_project_id.is_not(None),
        ),
        select(Message.project_id.label("project_id")).where(
            Message.account_id.in_(account_ids),
        ),
        select(ReplyTask.project_id.label("project_id")).where(
            ReplyTask.account_id.in_(account_ids),
        ),
        select(ReplyDraft.project_id.label("project_id")).where(
            ReplyDraft.account_id.in_(account_ids),
        ),
    ).subquery()
    project_query = select(Project.id).where(
        Project.id.in_(select(project_grants.c.project_id)),
        Project.is_active.is_(True),
    )
    if scope.project_ids_restricted:
        project_query = project_query.where(Project.id.in_(scope.project_ids))
    project_result = await session.execute(project_query)
    project_ids = frozenset(project_result.scalars())
    if not project_ids:
        raise McpOAuthError(
            error="insufficient_scope",
            description="The Gate workspace has no active projects",
        )

    return replace(
        principal,
        access_scope=AccessScope(
            workspace_id=scope.workspace_id,
            account_ids=account_ids,
            project_ids=project_ids,
        ),
    )


async def _alpha_send_review_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
    request: Request | None = None,
) -> JsonObject:
    raw_ref = arguments.get("installation_ref")
    raw_turn = arguments.get("turn_ref")
    raw_digest = arguments.get("expected_candidate_sha256")
    if (
        not isinstance(raw_ref, str)
        or not isinstance(raw_turn, str)
        or not isinstance(raw_digest, str)
        or arguments.get("confirmed") is not True
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message=(
                "installation_ref, turn_ref, expected_candidate_sha256 "
                "and confirmed=true are required"
            ),
        )
    if isinstance(raw_ref, str) and raw_ref.startswith("aqub-"):
        return _tool_error_result(
            request_id=request_id,
            code="aqub_project_frozen",
            message="AQUB is frozen and disconnected from Gate",
        )

    try:
        async with httpx.AsyncClient() as http_client:
            payload = await send_owner_test_review(
                session=session,
                settings=settings,
                http_client=http_client,
                workspace_key=principal.access_scope.workspace_id,
                installation_ref=raw_ref,
                turn_ref=raw_turn,
                expected_candidate_sha256=raw_digest,
                confirmed=True,
            )
    except (AlphaOwnerTestRuntimeError, ValueError) as exc:
        await session.rollback()
        code = exc.code if isinstance(exc, AlphaOwnerTestRuntimeError) else str(exc)
        return _tool_error_result(
            request_id=request_id,
            code=code,
            message="Alpha owner-test delivery failed closed",
        )
    return _tool_result(
        payload,
        (
            f"Alpha review delivery: {payload['state']}; "
            f"replay={payload['replay']}"
        ),
        request_id,
    )


async def _alpha_control_installation_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
) -> JsonObject:
    raw_ref = arguments.get("installation_ref")
    raw_action = arguments.get("action")
    raw_state = arguments.get("expected_state")
    if (
        not isinstance(raw_ref, str)
        or not isinstance(raw_action, str)
        or not isinstance(raw_state, str)
        or arguments.get("confirmed") is not True
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message=(
                "installation_ref, action, expected_state and confirmed=true "
                "are required"
            ),
        )
    try:
        action = AlphaOwnerAction(raw_action)
        expected_state = AlphaInstallationState(raw_state)
    except ValueError:
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Unsupported Alpha action or expected state",
        )
    service = AlphaLifecycleService(SqlAlphaLifecycleRepository(session))
    try:
        installation = await control_alpha_installation(
            service,
            ControlAlphaInstallationCommand(
                workspace_key=principal.access_scope.workspace_id,
                installation_ref=raw_ref,
                action=action,
                expected_state=expected_state,
                confirmed=True,
            ),
        )
        await session.commit()
    except (AlphaLifecycleError, AlphaOwnerControlError, ValueError) as exc:
        await session.rollback()
        code = getattr(exc, "code", "alpha_owner_control_failed")
        return _tool_error_result(
            request_id=request_id,
            code=code,
            message=code,
        )
    payload: JsonObject = {
        "action": action.value,
        "installation": alpha_installation_payload(installation),
    }
    return _tool_result(
        payload,
        f"Alpha {payload['installation']['group_label']}: "
        f"{payload['installation']['state']}",
        request_id,
    )


async def _alpha_model_preflight_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
) -> JsonObject:
    if arguments.get("confirmed") is not True:
        return _tool_error_result(
            request_id=request_id,
            code="alpha_provider_preflight_confirmation_required",
            message="confirmed=true is required",
        )
    try:
        async with httpx.AsyncClient() as http_client:
            preflight = await run_alpha_model_preflight(
                session,
                settings=settings,
                http_client=http_client,
                workspace_key=principal.access_scope.workspace_id,
            )
    except AlphaModelPreflightError as exc:
        await session.rollback()
        return _tool_error_result(
            request_id=request_id,
            code=exc.code,
            message=exc.code,
        )
    payload = {"preflight": preflight}
    return _tool_result(
        payload,
        f"Alpha provider preflight: {preflight['state']}",
        request_id,
    )


def mcp_tool_catalog(settings: Settings) -> list[JsonObject]:
    """Build the descriptors advertised by tools/list for the given settings."""
    return [
        *(_registered_tool(settings, spec) for spec in STATUS_TOOLS.values()
          if spec.visibility(settings)),
        *(_registered_tool(settings, spec) for spec in INBOX_TOOLS.values()
          if spec.visibility(settings)),
        *(
            [_with_security_scheme(
                tool=dict(owner_tasks.TOOL), settings=settings, scope=owner_tasks.SCOPE
            )]
            if settings.mcp_auth_mode == MCP_AUTH_MODE_OAUTH and owner_routes.configured(settings)
            else []
        ),
        *(
            [_with_security_scheme(
                tool=dict(owner_bonus.TOOL), settings=settings, scope=owner_tasks.SCOPE
            )]
            if settings.mcp_auth_mode == MCP_AUTH_MODE_OAUTH and owner_routes.configured(settings)
            and owner_bonus.binding(settings.gate_owner_task_grant.get_secret_value())
            else []
        ),
        *work_submit_tool(settings),
        *(_registered_tool(settings, spec) for spec in READINESS_TOOLS.values()
          if spec.visibility(settings)),
        *(_registered_tool(settings, spec) for spec in DRAFT_TOOLS.values()
          if spec.visibility(settings)),
        *(_registered_tool(settings, spec) for spec in DOCUMENT_TOOLS.values()
          if spec.visibility(settings)),
        *(_registered_tool(settings, spec) for spec in MEDIA_TOOLS.values()
          if spec.visibility(settings)),
        *(_registered_tool(settings, spec) for spec in DELIVERY_TOOLS.values()
          if spec.visibility(settings)),
        _gate_alpha_list_installations_tool(settings),
        _gate_alpha_get_webhook_status_tool(settings),
        _gate_alpha_control_installation_tool(settings),
        _gate_alpha_run_model_preflight_tool(settings),
        _gate_alpha_list_shadow_reviews_tool(settings),
        _gate_alpha_get_test_group_presence_tool(settings),
        _gate_alpha_send_review_tool(settings),
        _gate_alpha_verify_review_replay_tool(settings),
        _gate_beta_export_space_checkpoint_tool(settings),
        _gate_beta_get_provider_probe_tool(settings),
        *personal_command_tools(settings),
        *product_tools(settings),
        *sender_tools(settings),
        *mtproto_mcp.tools(settings),
        *emoji_tools.tools(settings),
        *acceptance_entry.descriptors(settings),
    ]


def _registered_tool(settings: Settings, spec: ToolSpec) -> JsonObject:
    tool = _with_security_scheme(tool=spec.descriptor(), settings=settings, scope=spec.scopes[0])
    if spec.resource_uri is not None:
        tool.setdefault("_meta", {})["ui"] = {"resourceUri": spec.resource_uri}
    return tool


def _gate_status_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, STATUS_TOOLS["gate_get_status"])


def _gate_beta_export_space_checkpoint_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_beta_export_space_checkpoint",
        "title": "Export encrypted Beta Space checkpoint",
        "description": (
            "After exact owner confirmation, read one active Beta Space context "
            "stream and return only its X25519/AES-256-GCM encrypted portable "
            "checkpoint. It exposes no plaintext, Telegram IDs or identities "
            "and does not advance the export cursor."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "installation_ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": ["installation_ref", "confirmed"],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_beta_export_space_checkpoint"
        ],
        "annotations": READ_ONLY_TOOL_ANNOTATIONS,
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:agents:manage",
    )


def _gate_beta_get_provider_probe_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_beta_get_provider_probe",
        "title": "Probe the Beta provider",
        "description": (
            "After exact owner confirmation, read the configured Beta bot and "
            "webhook state. New Wedding binding creation stays disabled until "
            "immutable expected chat and owner identifiers exist; this tool returns "
            "no Telegram identifiers or payloads, records no consent, and sends "
            "no message."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": ["confirmed"],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_beta_get_provider_probe"
        ],
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:agents:manage",
    )


def _gate_alpha_list_installations_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_list_installations",
        "title": "List Alpha groups",
        "description": (
            "List owner-visible Alpha installations by group label and opaque "
            "reference; never exposes Telegram group IDs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_list_installations"
        ],
        "annotations": READ_ONLY_TOOL_ANNOTATIONS,
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:status:read",
    )


def _gate_alpha_get_webhook_status_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_get_webhook_status",
        "title": "Check Alpha webhook status",
        "description": (
            "After exact owner confirmation, call Telegram Bot API "
            "getWebhookInfo once for the configured Alpha bot and return only "
            "redacted webhook status. It cannot send messages, read history or "
            "participants, or change the webhook or installation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "installation_ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": ["installation_ref", "confirmed"],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_get_webhook_status"
        ],
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:status:read",
    )


def _gate_alpha_list_shadow_reviews_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_list_shadow_reviews",
        "title": "Review Alpha shadow proposals",
        "description": (
            "List model-backed Alpha proposals from approved groups for owner "
            "review. It never exposes Telegram IDs and never delivers messages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 20,
                }
            },
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_list_shadow_reviews"
        ],
        "annotations": READ_ONLY_TOOL_ANNOTATIONS,
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:agents:manage",
    )


def _gate_alpha_get_test_group_presence_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_get_test_group_presence",
        "title": "Check owner-only Alpha test group",
        "description": (
            "After owner confirmation, inspect only the aggregate member count for "
            "one approved Alpha test-group installation. It never exposes identities "
            "and pauses the installation unless the group remains owner-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "installation_ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": ["installation_ref", "confirmed"],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_get_test_group_presence"
        ],
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:agents:manage",
    )


def _gate_alpha_send_review_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_send_review",
        "title": "Send one exact Alpha review",
        "description": (
            "Send one exact model proposal only after rechecking that the approved "
            "test group still contains only the owner and bot. The same confirmed "
            "surface also admits the single bounded, idempotent AQUB General Cube "
            "release replay selector."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "installation_ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
                "turn_ref": {"type": "string", "format": "uuid"},
                "expected_candidate_sha256": {
                    "type": "string",
                    "minLength": 64,
                    "maxLength": 64,
                },
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": [
                "installation_ref",
                "turn_ref",
                "expected_candidate_sha256",
                "confirmed",
            ],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_send_review"],
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:messages:send",
    )


def _gate_alpha_verify_review_replay_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_verify_review_replay",
        "title": "Verify one stored Alpha replay",
        "description": (
            "Read one exact already-persisted terminal Alpha delivery receipt. "
            "It cannot call Telegram or any provider, create delivery records, "
            "or mutate installation state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "installation_ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
                "turn_ref": {"type": "string", "format": "uuid"},
                "expected_candidate_sha256": {
                    "type": "string",
                    "minLength": 64,
                    "maxLength": 64,
                },
            },
            "required": [
                "installation_ref",
                "turn_ref",
                "expected_candidate_sha256",
            ],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_verify_review_replay"
        ],
        "annotations": READ_ONLY_TOOL_ANNOTATIONS,
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:status:read",
    )


def _gate_alpha_control_installation_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_control_installation",
        "title": "Approve, pause or resume Alpha group",
        "description": (
            "Apply one confirmed approve/pause/resume action to the exact "
            "installation reference returned by Gate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "installation_ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
                "action": {
                    "type": "string",
                    "enum": ["approve", "pause", "resume"],
                },
                "expected_state": {
                    "type": "string",
                    "enum": ["pending_approval", "active", "paused"],
                },
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": [
                "installation_ref",
                "action",
                "expected_state",
                "confirmed",
            ],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_control_installation"
        ],
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:agents:manage",
    )


def _gate_alpha_run_model_preflight_tool(settings: Settings) -> JsonObject:
    tool = {
        "name": "gate_alpha_run_model_preflight",
        "title": "Run Alpha provider preflight",
        "description": (
            "Run the one-shot synthetic OpenAI preflight only after billing is "
            "confirmed ready. It never sends group content or Telegram messages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirmed": {"type": "boolean", "const": True},
            },
            "required": ["confirmed"],
            "additionalProperties": False,
        },
        "outputSchema": MCP_TOOL_OUTPUT_SCHEMAS[
            "gate_alpha_run_model_preflight"
        ],
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    }
    return _with_security_scheme(
        tool=tool,
        settings=settings,
        scope="gate:agents:manage",
    )


def _gate_list_unanswered_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, INBOX_TOOLS["gate_list_unanswered"])


def _gate_get_reply_context_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, INBOX_TOOLS["gate_get_reply_context"])


def _gate_owner_reply_readiness_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, READINESS_TOOLS["gate_get_owner_reply_readiness"])


async def _owner_reply_readiness_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
    request: Request | None,
) -> JsonObject:
    alias = arguments.get("account_alias")
    recipient = arguments.get("recipient_chat_id")
    message_id = arguments.get("provider_message_id")
    if (
        set(arguments) - {"account_alias", "recipient_chat_id", "provider_message_id"}
        or not isinstance(alias, str)
        or alias not in ("RU", "BY")
        or not isinstance(recipient, str)
        or ("provider_message_id" in arguments and not isinstance(message_id, str))
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Exact owner account and recipient metadata are required",
        )
    try:
        content = await build_owner_reply_readiness(
            session=session,
            principal=principal,
            account_alias=alias,
            recipient_chat_id=recipient,
            provider_message_id=message_id,
            worker_registry=_get_worker_health_registry(request) if request is not None else None,
        )
    except OwnerReplyReadinessError as exc:
        return _tool_error_result(request_id=request_id, code=exc.code, message=exc.message)
    return _tool_result(
        content,
        "Exact owner reply metadata observed. No content read, "
        "provider call or mutation performed.",
        request_id,
    )


def _gate_save_reply_draft_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, DRAFT_TOOLS["gate_save_reply_draft"])


def _gate_send_approved_reply_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, DELIVERY_TOOLS["gate_send_approved_reply"])


def _gate_prepare_reply_document_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, DOCUMENT_TOOLS["gate_prepare_reply_document"])


def _gate_send_approved_document_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, DELIVERY_TOOLS["gate_send_approved_document"])


def _gate_stop_reply_sequence_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, DELIVERY_TOOLS["gate_stop_reply_sequence"])


async def _stop_sequence_result(
    request_id: Any, principal: Principal, arguments: JsonObject, session: AsyncSession,
) -> JsonObject:
    from pydantic import ValidationError

    from app.infrastructure.reply_sequence_stop import StopRequest, Unavailable, stop

    try:
        request = StopRequest.model_validate(arguments)
    except ValidationError:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments", message="Select one exact sequence",
        )
    try:
        result = await stop(session, principal, request)
        await session.commit()
    except Unavailable:
        await session.rollback()
        return _tool_error_result(
            request_id=request_id, code="sequence_unavailable", message="Sequence unavailable",
        )
    note = {
        "sent": "Все отправки подтверждены.",
        "replaced": "Серия заменена. Продолжение не остановлено.",
        "stopped": "Остановка зафиксирована. Начатый запрос может завершиться позже.",
    }[result["state"]]
    return _tool_result(result, (
        f"{note} Подтверждено {result['sent_count']}. Остановлено {result['stopped_count']}. "
        f"В работе {result['in_flight_count']}. Неизвестно {result['unknown_count']}. "
        f"Ошибок {result['failed_count']}."
    ), request_id)


def _gate_queue_approved_reply_sequence_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, DELIVERY_TOOLS["gate_queue_approved_reply_sequence"])


async def _save_reply_draft_tool_result(
    *,
    owner_catalog: bool = False,
    telegram: TelegramClient | None = None,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
) -> JsonObject:
    if arguments.keys() - {
        "expected_context_snapshot",
        "expected_context_revision",
        "task_id",
        "text",
        "text_format",
        "rich_content",
        "follow_up",
    }:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments",
            message="Unknown arguments are not supported",
        )
    raw_task_id = arguments.get("task_id")
    raw_text = arguments.get("text", "" if arguments.get("text_format") == "rich" else None)
    raw_follow_up = arguments.get("follow_up", False)
    text_format = arguments.get("text_format")
    revision = arguments.get("expected_context_revision")
    if (
        not isinstance(raw_task_id, str)
        or not isinstance(raw_text, str)
        or not isinstance(raw_follow_up, bool)
        or ("expected_context_revision" in arguments and not isinstance(revision, str))
        or ("rich_content" in arguments and text_format != "rich")
        or ("text_format" in arguments and text_format not in ("plain", "markdown", "rich"))
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="task_id and text are required; follow_up must be boolean",
        )
    try:
        task_id = UUID(raw_task_id)
    except ValueError:
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="task_id must be a UUID",
        )

    service = SaveReplyDraftService(
        SqlReplyDraftWriter(session),
        emojis=await for_markdown(arguments, telegram, session if owner_catalog else None),
    )
    try:
        saved = await service.execute(
            SaveReplyDraftCommand(
                principal=principal,
                task_id=task_id,
                expected_context_snapshot=arguments.get("expected_context_snapshot"),
                expected_context_revision=revision,
                text=raw_text,
                follow_up=raw_follow_up,
                text_format=text_format,
                rich_content=arguments.get("rich_content"),
            )
        )
    except ReplyDraftError as exc:
        if exc.code in {"context_changed", "context_snapshot_required", "context_unavailable"}:
            return await _dialog_context_error_result(
                request_id=request_id, code=exc.code, message=exc.message,
                principal=principal, session=session, task_id=task_id,
            )
        return _tool_error_result(
            request_id=request_id,
            code=exc.code,
            message=exc.message,
        )
    await session.commit()
    content = {
        "draft_id": str(saved.draft_id),
        "draft_ref": str(saved.draft_id)[:8],
        "task_id": str(saved.task_id),
        "account_id": str(saved.account_id),
        "project_id": str(saved.project_id),
        "account": {
            "alias": saved.account_alias,
            "label": saved.account_label,
        },
        "recipient_chat_id": saved.recipient_chat_id,
        "status": saved.status,
        "text": saved.text,
        **({"formatting": saved.formatting.to_dict()} if saved.formatting else {}),
        "sent": False,
        "approval_required": True,
        "send_available": True,
        "confirmation": {
            **({"expected_payload_sha256": saved.formatting.payload_sha256}
               if saved.formatting else {}),
            "expected_account": saved.account_label,
            "expected_recipient_chat_id": saved.recipient_chat_id,
        },
    }
    return _tool_result(
        content,
        (
            f"Draft saved: {content['draft_ref']}\n"
            f"Account: {saved.account_label}\n"
            f"Recipient chat: {saved.recipient_chat_id}\n"
            + ("Not sent. Show exact text and formatting preview; "
               "confirm its hash, account and recipient."
               if saved.formatting else
               "Not sent. Show exact text, account and recipient before confirmation.")
        ),
        request_id,
    )


async def _send_approved_reply_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
    telegram: TelegramClient,
    settings: Settings,
) -> JsonObject:
    if arguments.keys() - {
        'draft_id',
        'sequence_id',
        'confirmed',
        'expected_account',
        'expected_recipient_chat_id',
        'expected_payload_sha256',
        'expected_media_package_sha256',
        'execution_id',
    }:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments",
            message="Unknown arguments are not supported",
        )
    expected_payload_sha256 = arguments.get("expected_payload_sha256")
    if "expected_payload_sha256" in arguments and not isinstance(expected_payload_sha256, str):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="expected_payload_sha256 must be a SHA-256 string",
        )
    expected_media_package_sha256 = arguments.get("expected_media_package_sha256")
    execution_id = arguments.get("execution_id")
    for key in ("expected_media_package_sha256", "execution_id", "sequence_id"):
        if key in arguments and not isinstance(arguments[key], str):
            return _tool_error_result(
                request_id=request_id, code="invalid_arguments", message=f"{key} must be a string"
            )
    raw_draft_id = arguments.get("draft_id")
    confirmed = arguments.get("confirmed")
    expected_account = arguments.get("expected_account")
    expected_recipient = arguments.get("expected_recipient_chat_id")
    if (
        not isinstance(raw_draft_id, str)
        or not isinstance(confirmed, bool)
        or not isinstance(expected_account, str)
        or not isinstance(expected_recipient, str)
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message=(
                "draft_id, confirmed, expected_account and "
                "expected_recipient_chat_id are required"
            ),
        )
    try:
        draft_id = UUID(raw_draft_id)
        sequence_id = UUID(arguments["sequence_id"]) if "sequence_id" in arguments else None
    except ValueError:
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="draft_id and sequence_id must be UUIDs",
        )

    service = SendApprovedReplyService(
        SqlTelegramReplySender(
            session=session,
            telegram=telegram,
            settings=settings,
        )
    )
    try:
        sent = await service.execute(
            SendApprovedReplyCommand(
                principal=principal,
                draft_id=draft_id,
                expected_payload_sha256=expected_payload_sha256,
                expected_media_package_sha256=expected_media_package_sha256,
                execution_id=execution_id,
                sequence_id=sequence_id,
                confirmed=confirmed,
                expected_account=expected_account,
                expected_recipient_chat_id=expected_recipient,
            )
        )
    except ReplySendError as exc:
        if exc.code in {"context_changed", "context_snapshot_required", "context_unavailable"}:
            return await _dialog_context_error_result(
                request_id=request_id, code=exc.code, message=exc.message,
                principal=principal, session=session, draft_id=draft_id,
            )
        return _tool_error_result(
            request_id=request_id,
            code=exc.code,
            message=exc.message,
            details={"sent": False} if exc.code == "sequence_not_due" else None,
        )

    content = {
        "attempt_id": str(sent.attempt_id),
        "attempt_ref": str(sent.attempt_id)[:8],
        "draft_id": str(sent.draft_id),
        "task_id": str(sent.task_id),
        "account_id": str(sent.account_id),
        "project_id": str(sent.project_id),
        "account": {
            "alias": sent.account_alias,
            "label": sent.account_label,
        },
        "recipient_chat_id": sent.recipient_chat_id,
        "status": sent.status,
        "sent": sent.sent,
        "idempotent_replay": sent.idempotent_replay,
        **({"delivery_mode": sent.delivery_mode, "draft_revision": sent.draft_revision,
            "runtime_revision": sent.runtime_revision, "reservation_time": sent.reservation_time}
           if sent.delivery_mode == "rich" else {}),
        **({"payload_sha256": sent.payload_sha256} if sent.payload_sha256 is not None else {}),
        "provider_message_id": sent.provider_message_id,
        "error_code": sent.error_code,
        "error_detail": sent.error_detail,
    }
    if sent.media is not None:
        content["media"] = sent.media
        content.update(
            delivery_mode=sent.delivery_mode,
            draft_revision=sent.draft_revision,
            runtime_revision=sent.runtime_revision,
            reservation_time=sent.reservation_time,
        )
    if sent.sent:
        text = (
            f"Reply sent through {sent.account_label} to chat "
            f"{sent.recipient_chat_id}. Attempt: {str(sent.attempt_id)[:8]}."
        )
    elif sent.status == SendAttemptStatus.FAILED.value and sent.error_code == "context_changed":
        text = CONTEXT_CHANGED_REPLY_TEXT
    else:
        text = (
            f"Reply was not confirmed as sent. Status: {sent.status}. "
            f"Account: {sent.account_label}. Attempt: {str(sent.attempt_id)[:8]}. "
            "Do not retry this draft automatically."
        )
    return _tool_result(content, text, request_id)


async def _prepare_reply_document_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
) -> JsonObject:
    if arguments.keys() - {
        "expected_context_snapshot",
        'task_id',
        'filename',
        'media_type',
        'content_base64',
        'expected_sha256',
        'caption',
        'caption_format',
        'follow_up',
    }:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments",
            message="Unknown arguments are not supported",
        )
    if not settings.gate_document_send_enabled:
        return _tool_error_result(
            request_id=request_id,
            code="document_send_disabled",
            message="Business document preparation is disabled",
        )
    fields = (
        "task_id", "filename", "media_type", "content_base64", "expected_sha256"
    )
    if any(not isinstance(arguments.get(key), str) for key in fields):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Task and exact document metadata are required",
        )
    caption = arguments.get("caption", "")
    caption_format = arguments.get("caption_format")
    follow_up = arguments.get("follow_up", False)
    if caption_format == "rich":
        return _tool_error_result(
            request_id=request_id,
            code="rich_surface_unsupported",
            message="Rich document captions are unsupported in sprint 1",
        )
    if (
        not isinstance(caption, str)
        or type(follow_up) is not bool
        or ("caption_format" in arguments and caption_format not in ("plain", "markdown"))
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Caption and follow_up must have the correct types",
        )
    try:
        task_id = UUID(arguments["task_id"])
    except ValueError:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments", message="task_id must be UUID"
        )
    try:
        prepared = await PrepareReplyDocumentService(
            SqlReplyDocumentWriter(session)
        ).execute(
            PrepareReplyDocumentCommand(
                principal=principal,
                task_id=task_id,
                expected_context_snapshot=arguments.get("expected_context_snapshot"),
                filename=arguments["filename"],
                media_type=arguments["media_type"],
                content_base64=arguments["content_base64"],
                expected_sha256=arguments["expected_sha256"],
                caption=caption,
                caption_format=caption_format,
                follow_up=follow_up,
            )
        )
    except ReplyDraftError as exc:
        if exc.code in {"context_changed", "context_snapshot_required", "context_unavailable"}:
            return await _dialog_context_error_result(
                request_id=request_id, code=exc.code, message=exc.message,
                principal=principal, session=session, task_id=task_id,
            )
        return _tool_error_result(
            request_id=request_id, code=exc.code, message=exc.message
        )
    await session.commit()
    content = {
        "draft_id": str(prepared.draft_id),
        "task_id": str(prepared.task_id),
        "account": prepared.account_label,
        "recipient_chat_id": prepared.recipient_chat_id,
        "filename": prepared.filename,
        "media_type": prepared.media_type,
        "size_bytes": prepared.size_bytes,
        "sha256": prepared.sha256,
        "caption": prepared.caption,
        **({"formatting": prepared.formatting.to_dict()} if prepared.formatting else {}),
        "sent": False,
        "approval_required": True,
    }
    return _tool_result(
        content,
        (
            f"Document prepared; not sent. Account {prepared.account_label}; "
            f"recipient {prepared.recipient_chat_id}; file {prepared.filename}; "
            f"mode document (original file); MIME {prepared.media_type}; "
            f"size {prepared.size_bytes}; "
            f"SHA-256 {prepared.sha256}; caption {prepared.caption!r}. "
            "Show these exact values to Mark for confirmation."
        ),
        request_id,
    )


async def _send_approved_document_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
    telegram: TelegramClient,
    settings: Settings,
) -> JsonObject:
    if arguments.keys() - {
        'draft_id',
        'confirmed',
        'expected_account',
        'expected_recipient_chat_id',
        'expected_document_filename',
        'expected_document_size_bytes',
        'expected_document_sha256',
        'expected_document_caption',
        'expected_payload_sha256',
    }:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments",
            message="Unknown arguments are not supported",
        )
    expected_payload_sha256 = arguments.get("expected_payload_sha256")
    if "expected_payload_sha256" in arguments and not isinstance(expected_payload_sha256, str):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="expected_payload_sha256 must be a SHA-256 string",
        )
    names = (
        "draft_id", "expected_account", "expected_recipient_chat_id",
        "expected_document_filename", "expected_document_sha256",
        "expected_document_caption",
    )
    if (
        any(not isinstance(arguments.get(key), str) for key in names)
        or type(arguments.get("expected_document_size_bytes")) is not int
        or type(arguments.get("confirmed")) is not bool
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Exact document confirmation is required",
        )
    try:
        draft_id = UUID(arguments["draft_id"])
    except ValueError:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments", message="draft_id must be UUID"
        )
    try:
        sent = await SendApprovedReplyService(
            SqlTelegramReplySender(session=session, telegram=telegram, settings=settings)
        ).execute(
            SendApprovedReplyCommand(
                principal=principal,
                draft_id=draft_id,
                expected_payload_sha256=expected_payload_sha256,
                confirmed=arguments["confirmed"],
                expected_account=arguments["expected_account"],
                expected_recipient_chat_id=arguments["expected_recipient_chat_id"],
                expected_document_filename=arguments["expected_document_filename"],
                expected_document_size_bytes=arguments["expected_document_size_bytes"],
                expected_document_sha256=arguments["expected_document_sha256"],
                expected_document_caption=arguments["expected_document_caption"],
            )
        )
    except ReplySendError as exc:
        if exc.code in {"context_changed", "context_snapshot_required", "context_unavailable"}:
            return await _dialog_context_error_result(
                request_id=request_id, code=exc.code, message=exc.message,
                principal=principal, session=session, draft_id=draft_id,
            )
        return _tool_error_result(
            request_id=request_id, code=exc.code, message=exc.message
        )
    content = {
        "attempt_id": str(sent.attempt_id),
        "draft_id": str(sent.draft_id),
        "task_id": str(sent.task_id),
        "account": sent.account_label,
        "recipient_chat_id": sent.recipient_chat_id,
        "filename": sent.document_filename,
        "media_type": sent.document_media_type,
        "size_bytes": sent.document_size_bytes,
        "sha256": sent.document_sha256,
        "status": sent.status,
        "sent": sent.sent,
        "idempotent_replay": sent.idempotent_replay,
        **({"payload_sha256": sent.payload_sha256} if sent.payload_sha256 is not None else {}),
        "provider_message_id": sent.provider_message_id,
        "error_code": sent.error_code,
        "error_detail": sent.error_detail,
    }
    return _tool_result(
        content,
        (
            f"Document status {sent.status}; attempt {str(sent.attempt_id)[:8]}. "
            + (
                "Match the provider message id against scoped reply context."
                if sent.sent
                else "Do not automatically retry this prepared document."
            )
        ),
        request_id,
    )


async def _queue_approved_reply_sequence_tool_result(
    *,
    request_id: Any,
    arguments: JsonObject,
    principal: Principal,
    session: AsyncSession,
) -> JsonObject:
    if arguments.keys() - {
        'draft_ids',
        'confirmed',
        'expected_account',
        'expected_recipient_chat_id',
        'interval_seconds',
        'expected_payload_sha256s',
        'dispatch_mode',
        'expected_context_revision',
        'continues_sequence_id',
    }:
        return _tool_error_result(
            request_id=request_id, code="invalid_arguments",
            message="Unknown arguments are not supported",
        )
    raw_hashes = arguments.get("expected_payload_sha256s")
    if "expected_payload_sha256s" in arguments and (
        not isinstance(raw_hashes, list) or not all(isinstance(item, str) for item in raw_hashes)
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="expected_payload_sha256s must contain ordered SHA-256 strings",
        )
    raw_draft_ids = arguments.get("draft_ids")
    confirmed = arguments.get("confirmed")
    expected_account = arguments.get("expected_account")
    expected_recipient = arguments.get("expected_recipient_chat_id")
    interval_seconds = arguments.get("interval_seconds")
    dispatch_mode = arguments.get("dispatch_mode", "scheduled")
    revision = arguments.get("expected_context_revision")
    continuation = arguments.get("continues_sequence_id")
    if (
        not isinstance(raw_draft_ids, list)
        or not all(isinstance(item, str) for item in raw_draft_ids)
        or not isinstance(confirmed, bool)
        or not isinstance(expected_account, str)
        or not isinstance(expected_recipient, str)
        or not isinstance(interval_seconds, int)
        or isinstance(interval_seconds, bool)
        or dispatch_mode not in ("scheduled", "work")
        or ("expected_context_revision" in arguments and not isinstance(revision, str))
        or ("continues_sequence_id" in arguments and not isinstance(continuation, str))
    ):
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message=(
                "draft_ids, confirmed, expected_account, "
                "expected_recipient_chat_id and interval_seconds are required"
            ),
        )
    try:
        draft_ids = tuple(UUID(item) for item in raw_draft_ids)
        continuation_id = UUID(continuation) if continuation is not None else None
    except ValueError:
        return _tool_error_result(
            request_id=request_id,
            code="invalid_arguments",
            message="Every draft_id and continues_sequence_id must be a UUID",
        )

    service = QueueApprovedReplySequenceService(SqlReplySequenceWriter(session))
    try:
        queued = await service.execute(
            QueueApprovedReplySequenceCommand(
                principal=principal,
                draft_ids=draft_ids,
                confirmed=confirmed,
                expected_account=expected_account,
                expected_recipient_chat_id=expected_recipient,
                interval_seconds=interval_seconds,
                dispatch_mode=dispatch_mode,
                expected_context_revision=revision,
                continues_sequence_id=continuation_id,
                expected_payload_sha256s=tuple(raw_hashes) if raw_hashes is not None else None,
            )
        )
    except ReplySequenceError as exc:
        if exc.code in {"context_changed", "context_snapshot_required", "context_unavailable"}:
            return await _dialog_context_error_result(
                request_id=request_id, code=exc.code, message=exc.message,
                principal=principal, session=session, draft_id=draft_ids[0] if draft_ids else None,
            )
        await session.rollback()
        return _tool_error_result(
            request_id=request_id,
            code=exc.code,
            message=exc.message,
        )
    await session.commit()
    content = {
        "sequence_id": str(queued.sequence_id),
        "sequence_ref": str(queued.sequence_id)[:8],
        "task_id": str(queued.task_id),
        "account_id": str(queued.account_id),
        "project_id": str(queued.project_id),
        "account": {
            "alias": queued.account_alias,
            "label": queued.account_label,
        },
        "recipient_chat_id": queued.recipient_chat_id,
        "interval_seconds": queued.interval_seconds,
        "queued": True,
        **({"dispatch_mode": "work"} if queued.dispatch_mode == "work" else {}),
        "sent": False,
        "items": [
            {
                "draft_id": str(item.draft_id),
                "position": item.position,
                **({"payload_sha256": item.payload_sha256}
                   if item.payload_sha256 is not None else {}),
                "scheduled_at": item.scheduled_at.isoformat(),
            }
            for item in queued.items
        ],
    }
    return _tool_result(
        content,
        (
            f"Reply sequence approved through {queued.account_label} for chat "
            f"{queued.recipient_chat_id}: {len(queued.items)} messages, "
            f"{queued.interval_seconds}-second minimum interval. "
            + ("Use the returned sequence_id for separate send calls. "
               if queued.dispatch_mode == "work" else "")
            + "No delivery was attempted by this tool call."
        ),
        request_id,
    )


def _with_security_scheme(*, tool: JsonObject, settings: Settings, scope: str) -> JsonObject:
    if settings.mcp_auth_mode != MCP_AUTH_MODE_OAUTH:
        return tool
    schemes = [{"type": "oauth2", "scopes": [scope]}]
    tool["securitySchemes"] = schemes
    tool["_meta"] = {"securitySchemes": schemes}
    return tool


def _oauth_required_tool_result(
    *,
    request_id: Any,
    settings: Settings,
    scope: str,
    error: str = "invalid_token",
    description: str = "A valid Gate access token is required",
) -> JsonObject:
    challenge = _oauth_challenge(
        settings=settings,
        scope=scope,
        error=error,
        description=description,
    )
    return _jsonrpc_result(
        request_id=request_id,
        result={
            "content": [
                {
                    "type": "text",
                    "text": "Authentication required: connect Gate to continue.",
                }
            ],
            "_meta": {"mcp/www_authenticate": [challenge]},
            "isError": True,
        },
    )


def _oauth_challenge(
    *, settings: Settings, scope: str, error: str, description: str
) -> str:
    resource = settings.mcp_public_resource_url.rstrip("/")
    origin = resource.removesuffix("/mcp")
    metadata_url = f"{origin}/.well-known/oauth-protected-resource/mcp"
    return (
        f'Bearer resource_metadata="{metadata_url}", scope="{scope}", '
        f'error="{error}", '
        f'error_description="{description}"'
    )


def _format_unanswered_text(inbox: JsonObject) -> str:
    lines = [f"Unanswered Gate conversations: {inbox['count']}"]
    if not inbox["items"]:
        lines.append("No unanswered inbound messages.")
    for index, item in enumerate(inbox["items"], start=1):
        lines.extend(
            [
                "",
                f"{index}. [{item['account']['label']}] "
                f"{item['counterparty']['label']}: "
                f"{item['message']['text_preview'] or '<empty>'}",
                f"pending messages: {item['pending_message_count']}",
                f"task: {item['task_ref']}",
                f"chat: {item['conversation']['chat_id']}",
            ]
        )

    lines.extend(["", f"Answered/outbound Gate messages: {inbox['answered_count']}"])
    if not inbox["answered_items"]:
        lines.append("No answered/outbound messages.")
    for index, item in enumerate(inbox["answered_items"], start=1):
        lines.extend(
            [
                "",
                f"{index}. [{item['account']['label']}] "
                f"{item['counterparty']['label']}: "
                f"{item['message']['text_preview'] or '<empty>'}",
                f"chat: {item['message']['chat_id']}",
            ]
        )
    return "\n".join(lines)


def _commit(settings: Settings) -> str:
    return settings.deployment_sha[:12] if settings.deployment_sha != "unknown" else "unknown"


def _gate_media_tool(settings: Settings, *, prepare: bool) -> JsonObject:
    name = "gate_prepare_reply_media" if prepare else "gate_preview_reply_media"
    return _registered_tool(settings, MEDIA_TOOLS[name])


def _gate_prepare_reply_media_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, MEDIA_TOOLS["gate_prepare_reply_media"])


def _gate_preview_reply_media_tool(settings: Settings) -> JsonObject:
    return _registered_tool(settings, MEDIA_TOOLS["gate_preview_reply_media"])
