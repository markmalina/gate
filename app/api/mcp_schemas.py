"""Explicit JSON output schemas for the Gate MCP tool contract."""

from __future__ import annotations

from app.api import mcp_inbox_schema as _inbox
from app.api.mcp_media import MEDIA_OUTPUT_SCHEMA
from app.api.mcp_schema_common import JsonObject, _nullable, _object, _ref
from app.api.mcp_status_schema import GATE_STATUS_OUTPUT_SCHEMA as GATE_STATUS_OUTPUT_SCHEMA
from app.application.document_formats import DOCUMENT_MIME_TYPES
from app.application.owner_reply_readiness import (
    OWNER_REPLY_READINESS_OUTPUT_SCHEMA,
    OWNER_REPLY_READINESS_TOOL_NAME,
)
from app.application.reply_sequences import MAX_SEQUENCE_DRAFTS


def _error_schema() -> JsonObject:
    return _object({
        "error": {"type": "string", "minLength": 1},
        "sent": {"type": "boolean", "const": False},
        "current_context": {"type": ["object", "null"]},
        "reason": {"type": "string", "minLength": 1, "maxLength": 128},
    }, required=["error"])


def _success_or_error(success: JsonObject, definitions: JsonObject) -> JsonObject:
    return {
        "type": "object",
        "$defs": definitions,
        "oneOf": [success, _error_schema()],
    }


# Preserve the original import surface without rebuilding any schema.
AUDIO_PROCESSING_HISTORY_SCHEMA = _inbox.AUDIO_PROCESSING_HISTORY_SCHEMA
ACCOUNT_SCHEMA = _inbox.ACCOUNT_SCHEMA
REVISION_PATTERN = _inbox.REVISION_PATTERN
SNAPSHOT_PATTERN = _inbox.SNAPSHOT_PATTERN
ACCOUNT_LABEL_SCHEMA = _inbox.ACCOUNT_LABEL_SCHEMA
COUNTERPARTY_SCHEMA = _inbox.COUNTERPARTY_SCHEMA
MESSAGE_SCHEMA = _inbox.MESSAGE_SCHEMA
CONVERSATION_SCHEMA = _inbox.CONVERSATION_SCHEMA
MESSAGE_WITH_COUNTERPARTY_SCHEMA = _inbox.MESSAGE_WITH_COUNTERPARTY_SCHEMA
VOICE_DETAILS_SCHEMA = _inbox.VOICE_DETAILS_SCHEMA
ATTACHMENT_DETAILS_SCHEMA = _inbox.ATTACHMENT_DETAILS_SCHEMA
CONTACT_DETAILS_SCHEMA = _inbox.CONTACT_DETAILS_SCHEMA
REPLY_DETAILS_SCHEMA = _inbox.REPLY_DETAILS_SCHEMA
REPLY_CONTEXT_MESSAGE_SCHEMA = _inbox.REPLY_CONTEXT_MESSAGE_SCHEMA
COMMON_DEFINITIONS = _inbox.COMMON_DEFINITIONS
UNANSWERED_ITEM_SCHEMA = _inbox.UNANSWERED_ITEM_SCHEMA
ANSWERED_ITEM_SCHEMA = _inbox.ANSWERED_ITEM_SCHEMA
GATE_UNANSWERED_OUTPUT_SCHEMA = _inbox.GATE_UNANSWERED_OUTPUT_SCHEMA
REPLY_CONTEXT_SUCCESS_SCHEMA = _inbox.REPLY_CONTEXT_SUCCESS_SCHEMA
REPLY_CONTEXT_ERROR_SCHEMA = _inbox.REPLY_CONTEXT_ERROR_SCHEMA
GATE_REPLY_CONTEXT_OUTPUT_SCHEMA = _inbox.GATE_REPLY_CONTEXT_OUTPUT_SCHEMA
OWNER_FEED_TIMEZONE = _inbox.OWNER_FEED_TIMEZONE
FEED_ITEM_SCHEMA = _inbox.FEED_ITEM_SCHEMA
FEED_SUCCESS_SCHEMA = _inbox.FEED_SUCCESS_SCHEMA
FEED_REPLY_CONTEXT_OUTPUT_SCHEMA = _inbox.FEED_REPLY_CONTEXT_OUTPUT_SCHEMA


TELEGRAM_ENTITY_SCHEMA = _object(
    {
        "type": {"type": "string", "enum": [
            "bold", "italic", "strikethrough", "underline", "spoiler",
            "text_link", "code", "pre", "blockquote", "custom_emoji",
        ]},
        "custom_emoji_id": {"type": "string", "pattern": "^[1-9][0-9]{0,18}$"},
        "offset": {"type": "integer", "minimum": 0},
        "length": {"type": "integer", "minimum": 1},
        "url": {"type": "string"},
        "language": {"type": "string"},
    }, required=["type", "offset", "length"],
)
FORMATTING_PREVIEW_SCHEMA = _object(
    {
        "source_text": {"type": "string", "maxLength": 65536},
        "text": {"type": "string", "maxLength": 4096},
        "text_format": {"type": "string", "enum": ["plain", "markdown"]},
        "converter_version": {"type": "string", "const": "gate.telegram-markdown.v1"},
        "entities": {"type": "array", "maxItems": 100, "items": TELEGRAM_ENTITY_SCHEMA},
        "payload_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    }
)
RICH_PREVIEW_SCHEMA = _object(
    {
        "source_text": {"type": "string", "maxLength": 65536},
        "text": {"type": "string", "maxLength": 65536},
        "text_format": {"const": "rich"},
        "converter_version": {"const": "gate.telegram-rich.v1"},
        "schema_version": {"const": "gate.rich.v1"},
        "entities": {"type": "array", "maxItems": 0},
        "source_content": {"type": "object"},
        "blocks": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "object"}},
        "scope": _object(
            {
                key: {"type": "string", "minLength": 1}
                for key in (
                    "workspace_id",
                    "account_id",
                    "project_id",
                    "recipient_chat_id",
                    "connection_id",
                    "draft_id",
                )
            }
        ),
        "revision": {"const": 1},
        "limits": {"type": "object"},
        "payload_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    }
)
NULLABLE_FORMATTING_PREVIEW_SCHEMA = {
    "anyOf": [FORMATTING_PREVIEW_SCHEMA, RICH_PREVIEW_SCHEMA, {"type": "null"}]
}


DRAFT_SUCCESS_SCHEMA = _object(
    {
        "draft_id": {"type": "string", "format": "uuid"},
        "draft_ref": {"type": "string", "minLength": 1, "maxLength": 8},
        "task_id": {"type": "string", "format": "uuid"},
        "account_id": {"type": "string", "format": "uuid"},
        "project_id": {"type": "string", "format": "uuid"},
        "account": _ref("account_label"),
        "recipient_chat_id": {"type": "string", "minLength": 1, "maxLength": 255},
        "status": {"type": "string", "minLength": 1},
        "text": {"type": "string", "minLength": 1, "maxLength": 65536},
        "sent": {"type": "boolean", "const": False},
        "approval_required": {"type": "boolean", "const": True},
        "send_available": {"type": "boolean"},
        "confirmation": _object(
            {
                "expected_account": {"type": "string", "minLength": 1},
                "expected_recipient_chat_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                },
            }
        ),
    }
)
DRAFT_SUCCESS_SCHEMA["properties"]["formatting"] = NULLABLE_FORMATTING_PREVIEW_SCHEMA
DRAFT_SUCCESS_SCHEMA["properties"]["confirmation"]["properties"]["expected_payload_sha256"] = (
    _nullable("string")
)
GATE_DRAFT_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    DRAFT_SUCCESS_SCHEMA,
    {"account_label": ACCOUNT_LABEL_SCHEMA},
)


SEND_SUCCESS_SCHEMA = _object(
    {
        "attempt_id": {"type": "string", "format": "uuid"},
        "attempt_ref": {"type": "string", "minLength": 1, "maxLength": 8},
        "draft_id": {"type": "string", "format": "uuid"},
        "task_id": {"type": "string", "format": "uuid"},
        "account_id": {"type": "string", "format": "uuid"},
        "project_id": {"type": "string", "format": "uuid"},
        "account": _ref("account_label"),
        "recipient_chat_id": {"type": "string", "minLength": 1, "maxLength": 255},
        "status": {"type": "string", "minLength": 1},
        "sent": {"type": "boolean"},
        "idempotent_replay": {"type": "boolean"},
        "provider_message_id": _nullable("string"),
        "error_code": _nullable("string"),
        "error_detail": _nullable("string"),
    }
)
SEND_SUCCESS_SCHEMA["properties"]["payload_sha256"] = _nullable("string")
SEND_SUCCESS_SCHEMA["properties"].update({
    "delivery_mode": {"enum": [
        "rich", "photo", "album", "rich_photo", "rich_slideshow", "rich_collage"
    ]},
    "draft_revision": {"const": 1},
    "runtime_revision": _nullable("string"), "reservation_time": _nullable("string"),
})
SEND_SUCCESS_SCHEMA["properties"]["media"] = {"type": "object"}
GATE_SEND_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    SEND_SUCCESS_SCHEMA,
    {"account_label": ACCOUNT_LABEL_SCHEMA},
)

GATE_DOCUMENT_PREPARE_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "draft_id": {"type": "string", "format": "uuid"},
            "task_id": {"type": "string", "format": "uuid"},
            "account": {"type": "string", "enum": ["RU", "BY"]},
            "recipient_chat_id": {"type": "string", "minLength": 1},
            "filename": {"type": "string", "minLength": 1},
            "media_type": {"type": "string", "enum": DOCUMENT_MIME_TYPES},
            "size_bytes": {"type": "integer", "minimum": 1},
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "caption": {"type": "string"},
            "sent": {"type": "boolean", "const": False},
            "approval_required": {"type": "boolean", "const": True},
        }
    ),
    {},
)
GATE_DOCUMENT_SEND_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "attempt_id": {"type": "string", "format": "uuid"},
            "draft_id": {"type": "string", "format": "uuid"},
            "task_id": {"type": "string", "format": "uuid"},
            "account": {"type": "string", "enum": ["RU", "BY"]},
            "recipient_chat_id": {"type": "string", "minLength": 1},
            "filename": {"type": "string", "minLength": 1},
            "media_type": {"type": "string", "enum": DOCUMENT_MIME_TYPES},
            "size_bytes": {"type": "integer", "minimum": 1},
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "status": {"type": "string", "minLength": 1},
            "sent": {"type": "boolean"},
            "idempotent_replay": {"type": "boolean"},
            "provider_message_id": _nullable("string"),
            "error_code": _nullable("string"),
            "error_detail": _nullable("string"),
        }
    ),
    {},
)

# Formatting fields are optional only for legacy compatibility fixtures.
GATE_DOCUMENT_PREPARE_OUTPUT_SCHEMA["oneOf"][0]["properties"]["formatting"] = (
    NULLABLE_FORMATTING_PREVIEW_SCHEMA
)
GATE_DOCUMENT_SEND_OUTPUT_SCHEMA["oneOf"][0]["properties"]["payload_sha256"] = _nullable("string")


SEQUENCE_SUCCESS_SCHEMA = _object(
    {
        "sequence_id": {"type": "string", "format": "uuid"},
        "sequence_ref": {"type": "string", "minLength": 1, "maxLength": 8},
        "task_id": {"type": "string", "format": "uuid"},
        "account_id": {"type": "string", "format": "uuid"},
        "project_id": {"type": "string", "format": "uuid"},
        "account": _ref("account_label"),
        "recipient_chat_id": {"type": "string", "minLength": 1, "maxLength": 255},
        "interval_seconds": {"type": "integer", "const": 60},
        "queued": {"type": "boolean", "const": True},
        "dispatch_mode": {"type": "string", "enum": ["scheduled", "work"]},
        "sent": {"type": "boolean", "const": False},
        "items": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_SEQUENCE_DRAFTS,
            "items": _object(
                {
                    "draft_id": {"type": "string", "format": "uuid"},
                    "position": {"type": "integer", "minimum": 0},
                    "scheduled_at": {"type": "string", "format": "date-time"},
                }
            ),
        },
    }
)
SEQUENCE_SUCCESS_SCHEMA["required"].remove("dispatch_mode")
SEQUENCE_SUCCESS_SCHEMA["properties"]["items"]["items"]["properties"]["payload_sha256"] = (
    _nullable("string")
)
GATE_SEQUENCE_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    SEQUENCE_SUCCESS_SCHEMA,
    {"account_label": ACCOUNT_LABEL_SCHEMA},
)


ALPHA_INSTALLATION_SCHEMA = _object(
    {
        "installation_ref": {"type": "string", "minLength": 1, "maxLength": 128},
        "group_label": {"type": "string", "minLength": 1, "maxLength": 255},
        "dialog_kind": {"type": "string", "enum": ["group", "supergroup"]},
        "state": {
            "type": "string",
            "enum": [
                "discovered",
                "pending_approval",
                "active",
                "paused",
                "revoked",
            ],
        },
        "connector_ready": {"type": "boolean"},
        "deployment_key": _nullable("string"),
        "revision_key": _nullable("string"),
        "available_actions": {
            "type": "array",
            "items": {"type": "string", "enum": ["approve", "pause", "resume"]},
            "uniqueItems": True,
        },
        "limits": _object(
            {
                "max_turns_per_window": {"type": "integer", "minimum": 1},
                "rate_window_seconds": {"type": "integer", "minimum": 1},
                "max_tokens_per_turn": {"type": "integer", "minimum": 1},
            }
        ),
        "usage": _object(
            {
                "reserved_turns": {"type": "integer", "minimum": 0},
                "recorded_tokens": {"type": "integer", "minimum": 0},
            }
        ),
    }
)
ALPHA_INSTALLATIONS_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "count": {"type": "integer", "minimum": 0},
            "items": {
                "type": "array",
                "items": {"$ref": "#/$defs/alpha_installation"},
            },
            "provider_dialog_ids_exposed": {"type": "boolean", "const": False},
        }
    ),
    {"alpha_installation": ALPHA_INSTALLATION_SCHEMA},
)
ALPHA_WEBHOOK_STATUS_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "installation_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "webhook": _object(
                {
                    "api_ok": {"type": "boolean", "const": True},
                    "bot_username": {
                        "type": "string",
                        "minLength": 2,
                        "maxLength": 64,
                    },
                    "webhook_configured": {"type": "boolean"},
                    "exact_match": {"type": "boolean"},
                    "actual_origin_match": {"type": "boolean"},
                    "expected_webhook_path": {
                        "type": "string",
                        "const": "/telegram/alpha/webhook",
                    },
                    "pending_update_count": {
                        "type": "integer",
                        "minimum": 0,
                    },
                    "allowed_updates": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                        },
                        "maxItems": 32,
                    },
                    "max_connections": _nullable("integer"),
                    "has_custom_certificate": {"type": "boolean"},
                    "last_error_present": {"type": "boolean"},
                    "provider_dialog_ids_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                    "telegram_private_data_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                }
            ),
        }
    ),
    {},
)
ALPHA_CONTROL_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "action": {"type": "string", "enum": ["approve", "pause", "resume"]},
            "installation": {"$ref": "#/$defs/alpha_installation"},
        }
    ),
    {"alpha_installation": ALPHA_INSTALLATION_SCHEMA},
)
ALPHA_PREFLIGHT_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "preflight": _object(
                {
                    "preflight_key": {"type": "string", "minLength": 1},
                    "state": {
                        "type": "string",
                        "enum": ["reserved", "succeeded", "failed"],
                    },
                    "replay": {"type": "boolean"},
                    "telegram_delivery_blocked": {
                        "type": "boolean",
                        "const": True,
                    },
                    "provider_attempts": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 1,
                    },
                    "reserved_microusd": {"type": "integer", "minimum": 0},
                    "input_tokens": _nullable("integer"),
                    "output_tokens": _nullable("integer"),
                    "result_kind": _nullable("string"),
                    "result_code": _nullable("string"),
                    "candidate_sha256": _nullable("string"),
                    "error_code": _nullable("string"),
                }
            )
        }
    ),
    {},
)


ALPHA_SHADOW_REVIEW_SCHEMA = _object(
    {
        "turn_ref": {"type": "string", "format": "uuid"},
        "installation_ref": {"type": "string", "minLength": 1, "maxLength": 128},
        "group_label": {"type": "string", "minLength": 1, "maxLength": 255},
        "deployment_key": {"type": "string", "minLength": 1, "maxLength": 128},
        "status": {
            "type": "string",
            "enum": ["queued", "running", "proposed", "failed"],
        },
        "outcome": _nullable("string"),
        "result_code": _nullable("string"),
        "trigger_text": {
            "type": ["string", "null"],
            "maxLength": 4000,
        },
        "input_origin": {
            "type": "string",
            "enum": ["telegram_text", "telegram_voice_transcription"],
        },
        "candidate_text": {
            "type": ["string", "null"],
            "maxLength": 12000,
        },
        "candidate_sha256": _nullable("string"),
        "context_message_count": {"type": "integer", "minimum": 0},
        "created_at": {"type": "string", "format": "date-time"},
        "sent_to_telegram": {"type": "boolean", "const": False},
    }
)
ALPHA_SHADOW_REVIEWS_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "count": {"type": "integer", "minimum": 0, "maximum": 50},
            "items": {
                "type": "array",
                "items": {"$ref": "#/$defs/alpha_shadow_review"},
                "maxItems": 50,
            },
            "telegram_delivery_blocked": {"type": "boolean", "const": True},
            "provider_dialog_ids_exposed": {"type": "boolean", "const": False},
        }
    ),
    {"alpha_shadow_review": ALPHA_SHADOW_REVIEW_SCHEMA},
)


BETA_PROVIDER_PROBE_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "probe": _object(
                {
                    "provider": {
                        "type": "string",
                        "const": "telegram_bot_api",
                    },
                    "provider_calls": {
                        "type": "integer",
                        "const": 2,
                    },
                    "call_surface": _object(
                        {
                            "read_methods": {
                                "type": "array",
                                "const": ["getWebhookInfo", "getMe"],
                            },
                            "mutations_allowed": {
                                "type": "boolean",
                                "const": False,
                            },
                        },
                        required=["read_methods", "mutations_allowed"],
                    ),
                    "webhook": _object(
                        {
                            "configured": {"type": "boolean"},
                            "exact_match": {"type": "boolean"},
                            "actual_origin_match": {"type": "boolean"},
                            "url_host": {
                                "type": "string",
                                "maxLength": 253,
                            },
                            "url_path": {
                                "type": "string",
                                "maxLength": 2048,
                            },
                            "expected_path": {
                                "type": "string",
                                "const": "/telegram/beta/webhook",
                            },
                            "allowed_updates": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 64,
                                },
                                "contains": {"const": "callback_query"},
                                "minContains": 1,
                                "maxItems": 32,
                            },
                            "pending_update_count": {
                                "type": "integer",
                                "minimum": 0,
                            },
                            "max_connections": _nullable("integer"),
                            "has_custom_certificate": {
                                "type": "boolean",
                            },
                            "last_error": _object(
                                {
                                    "present": {"type": "boolean"},
                                    "date": _nullable("integer"),
                                    "message": {
                                        "type": ["string", "null"],
                                        "enum": [
                                            "provider_error_redacted",
                                            None,
                                        ],
                                    },
                                }
                            ),
                        }
                    ),
                    "identity": _object(
                        {
                            "username_match": {"type": "boolean"},
                            "can_join_groups": {"type": "boolean"},
                            "can_read_all_group_messages": {
                                "type": "boolean",
                            },
                            "privacy_mode_enabled": {
                                "type": "boolean",
                            },
                            "ordinary_group_messages_available": {
                                "type": "boolean",
                            },
                        }
                    ),
                    "provider_identifiers_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                    "telegram_private_data_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                    "secrets_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                }
            ),
            "activation": _object(
                {
                    "state": {
                        "type": "string",
                        "const": "binding_creation_disabled",
                    },
                    "candidate_count": {
                        "type": "integer",
                        "const": 0,
                    },
                    "binding_created": {
                        "type": "boolean",
                        "const": False,
                    },
                    "prompt_required": {
                        "type": "boolean",
                        "const": False,
                    },
                    "prompt_delivery": {
                        "type": "string",
                        "const": "not_attempted",
                    },
                    "private_identifiers_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                    "private_payload_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                    "consent_digest_exposed": {
                        "type": "boolean",
                        "const": False,
                    },
                }
            ),
        }
    ),
    {},
)


BETA_CHECKPOINT_EXPORT_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "installation_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "group_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "sequence_start": {"type": "integer", "minimum": 1},
            "sequence_end": {"type": "integer", "minimum": 1},
            "event_count": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
            },
            "container_encoding": {"type": "string", "const": "base64"},
            "container_base64": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4_000_000,
            },
            "manifest": _object(
                {
                    "schema_version": {
                        "type": "string",
                        "const": "beta.portable-checkpoint-manifest@1",
                    },
                    "group_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                    },
                    "sequence_start": {
                        "type": "integer",
                        "minimum": 1,
                    },
                    "sequence_end": {
                        "type": "integer",
                        "minimum": 1,
                    },
                    "event_count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                    },
                    "container": {
                        "type": "string",
                        "const": "beta.x25519-aes256gcm@1",
                    },
                    "ciphertext_sha256": {
                        "type": "string",
                        "pattern": "^[0-9a-f]{64}$",
                    },
                    "created_at": {
                        "type": "string",
                        "format": "date-time",
                    },
                }
            ),
            "plaintext_context_exposed": {
                "type": "boolean",
                "const": False,
            },
            "telegram_private_data_exposed": {
                "type": "boolean",
                "const": False,
            },
        }
    ),
    {},
)


ALPHA_OWNER_TEST_PRESENCE_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "installation_ref": {"type": "string", "minLength": 1, "maxLength": 128},
            "group_label": {"type": "string", "minLength": 1, "maxLength": 255},
            "member_count": _nullable("integer"),
            "state": {
                "type": "string",
                "enum": ["owner_only", "third_party_present", "unknown"],
            },
            "observed_at": {"type": "string", "format": "date-time"},
            "participant_identities_exposed": {
                "type": "boolean",
                "const": False,
            },
        }
    ),
    {},
)
ALPHA_OWNER_TEST_DELIVERY_OUTPUT_SCHEMA: JsonObject = _success_or_error(
    _object(
        {
            "installation_ref": {"type": "string", "minLength": 1, "maxLength": 128},
            "turn_ref": {"type": "string", "format": "uuid"},
            "state": {
                "type": "string",
                "enum": ["reserved", "sending", "sent", "failed", "unknown", "blocked"],
            },
            "replay": {"type": "boolean"},
            "provider_message_id_exposed": {
                "type": "boolean",
                "const": False,
            },
            "participant_identities_exposed": {
                "type": "boolean",
                "const": False,
            },
        }
    ),
    {},
)


MCP_TOOL_OUTPUT_SCHEMAS: dict[str, JsonObject] = {
    OWNER_REPLY_READINESS_TOOL_NAME: _success_or_error(OWNER_REPLY_READINESS_OUTPUT_SCHEMA, {}),
    "gate_get_status": GATE_STATUS_OUTPUT_SCHEMA,
    "gate_list_unanswered": GATE_UNANSWERED_OUTPUT_SCHEMA,
    "gate_get_reply_context": FEED_REPLY_CONTEXT_OUTPUT_SCHEMA,
    "gate_save_reply_draft": GATE_DRAFT_OUTPUT_SCHEMA,
    "gate_prepare_reply_document": GATE_DOCUMENT_PREPARE_OUTPUT_SCHEMA,
    "gate_prepare_reply_media": MEDIA_OUTPUT_SCHEMA,
    "gate_preview_reply_media": MEDIA_OUTPUT_SCHEMA,
    "gate_send_approved_reply": GATE_SEND_OUTPUT_SCHEMA,
    "gate_send_approved_document": GATE_DOCUMENT_SEND_OUTPUT_SCHEMA,
    "gate_queue_approved_reply_sequence": GATE_SEQUENCE_OUTPUT_SCHEMA,
    "gate_stop_reply_sequence": _success_or_error(_object({
        "sequence_id": {"type": "string", "format": "uuid"},
        "continued_by": {"type": ["string", "null"]},
        "state": {"type": "string", "enum": ["stopped", "replaced", "sent"]},
        "auto_resume": {"const": False},
        "idempotent_replay": {"type": "boolean"},
        **{name + "_count": {"type": "integer", "minimum": 0, "maximum": 50}
           for name in ("sent", "stopped", "failed", "in_flight", "unknown")},
    }), {}),
    "gate_alpha_list_installations": ALPHA_INSTALLATIONS_OUTPUT_SCHEMA,
    "gate_alpha_get_webhook_status": ALPHA_WEBHOOK_STATUS_OUTPUT_SCHEMA,
    "gate_alpha_control_installation": ALPHA_CONTROL_OUTPUT_SCHEMA,
    "gate_alpha_run_model_preflight": ALPHA_PREFLIGHT_OUTPUT_SCHEMA,
    "gate_alpha_list_shadow_reviews": ALPHA_SHADOW_REVIEWS_OUTPUT_SCHEMA,
    "gate_alpha_get_test_group_presence": ALPHA_OWNER_TEST_PRESENCE_OUTPUT_SCHEMA,
    "gate_alpha_send_review": ALPHA_OWNER_TEST_DELIVERY_OUTPUT_SCHEMA,
    "gate_alpha_verify_review_replay": ALPHA_OWNER_TEST_DELIVERY_OUTPUT_SCHEMA,
    "gate_beta_export_space_checkpoint": BETA_CHECKPOINT_EXPORT_OUTPUT_SCHEMA,
    "gate_beta_get_provider_probe": BETA_PROVIDER_PROBE_OUTPUT_SCHEMA,
}
