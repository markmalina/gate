"""Reply descriptors and policy grouped by family. Call handlers are explicit."""

from collections.abc import Awaitable, Callable, Mapping

from app.api.mcp_media import PREPARE_INPUT_SCHEMA, PREVIEW_INPUT_SCHEMA
from app.api.mcp_registry import ToolCall, ToolSpec, registry
from app.api.mcp_reply_context import RU_BUSINESS_CHAT_SELECTOR_PATTERN
from app.api.mcp_schemas import MCP_TOOL_OUTPUT_SCHEMAS
from app.application.dialog_snapshots import REVISION_PATTERN, SNAPSHOT_PATTERN
from app.application.document_formats import DOCUMENT_MIME_TYPES
from app.application.owner_reply_readiness import (
    OWNER_REPLY_READINESS_INPUT_SCHEMA,
    OWNER_REPLY_READINESS_SCOPE,
)
from app.application.reply_sequences import MAX_SEQUENCE_DRAFTS, MIN_SEQUENCE_DRAFTS
from app.application.telegram_emoji import HINT as EMOJI_HINT
from app.application.telegram_rich import rich_content_schema
from app.core.config import Settings
from app.infrastructure.reply_sequence_stop import StopRequest

type Handler = Callable[[ToolCall], Awaitable[dict[str, object]]]

READ_ONLY_TOOL_ANNOTATIONS: dict[str, object] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _available(settings: Settings) -> bool:
    return True


def inbox(*, list_unanswered: Handler, get_reply_context: Handler) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_list_unanswered",
            version=1,
            title="List unanswered Gate tasks",
            description=(
                "Return scoped unanswered inbound tasks and a separate list of recent "
                "answered/outbound messages with Telegram counterparty context."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}
                },
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_list_unanswered"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:inbox:read",),
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            resource_uri=None,
            handler=list_unanswered,
        ),
        ToolSpec(
            name="gate_get_reply_context",
            version=1,
            title="Get Gate reply context",
            description=(
                "Read reply_sequences for scoped series state, stop reason, sent/remaining items "
                "and ambiguous attempts. Use context_snapshot and context_revision from "
                "the same ready read when preparing a Work batch or a continuation. "
                "Stopped tails never resume automatically. "
                "Read context_ready and context_reason before composing. Historical cursor or "
                "dialog_events_cursor pages never grant a sendable snapshot; raw text continuation "
                "uses each event text_next_cursor. After projection catches up, perform a new "
                "no-cursor read and review all returned events. "
                "Use ru:chat:<chat_id> to find the newest pending reply task and read its context "
                "in one exact, granted RU Business chat. Use the returned task UUID for paging. "
                "Return one scoped RU/BY conversation as a chronological text, voice "
                "and attachment timeline. Visible custom_emoji IDs have UTF-16 offsets in "
                "entities. "
                "Attachment metadata is listed without a "
                "provider call. Immediate same-chat reply snapshots and quoted excerpts "
                "identify the original text or document, even outside the history page. "
                "Unavailable reply sources are explicit. Attachment metadata needs no "
                "provider call; an exact task:attachment:message:index selector retrieves "
                "one file on explicit request. Existing exact voice and latest call/voice "
                "selectors remain available for compatibility."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task_id": {
                        "oneOf": [
                            {"type": "string", "format": "uuid"},
                            {"type": "string", "pattern": RU_BUSINESS_CHAT_SELECTOR_PATTERN},
                            {
                                "type": "string",
                                "pattern": "^(call|voice):(file|transcript):[0-9a-fA-F-]{36}$",
                            },
                            {
                                "type": "string",
                                "pattern": "^watch-voice(-file)?:(latest|[0-9a-fA-F-]{36})$",
                            },
                            {
                                "type": "string",
                                "pattern": ("^[0-9a-fA-F-]{36}:voice:[0-9a-fA-F-]{36}$"),
                            },
                            {
                                "type": "string",
                                "pattern": (
                                    "^[0-9a-fA-F-]{36}:attachment:[0-9a-fA-F-]{36}:[0-9]+$"
                                ),
                            },
                            {
                                "type": "string",
                                "pattern": ("^voice:latest:[a-z0-9_-]{1,64}$"),
                            },
                            {
                                "type": "string",
                                "pattern": ("^voice:latest-file:[a-z0-9_-]{1,64}$"),
                            },
                            {
                                "type": "string",
                                "pattern": ("^voice:latest-transcript:[a-z0-9_-]{1,64}$"),
                            },
                            {
                                "type": "string",
                                "enum": [
                                    "call:latest",
                                    "call:latest-file",
                                    "call:latest-transcript",
                                ],
                            },
                        ],
                        "examples": [
                            "48aa85f2-651e-43c0-b027-bf9efb22084e",
                            "voice:latest-transcript:ru",
                            "call:latest-transcript",
                        ],
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 20,
                    },
                    "cursor": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 512,
                    },
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_get_reply_context"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:inbox:read",),
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            resource_uri=None,
            handler=get_reply_context,
        ),
    )


def readiness(*, get_owner_reply_readiness: Handler) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_get_owner_reply_readiness",
            version=1,
            title="Read exact owner reply readiness",
            description=(
                "Read metadata only for one own RU/BY direct dialog. The recipient must be "
                "the different explicitly granted owner account. Resolves a task UUID and "
                "sequence-worker health without message text, history, provider calls or writes. "
                "Use a numeric recipient_chat_id and optional exact provider_message_id. "
                "The verified trial owner may instead pass owner:BY from RU or owner:RU "
                "from BY with an exact inbound provider_message_id and processed receipt. "
                "The time-stamped unbound observation is not an AI-zero guarantee or permission "
                "to send; confirm the exact owner-only test scope before any live effect."
            ),
            input_schema=OWNER_REPLY_READINESS_INPUT_SCHEMA,
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_get_owner_reply_readiness"],
            visibility=_available,
            enabled=_available,
            scopes=(OWNER_REPLY_READINESS_SCOPE,),
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            resource_uri=None,
            handler=get_owner_reply_readiness,
        ),
    )


def draft(*, save_reply_draft: Handler) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_save_reply_draft",
            version=1,
            title="Save a Gate reply draft",
            description=(
                "Read gate_get_reply_context first and pass its last message ID "
                "(context_snapshot) as "
                "expected_context_snapshot. For a text batch sent through separate Work calls, "
                "pass the same expected_context_revision from that read for every draft and "
                "register all of them with gate_queue_approved_reply_sequence before sending. "
                "Use the same flow for a one-draft batch, including after a dialog stop. "
                "A revision-bound draft requires that registration. "
                "After context_changed, show Mark the changed context and remaining drafts. "
                "A new draft or snapshot does not move the old approval to a new revision. "
                "Save proposed text with text_format=plain, markdown, or rich. Rich requires "
                "rich_content (gate.rich.v1) and omitted or empty text; supports heading, "
                "paragraph, list, blockquote, pre, table. Rich is single-message only; no "
                "series/captions. "
                "Omitting text_format keeps the legacy literal contract without a formatting "
                "preview. "
                "Markdown supports bold, italic, strike, underline, spoiler, links, code, "
                "headings, lists and quotes; unsupported or malformed syntax is rejected. "
                + EMOJI_HINT
                + " Rich inline custom_emoji uses custom_emoji_id and alternative_text. "
                "Telegram may restrict Business sending. Never silently replace with plain text. "
                "Returns exact normalized text, UTF-16 entities and versioned formatting "
                "preview/hash. "
                "Show that result before confirmation and pass its payload_sha256 to send/queue. "
                "A reply must fit 4096 UTF-16 units after conversion; no automatic splitting. "
                "For a task_id returned by answered_items, set follow_up=true explicitly. "
                "This tool never approves or sends the message."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "format": "uuid"},
                    "expected_context_snapshot": {"type": "string", "pattern": SNAPSHOT_PATTERN},
                    "expected_context_revision": {"type": "string", "pattern": REVISION_PATTERN},
                    "text": {"type": "string", "maxLength": 65536},
                    "text_format": {"type": "string", "enum": ["plain", "markdown", "rich"]},
                    "rich_content": rich_content_schema(),
                    "follow_up": {"type": "boolean", "default": False},
                },
                "required": ["task_id", "expected_context_snapshot"],
                "oneOf": [
                    {
                        "properties": {"text_format": {"const": "rich"}, "text": {"const": ""}},
                        "required": ["text_format", "rich_content"],
                    },
                    {
                        "required": ["text"],
                        "not": {
                            "anyOf": [
                                {"required": ["rich_content"]},
                                {
                                    "properties": {"text_format": {"const": "rich"}},
                                    "required": ["text_format"],
                                },
                            ]
                        },
                    },
                ],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_save_reply_draft"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:drafts:write",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            resource_uri=None,
            handler=save_reply_draft,
        ),
    )


def document(*, prepare_reply_document: Handler) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_prepare_reply_document",
            version=1,
            title="Prepare one Gate Business document",
            description=(
                "Read gate_get_reply_context first and pass its last message ID "
                "(context_snapshot) as "
                "expected_context_snapshot. A changed dialog requires a new draft and approval. "
                "Stage one original PDF/ZIP, Excel/Word/PowerPoint or JPEG/PNG/WEBP/GIF file as "
                "a document; "
                "No conversion/compression. Max 8 MiB; private staging 24 hours. "
                "Use caption_format=plain or markdown. Omitting it preserves legacy literal "
                "captions. "
                "Returns saved caption text/entities/version/hash; max 1024 UTF-16 units after "
                "conversion. "
                "Pass its formatting.payload_sha256 to approved send after showing the preview. "
                "The base64 bytes are accepted only in this upload argument, never "
                "in a text draft or tool response. No message is sent. Show Mark "
                "account, recipient, file name, MIME, size, SHA-256 and exact caption."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "format": "uuid"},
                    "expected_context_snapshot": {"type": "string", "pattern": SNAPSHOT_PATTERN},
                    "filename": {"type": "string", "minLength": 1, "maxLength": 255},
                    "media_type": {"type": "string", "enum": DOCUMENT_MIME_TYPES},
                    "content_base64": {"type": "string", "minLength": 1, "maxLength": 11184812},
                    "expected_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "caption": {"type": "string", "maxLength": 65536, "default": ""},
                    "caption_format": {"type": "string", "enum": ["plain", "markdown"]},
                    "follow_up": {"type": "boolean", "default": False},
                },
                "required": [
                    "task_id",
                    "filename",
                    "media_type",
                    "content_base64",
                    "expected_sha256",
                    "expected_context_snapshot",
                ],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_prepare_reply_document"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:drafts:write",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            resource_uri=None,
            handler=prepare_reply_document,
        ),
    )


def media(*, prepare_reply_media: Handler, preview_reply_media: Handler) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_prepare_reply_media",
            version=1,
            title="Upload and prepare Gate images",
            description=(
                "Upload exact PNG/JPEG bytes as structured base64; no URLs or server paths. "
                "Prepare photo, album or native Rich photo/slideshow/collage. Rich input uses "
                "gate.rich.v2 and batch aliases item:1 through item:N; staging replaces them "
                "with immutable scoped refs and output hashes. execution_expires_at is the exact "
                "bounded authorization deadline (at most 48h); shared budget is 12 writes/20 "
                "messages. "
                "Returns actual prepared images plus full snapshot/hash, captions and order. Not "
                "sent. "
            ),
            input_schema=PREPARE_INPUT_SCHEMA,
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_prepare_reply_media"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:drafts:write",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            resource_uri=None,
            handler=prepare_reply_media,
        ),
        ToolSpec(
            name="gate_preview_reply_media",
            version=1,
            title="Preview prepared Gate images",
            description=(
                "Read the actual immutable prepared image bytes and full snapshot "
                "inside the principal scope. Show all images, transforms, captions, order, sender, "
                "recipient and package hash before approved send."
            ),
            input_schema=PREVIEW_INPUT_SCHEMA,
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_preview_reply_media"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:inbox:read",),
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            resource_uri=None,
            handler=preview_reply_media,
        ),
    )


def delivery(
    *,
    send_approved_reply: Handler,
    send_approved_document: Handler,
    queue_approved_reply_sequence: Handler,
    stop_reply_sequence: Handler,
) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_send_approved_reply",
            version=1,
            title="Send an explicitly approved Gate reply",
            description=(
                "For images use expected_media_package_sha256 from the complete byte-backed "
                "image preview. "
                "execution_id charges the same media execution budget for text regression. "
                "Use expected_payload_sha256 from the displayed formatting preview; "
                "required for explicit-mode drafts/captions. Legacy rows without a preview "
                "retain the old contract. "
                "Send the exact saved draft through its originating RU/BY Telegram "
                "Business account. Call only after showing the account, recipient and "
                "final text to Mark and receiving explicit confirmation. "
                "Report the outcome in the same conversation where the send was requested. "
                "For context_changed, show the returned stop message and wait for Mark "
                "to confirm the current context and the exact remaining texts. For an approved "
                "Work batch, send the original saved draft IDs in order, always with the same "
                "sequence_id returned at registration. Wait at least 60 seconds after a confirmed "
                "predecessor. Never recreate the next draft with a fresh snapshot after approval. "
                "Report a send only when sent=true; "
                "an unknown outcome must stay unconfirmed."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "draft_id": {"type": "string", "format": "uuid"},
                    "sequence_id": {"type": "string", "format": "uuid"},
                    "confirmed": {"type": "boolean", "const": True},
                    "expected_payload_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "expected_media_package_sha256": {
                        "type": "string",
                        "pattern": "^[0-9a-f]{64}$",
                    },
                    "execution_id": {
                        "type": "string",
                        "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
                    },
                    "expected_account": {
                        "type": "string",
                        "enum": ["RU", "BY"],
                    },
                    "expected_recipient_chat_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 255,
                    },
                },
                "required": [
                    "draft_id",
                    "confirmed",
                    "expected_account",
                    "expected_recipient_chat_id",
                ],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_send_approved_reply"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:messages:send",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            resource_uri=None,
            handler=send_approved_reply,
        ),
        ToolSpec(
            name="gate_send_approved_document",
            version=1,
            title="Send one explicitly approved Gate Business document",
            description=(
                "Use expected_payload_sha256 from the displayed formatting preview; "
                "required for explicit-mode drafts/captions. Legacy rows without a preview "
                "retain the old contract. "
                "Send the exact staged file through its originating RU/BY Business "
                "account. Call only after Mark has confirmed the displayed account, "
                "recipient, filename, size, SHA-256 and exact caption."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "draft_id": {"type": "string", "format": "uuid"},
                    "confirmed": {"type": "boolean", "const": True},
                    "expected_payload_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "expected_account": {"type": "string", "enum": ["RU", "BY"]},
                    "expected_recipient_chat_id": {"type": "string", "minLength": 1},
                    "expected_document_filename": {"type": "string", "minLength": 1},
                    "expected_document_size_bytes": {"type": "integer", "minimum": 1},
                    "expected_document_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "expected_document_caption": {"type": "string", "maxLength": 1024},
                },
                "required": [
                    "draft_id",
                    "confirmed",
                    "expected_account",
                    "expected_recipient_chat_id",
                    "expected_document_filename",
                    "expected_document_size_bytes",
                    "expected_document_sha256",
                    "expected_document_caption",
                ],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_send_approved_document"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:messages:send",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            resource_uri=None,
            handler=send_approved_document,
        ),
        ToolSpec(
            name="gate_queue_approved_reply_sequence",
            version=1,
            title="Queue an explicitly approved Gate reply sequence",
            description=(
                "Include expected_payload_sha256s in draft order from each displayed formatting "
                "preview; "
                "required for explicit-mode drafts. A legacy-only sequence may omit digests. "
                "Drafts must retain the context_snapshot reviewed at preparation. "
                "A freshness refusal returns sent=false and scoped current_context when "
                "gate:inbox:read is granted; review changes, prepare new drafts and obtain "
                "a new exact approval. Set continues_sequence_id to the stopped series and "
                "expected_context_revision to the revision Mark just reviewed. Use fresh drafts "
                "for exactly the unsent tail, in order, and exclude sent or unknown items. "
                "An unknown outcome requires reconciliation before continuation. "
                "Never split or reformat during delivery. "
                f"Queue {MIN_SEQUENCE_DRAFTS} to {MAX_SEQUENCE_DRAFTS} saved drafts "
                "for the same RU/BY recipient with dispatch_mode=scheduled. "
                "Select dispatch_mode=work for separate send calls. It registers 1 to 50 drafts "
                "without scheduling them for the worker and requires expected_context_revision. "
                "Use the returned sequence_id in every subsequent send. A stopped scheduled "
                "series may also continue with just one remaining item. "
                "Call only after showing Mark the account, recipient and every final "
                "message in order and receiving one explicit confirmation of the whole "
                "sequence. New sequences can start immediately. Continued items are due no "
                "sooner than 60 seconds after the preceding confirmed delivery. "
                "A new foreign dialog event durably stops the unsent tail. Read reply_sequences "
                "in scoped reply context; no automatic resume or implicit approval of remaining "
                "drafts."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "draft_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_SEQUENCE_DRAFTS,
                        "uniqueItems": True,
                        "items": {"type": "string", "format": "uuid"},
                    },
                    "confirmed": {"type": "boolean", "const": True},
                    "expected_payload_sha256s": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_SEQUENCE_DRAFTS,
                        "items": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    },
                    "expected_account": {
                        "type": "string",
                        "enum": ["RU", "BY"],
                    },
                    "expected_recipient_chat_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 255,
                    },
                    "interval_seconds": {"type": "integer", "const": 60},
                    "dispatch_mode": {"type": "string", "enum": ["scheduled", "work"]},
                    "expected_context_revision": {"type": "string", "pattern": REVISION_PATTERN},
                    "continues_sequence_id": {"type": "string", "format": "uuid"},
                },
                "required": [
                    "draft_ids",
                    "confirmed",
                    "expected_account",
                    "expected_recipient_chat_id",
                    "interval_seconds",
                ],
                "allOf": [
                    {
                        "if": {
                            "anyOf": [
                                {
                                    "required": ["dispatch_mode"],
                                    "properties": {"dispatch_mode": {"const": "work"}},
                                },
                                {"required": ["continues_sequence_id"]},
                            ]
                        },
                        "then": {"required": ["expected_context_revision"]},
                        "else": {"properties": {"draft_ids": {"minItems": MIN_SEQUENCE_DRAFTS}}},
                    }
                ],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_queue_approved_reply_sequence"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:messages:send",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": True,
            },
            resource_uri=None,
            handler=queue_approved_reply_sequence,
        ),
        ToolSpec(
            name="gate_stop_reply_sequence",
            version=1,
            title="Stop one selected Business reply sequence",
            description=(
                "Only on an explicit stop request for this exact task, sequence, account and "
                "recipient. Reuse the same request_id UUID for a retry. Stops unsent items only. "
                "No Telegram send. A started request can finish later. Replaced IDs do not "
                "stop a continuation. Read the current context to verify the result."
            ),
            input_schema=StopRequest.model_json_schema(),
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_stop_reply_sequence"],
            visibility=_available,
            enabled=_available,
            scopes=("gate:messages:send",),
            annotations={
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            resource_uri=None,
            handler=stop_reply_sequence,
        ),
    )
