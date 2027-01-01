"""Contract checks for the inbox module and the original MCP registry."""

from app.api import mcp_inbox_schema as inbox
from app.api import mcp_schemas as facade
from jsonschema import Draft202012Validator


def test_inbox_exports_share_the_registered_objects():
    for name in inbox.__all__:
        assert getattr(facade, name) is getattr(inbox, name)
    catalog = facade.MCP_TOOL_OUTPUT_SCHEMAS
    assert catalog["gate_list_unanswered"] is inbox.GATE_UNANSWERED_OUTPUT_SCHEMA
    assert catalog["gate_get_reply_context"] is inbox.FEED_REPLY_CONTEXT_OUTPUT_SCHEMA


def test_feed_extends_the_dialog_contract_without_mutating_its_definitions():
    dialog = inbox.GATE_REPLY_CONTEXT_OUTPUT_SCHEMA
    feed = inbox.FEED_REPLY_CONTEXT_OUTPUT_SCHEMA
    success, error = dialog["oneOf"]
    assert feed["oneOf"] == [success, inbox.FEED_SUCCESS_SCHEMA, error]
    assert list(feed["$defs"]) == [*dialog["$defs"], "communication_feed_item"]
    for key, definition in dialog["$defs"].items():
        assert feed["$defs"][key] == definition
        assert feed["$defs"][key] is not definition
        assert feed["$defs"][key]["properties"] is not definition["properties"]

    response = {
        "feed": "lenta", "date": "2027-01-01", "timezone": inbox.OWNER_FEED_TIMEZONE,
        "items": [], "count": 0, "limit": 1, "truncated": False,
        "semantic_processing_required": True, "present_source_verbatim_by_default": False,
    }
    assert Draft202012Validator(feed).is_valid(response)
    assert not Draft202012Validator(dialog).is_valid(response)
    assert not Draft202012Validator(feed).is_valid(
        {**response, "present_source_verbatim_by_default": True}
    )


def test_inbox_definitions_resolve_in_their_own_document():
    def check_refs(value, definitions):
        if isinstance(value, dict):
            if "$ref" in value:
                assert value["$ref"].startswith("#/$defs/")
                assert value["$ref"].removeprefix("#/$defs/") in definitions
            for child in value.values():
                check_refs(child, definitions)
        elif isinstance(value, list):
            for child in value:
                check_refs(child, definitions)

    for document in (
        inbox.GATE_UNANSWERED_OUTPUT_SCHEMA,
        inbox.GATE_REPLY_CONTEXT_OUTPUT_SCHEMA,
        inbox.FEED_REPLY_CONTEXT_OUTPUT_SCHEMA,
    ):
        Draft202012Validator.check_schema(document)
        check_refs(document, document["$defs"])
