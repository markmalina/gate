"""Static metadata for the ten established Alpha and Beta MCP actions."""

from collections.abc import Mapping

from app.api.mcp_registry import ToolSpec, registry
from app.api.mcp_reply_specs import READ_ONLY_TOOL_ANNOTATIONS, Handler
from app.api.mcp_schemas import MCP_TOOL_OUTPUT_SCHEMAS
from app.core.config import Settings


def _available(settings: Settings) -> bool:
    return True


def family(
    *,
    alpha_list_installations: Handler,
    alpha_get_webhook_status: Handler,
    alpha_control_installation: Handler,
    alpha_run_model_preflight: Handler,
    alpha_list_shadow_reviews: Handler,
    alpha_get_test_group_presence: Handler,
    alpha_send_review: Handler,
    alpha_verify_review_replay: Handler,
    beta_export_space_checkpoint: Handler,
    beta_get_provider_probe: Handler,
) -> Mapping[str, ToolSpec]:
    return registry(
        ToolSpec(
            name="gate_alpha_list_installations",
            title="List Alpha groups",
            description="List owner-visible Alpha installations by group label and opaque "
            "reference; never exposes Telegram group IDs.",
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_list_installations"],
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:status:read",),
            resource_uri=None,
            handler=alpha_list_installations,
        ),
        ToolSpec(
            name="gate_alpha_get_webhook_status",
            title="Check Alpha webhook status",
            description="After exact owner confirmation, call Telegram Bot API "
            "getWebhookInfo once for the configured Alpha bot and return only "
            "redacted webhook status. It cannot send messages, read history or "
            "participants, or change the webhook or installation.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_get_webhook_status"],
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:status:read",),
            resource_uri=None,
            handler=alpha_get_webhook_status,
        ),
        ToolSpec(
            name="gate_alpha_control_installation",
            title="Approve, pause or resume Alpha group",
            description="Apply one confirmed approve/pause/resume action to the exact "
            "installation reference returned by Gate.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_control_installation"],
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:agents:manage",),
            resource_uri=None,
            handler=alpha_control_installation,
        ),
        ToolSpec(
            name="gate_alpha_run_model_preflight",
            title="Run Alpha provider preflight",
            description="Run the one-shot synthetic OpenAI preflight only after billing is "
            "confirmed ready. It never sends group content or Telegram messages.",
            input_schema={
                "type": "object",
                "properties": {
                    "confirmed": {"type": "boolean", "const": True},
                },
                "required": ["confirmed"],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_run_model_preflight"],
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:agents:manage",),
            resource_uri=None,
            handler=alpha_run_model_preflight,
        ),
        ToolSpec(
            name="gate_alpha_list_shadow_reviews",
            title="Review Alpha shadow proposals",
            description="List model-backed Alpha proposals from approved groups for owner "
            "review. It never exposes Telegram IDs and never delivers messages.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_list_shadow_reviews"],
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:agents:manage",),
            resource_uri=None,
            handler=alpha_list_shadow_reviews,
        ),
        ToolSpec(
            name="gate_alpha_get_test_group_presence",
            title="Check owner-only Alpha test group",
            description="After owner confirmation, inspect only the aggregate member count for "
            "one approved Alpha test-group installation. It never exposes identities "
            "and pauses the installation unless the group remains owner-only.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_get_test_group_presence"],
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:agents:manage",),
            resource_uri=None,
            handler=alpha_get_test_group_presence,
        ),
        ToolSpec(
            name="gate_alpha_send_review",
            title="Send one exact Alpha review",
            description="Send one exact model proposal only after rechecking that the approved "
            "test group still contains only the owner and bot. The same confirmed "
            "surface also admits the single bounded, idempotent AQUB General Cube "
            "release replay selector.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_send_review"],
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:messages:send",),
            resource_uri=None,
            handler=alpha_send_review,
        ),
        ToolSpec(
            name="gate_alpha_verify_review_replay",
            title="Verify one stored Alpha replay",
            description="Read one exact already-persisted terminal Alpha delivery receipt. "
            "It cannot call Telegram or any provider, create delivery records, "
            "or mutate installation state.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_alpha_verify_review_replay"],
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:status:read",),
            resource_uri=None,
            handler=alpha_verify_review_replay,
        ),
        ToolSpec(
            name="gate_beta_export_space_checkpoint",
            title="Export encrypted Beta Space checkpoint",
            description="After exact owner confirmation, read one active Beta Space context "
            "stream and return only its X25519/AES-256-GCM encrypted portable "
            "checkpoint. It exposes no plaintext, Telegram IDs or identities "
            "and does not advance the export cursor.",
            input_schema={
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
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_beta_export_space_checkpoint"],
            annotations=READ_ONLY_TOOL_ANNOTATIONS,
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:agents:manage",),
            resource_uri=None,
            handler=beta_export_space_checkpoint,
        ),
        ToolSpec(
            name="gate_beta_get_provider_probe",
            title="Probe the Beta provider",
            description="After exact owner confirmation, read the configured Beta bot and "
            "webhook state. New Wedding binding creation stays disabled until "
            "immutable expected chat and owner identifiers exist; this tool returns "
            "no Telegram identifiers or payloads, records no consent, and sends "
            "no message.",
            input_schema={
                "type": "object",
                "properties": {
                    "confirmed": {"type": "boolean", "const": True},
                },
                "required": ["confirmed"],
                "additionalProperties": False,
            },
            output_schema=MCP_TOOL_OUTPUT_SCHEMAS["gate_beta_get_provider_probe"],
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            version=1,
            visibility=_available,
            enabled=_available,
            scopes=("gate:agents:manage",),
            resource_uri=None,
            handler=beta_get_provider_probe,
        ),
    )
