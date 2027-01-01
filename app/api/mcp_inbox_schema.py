"""Output contracts for unanswered tasks, dialog history and the owner feed."""

import copy

from app.api.audio_processing_history import AUDIO_PROCESSING_HISTORY_SCHEMA
from app.api.mcp_schema_common import ACCOUNT_SCHEMA, JsonObject, _nullable, _object, _ref
from app.application.dialog_snapshots import REVISION_PATTERN, SNAPSHOT_PATTERN

__all__ = [
    "ACCOUNT_LABEL_SCHEMA",
    "ACCOUNT_SCHEMA",
    "ANSWERED_ITEM_SCHEMA",
    "ATTACHMENT_DETAILS_SCHEMA",
    "AUDIO_PROCESSING_HISTORY_SCHEMA",
    "COMMON_DEFINITIONS",
    "CONTACT_DETAILS_SCHEMA",
    "CONVERSATION_SCHEMA",
    "COUNTERPARTY_SCHEMA",
    "FEED_ITEM_SCHEMA",
    "FEED_REPLY_CONTEXT_OUTPUT_SCHEMA",
    "FEED_SUCCESS_SCHEMA",
    "GATE_REPLY_CONTEXT_OUTPUT_SCHEMA",
    "GATE_UNANSWERED_OUTPUT_SCHEMA",
    "MESSAGE_SCHEMA",
    "MESSAGE_WITH_COUNTERPARTY_SCHEMA",
    "OWNER_FEED_TIMEZONE",
    "REPLY_CONTEXT_ERROR_SCHEMA",
    "REPLY_CONTEXT_MESSAGE_SCHEMA",
    "REPLY_CONTEXT_SUCCESS_SCHEMA",
    "REPLY_DETAILS_SCHEMA",
    "REVISION_PATTERN",
    "SNAPSHOT_PATTERN",
    "UNANSWERED_ITEM_SCHEMA",
    "VOICE_DETAILS_SCHEMA",
]

ACCOUNT_LABEL_SCHEMA: JsonObject = _object(
    {
        "alias": {"type": "string", "minLength": 1},
        "label": {"type": "string", "minLength": 1},
    }
)
COUNTERPARTY_SCHEMA: JsonObject = _object(
    {
        "platform": {
            "type": "string",
            "enum": ["telegram", "phone_call_dropbox", "watch_voice_dropbox"],
        },
        "platform_user_id": _nullable("string"),
        "display_name": _nullable("string"),
        "username": _nullable("string"),
        "label": _nullable("string"),
    }
)
MESSAGE_SCHEMA: JsonObject = _object(
    {
        "id": {"type": "string", "format": "uuid"},
        "direction": {"type": "string", "enum": ["inbound", "outbound"]},
        "source": {"type": "string", "minLength": 1},
        "chat_id": {"type": "string", "minLength": 1},
        "sender_id": {"type": "string", "minLength": 1},
        "recipient_id": _nullable("string"),
        "provider_message_id": _nullable("string"),
        "text_preview": {"type": "string", "maxLength": 240},
        "created_at": _nullable("string"),
        "received_at": _nullable("string"),
        "sent_at": _nullable("string"),
    }
)
CONVERSATION_SCHEMA: JsonObject = _object(
    {
        "id": {"type": "string", "format": "uuid"},
        "chat_id": {"type": "string", "minLength": 1},
        "business_connection_id": _nullable("string"),
    }
)
MESSAGE_WITH_COUNTERPARTY_SCHEMA: JsonObject = _object(
    {
        **MESSAGE_SCHEMA["properties"],
        "counterparty": _ref("counterparty"),
    }
)
VOICE_DETAILS_SCHEMA: JsonObject = _object(
    {
        "archive_ref": {"type": "string", "minLength": 1, "maxLength": 160},
        "transcription_status": {
            "type": "string",
            "enum": ["pending", "processing", "transcribed", "failed", "unknown"],
        },
        "transcription_reason_code": _nullable("string"),
        "language": _nullable("string"),
        "transcribed_at": _nullable("string"),
        "duration_seconds": {"type": "integer", "minimum": 0},
    }
)
ATTACHMENT_DETAILS_SCHEMA: JsonObject = _object(
    {
        "index": {"type": "integer", "minimum": 0},
        "kind": {
            "type": "string",
            "enum": [
                "document",
                "photo",
                "audio",
                "video",
                "animation",
                "video_note",
            ],
        },
        "filename": {"type": "string", "minLength": 1, "maxLength": 255},
        "mime_type": {"type": "string", "minLength": 1, "maxLength": 128},
        "size_bytes": {
            "type": ["integer", "null"],
            "minimum": 1,
        },
        "download_available": {"type": "boolean"},
        "download_state": {
            "type": "string",
            "enum": [
                "available_on_request",
                "telegram_cloud_limit_exceeded",
            ],
        },
        "selector": {
            "type": "string",
            "pattern": (
                "^[0-9a-fA-F-]{36}:attachment:"
                "[0-9a-fA-F-]{36}:[0-9]+$"
            ),
        },
    }
)
CONTACT_DETAILS_SCHEMA: JsonObject = _object(
    {
        "first_name": {"type": "string", "minLength": 1, "maxLength": 255},
        "last_name": _nullable("string"),
        "phone_number": {"type": "string", "minLength": 1, "maxLength": 64},
        "user_id": _nullable("string"),
        "vcard_present": {"type": "boolean"},
        "source_ref": {"type": "string", "minLength": 1, "maxLength": 128},
        "source_message_id": {"type": "integer", "minimum": 1},
    }
)
REPLY_DETAILS_SCHEMA: JsonObject = _object(
    {
        "status": {"type": "string", "enum": ["snapshot", "unavailable"]},
        "reason_code": _nullable("string"),
        "provider_message_id": _nullable("string"),
        "author": _nullable("string"),
        "sent_at": _nullable("string"),
        "text": {"type": ["string", "null"], "maxLength": 4096},
        "caption": {"type": ["string", "null"], "maxLength": 1024},
        "attachments": {
            "type": "array",
            "maxItems": 1,
            "items": _object({
                "kind": {"type": "string", "enum": [
                    "document", "photo", "voice", "audio", "video", "animation", "video_note",
                ]},
                "filename": {"type": "string", "minLength": 1, "maxLength": 255},
                "mime_type": _nullable("string"),
                "size_bytes": {"type": ["integer", "null"], "minimum": 1},
            }),
        },
        "quote": {"anyOf": [
            _object({
                "text": {"type": "string", "minLength": 1, "maxLength": 4096},
                "position": {"type": "integer", "minimum": 0},
                "is_manual": {"type": "boolean"},
            }),
            {"type": "null"},
        ]},
    }
)
REPLY_CONTEXT_MESSAGE_SCHEMA: JsonObject = _object(
    {
        **MESSAGE_SCHEMA["properties"],
        "message_type": {
            "type": "string",
            "enum": ["text", "voice", "attachment", "contact"],
        },
        "text": _nullable("string"),
        "entities": {"type": "array", "maxItems": 100, "items": _object({
            "type": {"const": "custom_emoji"},
            "offset": {"type": "integer", "minimum": 0},
            "length": {"type": "integer", "minimum": 1},
            "custom_emoji_id": {"type": "string", "pattern": "^[1-9][0-9]{0,18}$"},
        })},
        "text_status": {
            "type": "string",
            "enum": ["available", "no_text", "source_unavailable", "processing_failed"],
        },
        "voice": {
            "anyOf": [
                _ref("voice_details"),
                {"type": "null"},
            ]
        },
        "attachments": {
            "type": "array",
            "items": _ref("attachment_details"),
        },
        "contact": {
            "anyOf": [
                _ref("contact_details"),
                {"type": "null"},
            ]
        },
        "reply_to": REPLY_DETAILS_SCHEMA,
        "counterparty": _ref("counterparty"),
    },
    required=[
        *MESSAGE_SCHEMA["properties"],
        "message_type",
        "text",
        "voice",
        "counterparty",
    ],
)
COMMON_DEFINITIONS: JsonObject = {
    "account": ACCOUNT_SCHEMA,
    "account_label": ACCOUNT_LABEL_SCHEMA,
    "conversation": CONVERSATION_SCHEMA,
    "counterparty": COUNTERPARTY_SCHEMA,
    "message": MESSAGE_SCHEMA,
    "message_with_counterparty": MESSAGE_WITH_COUNTERPARTY_SCHEMA,
}


UNANSWERED_ITEM_SCHEMA: JsonObject = _object(
    {
        "task_id": {"type": "string", "format": "uuid"},
        "task_ref": {"type": "string", "minLength": 1, "maxLength": 8},
        "status": {"type": "string", "minLength": 1},
        "priority": {"type": "integer"},
        "reason": _nullable("string"),
        "pending_message_count": {"type": "integer", "minimum": 1},
        "account_id": {"type": "string", "format": "uuid"},
        "project_id": {"type": "string", "format": "uuid"},
        "account": _ref("account"),
        "conversation": _ref("conversation"),
        "counterparty": _ref("counterparty"),
        "message": _ref("message"),
        "created_at": _nullable("string"),
    }
)
ANSWERED_ITEM_SCHEMA: JsonObject = _object(
    {
        "task_id": {
            "anyOf": [
                {"type": "string", "format": "uuid"},
                {"type": "null"},
            ]
        },
        "task_ref": {
            "anyOf": [
                {"type": "string", "minLength": 1, "maxLength": 8},
                {"type": "null"},
            ]
        },
        "follow_up_available": {"type": "boolean"},
        "account_id": {"type": "string", "format": "uuid"},
        "project_id": {"type": "string", "format": "uuid"},
        "account": _ref("account"),
        "counterparty": _ref("counterparty"),
        "message": _ref("message"),
    }
)
GATE_UNANSWERED_OUTPUT_SCHEMA: JsonObject = {
    "type": "object",
    "$defs": {
        **COMMON_DEFINITIONS,
        "unanswered_item": UNANSWERED_ITEM_SCHEMA,
        "answered_item": ANSWERED_ITEM_SCHEMA,
    },
    **_object(
        {
            "items": {"type": "array", "items": _ref("unanswered_item")},
            "count": {"type": "integer", "minimum": 0},
            "answered_items": {"type": "array", "items": _ref("answered_item")},
            "answered_count": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "next_cursor": _nullable("string"),
        }
    ),
}


REPLY_CONTEXT_SUCCESS_SCHEMA: JsonObject = _object(
    {
        "context_snapshot": {
            "type": ["string", "null"],
            "pattern": SNAPSHOT_PATTERN,
            "description": "Last message ID in this dialog, when ready for reply preparation.",
        },
        "context_revision": {"type": ["string", "null"], "pattern": REVISION_PATTERN},
        "context_ready": {"type": "boolean"},
        "context_reason": {"type": ["string", "null"]},
        "dialog_events_next_cursor": {"type": ["string", "null"]},
        "dialog_events": {"type": "array", "items": {"type": "object"}},
        "dialog_events_has_more": {"type": "boolean"},
        "task_id": {"type": "string", "format": "uuid"},
        "task_ref": {"type": "string", "minLength": 1, "maxLength": 8},
        "status": {"type": "string", "minLength": 1},
        "reply_required": {"type": "boolean"},
        "account": _ref("account"),
        "conversation": _ref("conversation"),
        "counterparty": _ref("counterparty"),
        "messages": {
            "type": "array",
            "items": _ref("reply_context_message"),
        },
        "count": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "next_cursor": _nullable("string"),
        "has_more": {"type": "boolean"},
    }
)
REPLY_CONTEXT_SUCCESS_SCHEMA["required"].remove("context_revision")
REPLY_CONTEXT_SUCCESS_SCHEMA["properties"]["business_reply_window"] = {
    "type": "string", "enum": ["open", "expired", "unknown"],
    "description": "Telegram Business reply window based on Gate's last stored inbound event.",
}
REPLY_CONTEXT_SUCCESS_SCHEMA["properties"]["reply_sequences"] = {
    "type": "array", "items": {"type": "object"},
}
REPLY_CONTEXT_SUCCESS_SCHEMA["properties"]["processing_history"] = AUDIO_PROCESSING_HISTORY_SCHEMA
REPLY_CONTEXT_SUCCESS_SCHEMA["properties"]["original_ref"] = {
    "type": "string", "pattern": "^(watch-voice-file|call:file|voice:file):[0-9a-fA-F-]{36}$",
}
REPLY_CONTEXT_ERROR_SCHEMA: JsonObject = _object(
    {
        "error": {"type": "string", "minLength": 1},
        "processing_history": AUDIO_PROCESSING_HISTORY_SCHEMA,
    },
    required=["error"],
)
GATE_REPLY_CONTEXT_OUTPUT_SCHEMA: JsonObject = {
    "type": "object",
    "$defs": {
        **COMMON_DEFINITIONS,
        "voice_details": VOICE_DETAILS_SCHEMA,
        "attachment_details": ATTACHMENT_DETAILS_SCHEMA,
        "contact_details": CONTACT_DETAILS_SCHEMA,
        "reply_context_message": REPLY_CONTEXT_MESSAGE_SCHEMA,
    },
    "oneOf": [REPLY_CONTEXT_SUCCESS_SCHEMA, REPLY_CONTEXT_ERROR_SCHEMA],
}


OWNER_FEED_TIMEZONE = "Europe/Berlin"

FEED_ITEM_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        "source_ref": {"type": "string", "minLength": 1, "maxLength": 128},
        "occurred_at": {"type": "string", "format": "date-time"},
        "source": {
            "type": "string",
            "enum": ["telegram_ru", "telegram_by", "telegram", "phone_call"],
        },
        "account_alias": {"type": ["string", "null"]},
        "medium": {"type": "string", "enum": ["text", "voice", "call"]},
        "direction": {
            "type": "string",
            "enum": ["inbound", "outbound", "mixed"],
        },
        "actor": {"type": "string", "minLength": 1, "maxLength": 255},
        "counterparty": {"type": "string", "minLength": 1, "maxLength": 255},
        "summary": {"type": ["string", "null"], "maxLength": 12000},
        "summary_status": {"type": ["string", "null"], "maxLength": 32},
        "outcome": {"type": ["string", "null"], "maxLength": 12000},
        "semantic_input_private": {
            "type": ["string", "null"],
            "maxLength": 100000,
        },
        "semantic_status": {
            "type": "string",
            "enum": [
                "source_ready", "transcript_pending", "no_text",
                "source_unavailable", "processing_failed",
            ],
        },
        "original_available": {"type": "boolean"},
        "transcript_status": {"type": ["string", "null"], "maxLength": 32},
        "transcription_reason_code": {
            "type": ["string", "null"],
            "maxLength": 128,
        },
        "summary_reason_code": {
            "type": ["string", "null"],
            "maxLength": 128,
        },
        "processing_history": AUDIO_PROCESSING_HISTORY_SCHEMA,
    },
    "required": [
        "source_ref",
        "occurred_at",
        "source",
        "account_alias",
        "medium",
        "direction",
        "actor",
        "counterparty",
        "summary",
        "summary_status",
        "outcome",
        "semantic_input_private",
        "semantic_status",
        "original_available",
        "transcript_status",
        "transcription_reason_code",
        "summary_reason_code",
    ],
    "additionalProperties": False,
}

FEED_SUCCESS_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        "feed": {"type": "string", "const": "lenta"},
        "date": {"type": "string", "format": "date"},
        "timezone": {"type": "string", "const": OWNER_FEED_TIMEZONE},
        "items": {
            "type": "array",
            "items": {"$ref": "#/$defs/communication_feed_item"},
            "maxItems": 500,
        },
        "count": {"type": "integer", "minimum": 0, "maximum": 500},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        "truncated": {"type": "boolean"},
        "semantic_processing_required": {"type": "boolean", "const": True},
        "present_source_verbatim_by_default": {"type": "boolean", "const": False},
    },
    "required": [
        "feed",
        "date",
        "timezone",
        "items",
        "count",
        "limit",
        "truncated",
        "semantic_processing_required",
        "present_source_verbatim_by_default",
    ],
    "additionalProperties": False,
}

FEED_REPLY_CONTEXT_OUTPUT_SCHEMA: JsonObject = {
    "type": "object",
    "$defs": {
        **copy.deepcopy(COMMON_DEFINITIONS),
        "voice_details": copy.deepcopy(VOICE_DETAILS_SCHEMA),
        "attachment_details": copy.deepcopy(ATTACHMENT_DETAILS_SCHEMA),
        "contact_details": copy.deepcopy(CONTACT_DETAILS_SCHEMA),
        "reply_context_message": copy.deepcopy(REPLY_CONTEXT_MESSAGE_SCHEMA),
        "communication_feed_item": FEED_ITEM_SCHEMA,
    },
    "oneOf": [
        REPLY_CONTEXT_SUCCESS_SCHEMA,
        FEED_SUCCESS_SCHEMA,
        REPLY_CONTEXT_ERROR_SCHEMA,
    ],
}
